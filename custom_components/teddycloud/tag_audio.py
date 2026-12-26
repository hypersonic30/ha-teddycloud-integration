"""Put an audiobook on a figure: list the figures, turn audio files into one TAF, assign it, and take it back.

Used in-process by other integrations (Books) through `hass.data["teddycloud"]["_tag_audio"]`; nothing here is reachable from a browser,
so the caller decides who may do it.

Facts this rests on, measured with teddyCloud 0.7.1:
  - `fileEncode` makes one chapter per source file, at most 99. The `split`/`join` fields of the development version are silently ignored.
  - While it runs, the TAF in the library grows and its header carries a SHA-1 of zeros and a size just below 2^31; the real ones are
    written at the very end. That is the only way to follow the progress, and it also works after Home Assistant was restarted.
  - A figure's own data stay untouched: only `source` (what it plays instead) and `nocloud` change, so an original can be brought back.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import TeddyCloudApiError, TeddyCloudConnectionError
from .const import DOMAIN, SETTING_CLOUD_ENABLED, SETTING_LAST_RUID

if TYPE_CHECKING:
    from .coordinator import TeddyCloudCoordinator

_LOGGER = logging.getLogger(__name__)

TAG_AUDIO_KEY = "_tag_audio"
MAX_CHAPTERS = 99                       # TONIEFILE_MAX_TRACKS
MAX_TAF_BYTES = 2_000_000_000           # teddyCloud marks a TAF "still being written" with a size just below 2^31
TAF_HEADER_BYTES = 4096
LIBRARY_DIR = "hoerbuecher"
SOURCE_PREFIX = f"lib://{LIBRARY_DIR}/"
MODEL_PREFIX = "abs-"                   # our entries in teddyCloud's own title list
DEFAULT_BITRATE = 96
MAX_NAME_BYTES = 200                    # teddyCloud cuts a `source` at 255 bytes
POLL_S = 3.0
STALL_S = 180.0                         # a TAF that has not grown for so long is not being written any more
LEFTOVER_STALL_S = 30.0                 # the same for one found after a restart

_RUID = re.compile(r"^[0-9a-f]{16}$")
_NAME = re.compile(r"^[^/\\\x00-\x1f]{1,120}$")


# progress(step, done): "upload" with the number of files sent, "encode" with the seconds of audio finished
Progress = Callable[[str, float], None]


def _silent(step: str, done: float) -> None:
    """Nobody is watching."""


class TagAudioError(Exception):
    """`code` is machine-readable: unreachable, unknown_figure, bad_request, split_failed, encode_failed, not_playable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


@dataclass
class Taf:
    size: int
    sha1: str = ""
    audio_id: int = 0
    tracks: int = 0
    audio_size: int = 0                     # as the header says

    @property
    def ready(self) -> bool:
        """The hash alone does not tell: a conversion that fails leaves random bytes in it for a moment."""
        return bool(self.sha1.strip("0")) and self.tracks > 0 and self.size == self.audio_size + TAF_HEADER_BYTES


def bytes_per_second(bitrate: int = DEFAULT_BITRATE) -> float:
    """Size of a TAF per second of audio (measured: 3,411,968 bytes for 299 s at 96 kbit/s)."""
    return bitrate * 118.9


def _work_dir(name: str) -> str:
    """Where the pieces of this book wait in the library; the same again after a restart."""
    return f"/{LIBRARY_DIR}/tmp-{hashlib.sha1(name.encode()).hexdigest()[:12]}"


def _figure(tag: dict, cloud: bool) -> dict:
    """One figure as the caller sees it. kind: `original` (bought, teddyCloud knows it), `blank` (nothing on it), `custom` (own content)."""
    info, source = tag.get("tonieInfo") or {}, str(tag.get("source") or "")
    model = str(info.get("model") or "")
    own = source.startswith(SOURCE_PREFIX)
    known = bool(model) and not model.startswith(MODEL_PREFIX)
    playing = tag.get("sourceInfo") or ({} if known else info)
    title = playing.get("episode") or playing.get("series")
    if source and not title:
        title = source.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    series, episode = info.get("series") or "", info.get("episode") or ""
    picture = str(info.get("picture") or "")
    return {
        "ruid": tag["ruid"],
        "short": str(tag.get("uid") or "").replace(":", "")[-4:],
        "kind": "original" if known else "custom" if source or tag.get("exists") else "blank",
        "name": (episode if not series or episode.startswith(series) else f"{series} – {episode}" if episode else series) if known else "",
        "picture": picture if known and picture.startswith("https://") else None,
        "content": title if source else None,             # what was put on it instead of its own content
        "own": own,
        "source": source,
        "playable": bool(tag.get("exists")),             # False: its file was deleted in teddyCloud
        # Can the original be brought back? teddyCloud has a copy, or may ask the manufacturer's cloud for one. A copy cannot be seen while
        # something else is on the figure (None).
        "original_safe": None if not known or source else bool(tag.get("exists")) or (cloud and bool(tag.get("hasCloudAuth"))),
    }


class TagAudio:
    """One object for all teddyCloud servers of this Home Assistant."""

    api_version = 1

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store = Store(hass, 1, f"{DOMAIN}_tag_audio")
        self._data: dict | None = None      # {"previous": {entry: {ruid: {box: fields}}}, "names": {ruid: name}}

    @property
    def servers(self) -> dict[str, TeddyCloudCoordinator]:
        return {k: v for k, v in self._hass.data.get(DOMAIN, {}).items() if not k.startswith("_")}

    def _server(self, entry_id: str) -> TeddyCloudCoordinator:
        if (server := self.servers.get(entry_id)) is None:
            raise TagAudioError("unreachable", "This teddyCloud server is not loaded")
        return server

    async def _saved(self) -> dict:
        if self._data is None:
            self._data = {"previous": {}, "names": {}, **(await self._store.async_load() or {})}
        return self._data

    # ---- figures -----------------------------------------------------------------------------------------------------------------

    async def async_figures(self) -> list[dict]:
        """Every figure any box has ever seen, the one placed last first. Read live: a new figure appears as soon as it was put on a box."""
        names = (await self._saved())["names"]
        figures: dict[tuple[str, str], dict] = {}
        errors = 0
        for entry_id, server in self.servers.items():
            for box in server.boxes:
                box_id = box["ID"]
                try:
                    tags = await server.client.fetch_tag_index(box_id)
                    last = (await server.client.get_setting(SETTING_LAST_RUID, box_id)).lower()
                except TeddyCloudApiError as err:
                    _LOGGER.debug("teddycloud: no figures from box %s: %s", box_id, err)
                    errors += 1
                    continue
                state = (server.data or {}).get(box_id)
                cloud = bool(state and state.settings.get(SETTING_CLOUD_ENABLED))
                for tag in tags:
                    ruid = str(tag.get("ruid") or "").lower()
                    if tag.get("type") != "tag" or tag.get("hide") or not _RUID.match(ruid):
                        continue
                    figure = figures.setdefault((entry_id, ruid), {
                        **_figure({**tag, "ruid": ruid}, cloud), "server": entry_id, "last": False, "boxes": []})
                    figure["boxes"].append(box.get("boxName") or box.get("commonName") or box_id)
                    figure["last"] = figure["last"] or ruid == last
        if errors and not figures:
            raise TagAudioError("unreachable", "teddyCloud does not answer")
        for figure in figures.values():
            figure["name"] = names.get(figure["ruid"]) or figure["name"]
        return sorted(figures.values(), key=lambda f: (not f["last"], f["kind"] == "original", (f["name"] or "~").lower(), f["ruid"]))

    async def async_set_name(self, ruid: str, name: str) -> None:
        """A name for a figure teddyCloud does not know ("Eule"). Empty: forget it."""
        if not _RUID.match(ruid) or len(name) > 40:
            raise TagAudioError("bad_request", "a figure and a name of up to 40 characters are required")
        saved = await self._saved()
        if name.strip():
            saved["names"][ruid] = name.strip()
        else:
            saved["names"].pop(ruid, None)
        await self._store.async_save(saved)

    async def _overlays(self, server: TeddyCloudCoordinator, ruid: str) -> list[str]:
        """The boxes that know this figure. Boxes usually share one content folder; where they do not, each has its own record."""
        found = []
        for box in server.boxes:
            if any(str(t.get("ruid")).lower() == ruid for t in await server.client.fetch_tag_index(box["ID"])):
                found.append(box["ID"])
        if not found:
            raise TagAudioError("unknown_figure", "teddyCloud does not know this figure")
        return found

    # ---- converting --------------------------------------------------------------------------------------------------------------

    async def async_find(self, entry_id: str, name: str) -> Taf | None:
        client = self._server(entry_id).client
        if not any(f.get("name") == LIBRARY_DIR and f.get("isDir") for f in await client.list_library("/")):
            return None
        for item in await client.list_library(f"/{LIBRARY_DIR}"):
            if item.get("name") == f"{name}.taf" and not item.get("isDir"):
                header = item.get("tafHeader") or {}
                return Taf(int(item.get("size") or 0), str(header.get("sha1Hash") or ""), int(header.get("audioId") or 0),
                           len(header.get("trackSeconds") or []), int(header.get("size") or 0))
        return None

    async def async_split(self, files: list[Path], starts: list[float], out: Path) -> list[Path]:
        """Cut these files (one after the other: one timeline) at `starts` (seconds, the first is 0) into one file per chapter in `out`.
        Nothing is encoded again, so this takes seconds and loses nothing. Matroska takes every codec an audiobook comes with."""
        listing = out / "files.txt"
        await self._hass.async_add_executor_job(
            listing.write_text, "".join("file '{}'\n".format(str(f).replace("'", "'\\''")) for f in files))
        command = [get_ffmpeg_manager(self._hass).binary, "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                   "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1", "-f", "segment", "-segment_format", "matroska",
                   "-reset_timestamps", "1"]
        command += ["-segment_times", ",".join(f"{s:.3f}" for s in starts[1:])] if len(starts) > 1 else ["-segment_time", "999999"]
        process = await asyncio.create_subprocess_exec(*command, str(out / "%03d.mka"), stdout=asyncio.subprocess.DEVNULL,
                                                       stderr=asyncio.subprocess.PIPE)
        try:
            _, complaint = await process.communicate()
        except asyncio.CancelledError:
            process.kill()
            raise
        parts = sorted(await self._hass.async_add_executor_job(lambda: list(out.glob("*.mka"))))
        if process.returncode or len(parts) != len(starts):
            _LOGGER.warning("teddycloud: ffmpeg made %d of %d chapters: %s", len(parts), len(starts), complaint[-500:].decode(errors="replace"))
            raise TagAudioError("split_failed", "the audiobook could not be cut into its chapters")
        return parts

    async def async_resume(self, entry_id: str, name: str, progress: Progress = _silent) -> Taf | None:
        """The finished `<name>.taf` if there is one. One that is still being written (Home Assistant was restarted) is waited for."""
        client = self._server(entry_id).client
        try:
            taf = await self.async_find(entry_id, name)
            if taf and not taf.ready:
                taf = await self._follow(entry_id, name, None, await self._rate(client), progress)
                await self._clean_up(client, _work_dir(name))            # whoever uploaded the pieces is not there any more to do it
            return taf
        except TeddyCloudConnectionError as err:
            raise TagAudioError("unreachable", str(err)) from err
        except TeddyCloudApiError as err:
            raise TagAudioError("encode_failed", str(err)) from err

    async def async_convert(self, entry_id: str, name: str, files: list[Path], progress: Progress = _silent) -> Taf:
        """Make `<name>.taf` from these files, one chapter each, and return it. A TAF of this name that is complete is used as it is."""
        if not _NAME.match(name) or len(name.encode()) > MAX_NAME_BYTES or not 0 < len(files) <= MAX_CHAPTERS:
            raise TagAudioError("bad_request", f"a file name and 1 to {MAX_CHAPTERS} audio files are required")
        client = self._server(entry_id).client
        work = _work_dir(name)
        try:
            taf = await self.async_resume(entry_id, name, progress)
            if taf is None:
                await self._make_dir(client, "/", LIBRARY_DIR)
                await self._make_dir(client, f"/{LIBRARY_DIR}", work.rsplit("/", 1)[-1])
                sources = []
                for i, path in enumerate(files):
                    progress("upload", i)
                    remote = f"{i + 1:03d}{path.suffix.lower()}"
                    await client.upload(work, remote, path)
                    sources.append(f"{work}/{remote}")
                progress("encode", 0)
                rate = await self._rate(client)
                request = asyncio.create_task(client.encode(sources, f"/{LIBRARY_DIR}/{name}.taf"))
                try:
                    taf = await self._follow(entry_id, name, request, rate, progress)
                finally:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
            if taf is None:
                raise TagAudioError("encode_failed", "teddyCloud could not convert the audio files")
            return taf
        except TeddyCloudConnectionError as err:
            raise TagAudioError("unreachable", str(err)) from err
        except TeddyCloudApiError as err:
            raise TagAudioError("encode_failed", str(err)) from err
        finally:
            await self._clean_up(client, work)

    async def _rate(self, client) -> float:
        try:
            return bytes_per_second(int(await client.get_setting("encode.bitrate", "") or DEFAULT_BITRATE))
        except (TeddyCloudApiError, ValueError):
            return bytes_per_second()

    async def _follow(self, entry_id: str, name: str, request: asyncio.Task | None, rate: float,
                      progress: Progress) -> Taf | None:
        """Wait until the TAF is complete. None: nobody is writing it any more; what there was of it is deleted."""
        loop, stall = asyncio.get_running_loop(), LEFTOVER_STALL_S if request is None else STALL_S
        size, grown_at, client = -1, loop.time(), self._server(entry_id).client
        while True:
            answered = request is not None and request.done()
            error = request.exception() if answered else None
            try:
                taf = await self.async_find(entry_id, name)
            except TeddyCloudApiError as err:               # a hiccup, or teddyCloud restarts: the stall limit decides
                _LOGGER.debug("teddycloud: cannot see the progress of %s: %s", name, err)
                taf = Taf(size)
            if taf and taf.ready:
                return taf
            if taf and taf.size > size:
                size, grown_at = taf.size, loop.time()
                progress("encode", size / rate)
            refused = answered and not isinstance(error, TeddyCloudConnectionError)   # it answered, and there is no finished file
            if refused or loop.time() - grown_at > stall:
                if taf and taf.size >= 0:
                    try:
                        await client.delete_library_file(f"/{LIBRARY_DIR}/{name}.taf")
                    except TeddyCloudApiError as err:
                        _LOGGER.debug("teddycloud: could not delete the unfinished %s: %s", name, err)
                if error is not None:
                    raise error
                return None
            await asyncio.sleep(POLL_S)

    async def _make_dir(self, client, parent: str, name: str) -> None:
        if not any(f.get("name") == name and f.get("isDir") for f in await client.list_library(parent)):
            await client.create_library_dir(f"{parent.rstrip('/')}/{name}")

    async def _clean_up(self, client, work: str) -> None:
        """Remove the uploaded pieces. Never more than a note in the log: the result does not depend on it."""
        try:
            if not any(f.get("name") == LIBRARY_DIR for f in await client.list_library("/")) or not any(
                    f.get("name") == work.rsplit("/", 1)[-1] for f in await client.list_library(f"/{LIBRARY_DIR}")):
                return
            for item in await client.list_library(work):
                await client.delete_library_file(f"{work}/{item['name']}")
            await client.delete_library_dir(work)
        except TeddyCloudApiError as err:
            _LOGGER.info("teddycloud: could not tidy up %s in the library: %s", work, err)

    async def async_describe(self, entry_id: str, taf: Taf, key: str, title: str, author: str, tracks: list[str],
                             cover: bytes | None = None) -> None:
        """Title, chapters and picture for teddyCloud's own pages. Nice to have: never fails."""
        client, model = self._server(entry_id).client, f"{MODEL_PREFIX}{key}"
        try:
            if cover:
                await client.upload("/", f"{model}.jpg", cover, special="custom_img")
        except TeddyCloudApiError as err:
            _LOGGER.info("teddycloud: no picture for %s: %s", title, err)
            cover = None
        try:
            await client.upsert_custom_tonie({
                "no": "0", "model": model, "audio_id": [str(taf.audio_id)], "hash": [taf.sha1], "title": title, "series": author or title,
                "episodes": title, "tracks": tracks, "release": "0", "language": "de-de", "category": "audio-play",
                "pic": f"/custom_img/{model}.jpg" if cover else ""})
        except TeddyCloudApiError as err:
            _LOGGER.info("teddycloud: could not store the title of %s: %s", title, err)

    # ---- on the figure and off again ---------------------------------------------------------------------------------------------

    async def async_assign(self, entry_id: str, ruid: str, name: str) -> str:
        """Let the figure play `<name>.taf`; returns the `source` it has now. What it played before is remembered for async_release()."""
        server, ruid = self._server(entry_id), ruid.lower()
        source = f"{SOURCE_PREFIX}{name}.taf"
        try:
            boxes = await self._overlays(server, ruid)
            saved = await self._saved()
            previous = saved["previous"].setdefault(entry_id, {}).setdefault(ruid, {})
            before = {box: await server.client.get_content_json(ruid, box) for box in boxes}
            for box, old in before.items():
                if not str(old.get("source") or "").startswith(SOURCE_PREFIX):          # book after book: the first memory counts
                    previous[box] = {"source": old.get("source") or "", "nocloud": old.get("nocloud") is True,
                                     "live": old.get("live") is True, "tonie_model": old.get("tonie_model") or ""}
            await self._store.async_save(saved)                                          # before anything changes
            for box, old in before.items():
                fields: dict = {"source": source, "nocloud": True, "live": False}
                if str(old.get("tonie_model") or "").startswith(MODEL_PREFIX):
                    fields["tonie_model"] = ""                                           # the name of the previous book; found anew
                await server.client.set_content_json(ruid, box, **fields)
            for box in boxes:                                                            # teddyCloud says OK to anything: look
                tag = await server.client.get_tag_info(ruid, box) or {}
                if tag.get("source") != source or not tag.get("exists"):
                    raise TagAudioError("not_playable", "teddyCloud does not find the converted audiobook")
            return source
        except TeddyCloudConnectionError as err:
            raise TagAudioError("unreachable", str(err)) from err
        except TeddyCloudApiError as err:
            raise TagAudioError("encode_failed", str(err)) from err
        finally:
            await self._changed(entry_id, server, ruid)

    async def async_release(self, entry_id: str, ruid: str) -> None:
        """Take the audiobook off the figure again: it plays what it played before."""
        server, ruid = self._server(entry_id), ruid.lower()
        try:
            boxes = await self._overlays(server, ruid)
            saved = await self._saved()
            previous = saved["previous"].get(entry_id, {}).get(ruid, {})
            for box in boxes:
                now = await server.client.get_content_json(ruid, box)
                if not str(now.get("source") or "").startswith(SOURCE_PREFIX):
                    continue                                                             # changed elsewhere meanwhile: not ours any more
                model = str(now.get("tonie_model") or "")
                old = previous.get(box) or {"source": "", "nocloud": False, "live": False,
                                            "tonie_model": "" if model.startswith(MODEL_PREFIX) else model}
                await server.client.set_content_json(ruid, box, **old)
            if saved["previous"].get(entry_id, {}).pop(ruid, None) is not None:
                await self._store.async_save(saved)
        except TeddyCloudConnectionError as err:
            raise TagAudioError("unreachable", str(err)) from err
        except TeddyCloudApiError as err:
            raise TagAudioError("encode_failed", str(err)) from err
        finally:
            await self._changed(entry_id, server, ruid)

    async def _changed(self, entry_id: str, server: TeddyCloudCoordinator, ruid: str) -> None:
        """The player's cached audio of this figure is out of date now (see content_cache.py)."""
        cache = self._hass.data[DOMAIN].get("_content_cache")
        if cache is not None:
            for box in server.boxes:
                await cache.invalidate(f"{entry_id}_{box['ID']}_{ruid}")
        await server.async_request_refresh()
