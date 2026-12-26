"""Minimal REST client for a teddyCloud server.

teddyCloud's settings API is intentionally simple: reads/writes of a single
key are plain text (no JSON envelope), and /api/settings/set/<key> replies
with HTTP 200 and an empty body even for a key that doesn't exist — so the
only reliable way to confirm a write took effect is to read the value back
afterwards. The coordinator does that by requesting a refresh right after any
write instead of trusting the response body.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
import json
import logging
from pathlib import Path
from typing import Any
import uuid

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import REQUEST_TIMEOUT, UPLOAD_TIMEOUT

_LOGGER = logging.getLogger(__name__)
UPLOAD_CHUNK = 256 * 1024
UPLOAD_TRIES = 3


class TeddyCloudApiError(Exception):
    """Raised when a teddyCloud server can't be reached or returns an error."""


class TeddyCloudConnectionError(TeddyCloudApiError):
    """No answer (as opposed to an answer that says no)."""


def build_base_url(host: str, port: int, ssl: bool) -> str:
    """Build the base URL for a teddyCloud server from its config entry fields."""
    scheme = "https" if ssl else "http"
    return f"{scheme}://{host}:{port}"


class TeddyCloudApiClient:
    """Thin async wrapper around the teddyCloud REST API."""

    def __init__(self, hass: HomeAssistant, base_url: str, verify_ssl: bool = True) -> None:
        self._hass = hass
        self._base_url = base_url.rstrip("/")
        self._verify_ssl = verify_ssl

    @property
    def _session(self) -> aiohttp.ClientSession:
        return async_get_clientsession(self._hass, verify_ssl=self._verify_ssl)

    async def _get_text(self, path: str, params: dict | None = None) -> str:
        try:
            async with self._session.get(
                f"{self._base_url}{path}",
                params=params,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
                return await resp.text()
        except aiohttp.ClientResponseError as err:
            raise TeddyCloudApiError(str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise TeddyCloudConnectionError(str(err) or type(err).__name__) from err

    async def _get_json(self, path: str, params: dict | None = None) -> Any:
        text = await self._get_text(path, params)
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            raise TeddyCloudApiError(f"Invalid JSON from {path}: {err}") from err

    async def get_boxes(self) -> list[dict]:
        """Return the list of boxes known to this teddyCloud server."""
        data = await self._get_json("/api/getBoxes")
        return data.get("boxes", [])

    async def get_settings_index(self, overlay: str) -> dict[str, Any]:
        """Return {settingID: typed value} for every non-internal setting."""
        data = await self._get_json("/api/settings/getIndex", params={"overlay": overlay})
        return {opt["ID"]: opt["value"] for opt in data.get("options", [])}

    async def get_setting(self, key: str, overlay: str) -> str:
        """Return the raw text value of a single setting (incl. internal.* keys)."""
        text = await self._get_text(f"/api/settings/get/{key}", params={"overlay": overlay})
        return text.strip()

    async def set_setting(self, key: str, overlay: str, value: str) -> None:
        """Write a single setting. Success can only be confirmed by re-reading it."""
        try:
            async with self._session.post(
                f"{self._base_url}/api/settings/set/{key}",
                params={"overlay": overlay},
                data=value,
                headers={"Content-Type": "text/plain"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise TeddyCloudApiError(str(err)) from err

    async def get_tag_info(self, ruid: str, overlay: str) -> dict | None:
        """Return the tagInfo dict for a ruid, or None if unavailable."""
        if not ruid:
            return None
        try:
            data = await self._get_json("/api/getTagInfo", params={"ruid": ruid, "overlay": overlay})
        except TeddyCloudApiError as err:
            _LOGGER.debug("teddycloud: getTagInfo failed for ruid %s: %s", ruid, err)
            return None
        return data.get("tagInfo")

    async def get_tag_index(self, overlay: str) -> list[dict]:
        """Return every cached tag for this box, or [] if unavailable."""
        try:
            return await self.fetch_tag_index(overlay)
        except TeddyCloudApiError as err:
            _LOGGER.debug("teddycloud: getTagIndex failed for overlay %s: %s", overlay, err)
            return []

    async def fetch_tag_index(self, overlay: str) -> list[dict]:
        """Like get_tag_index, but says so when teddyCloud does not answer."""
        return (await self._get_json("/api/getTagIndex", params={"overlay": overlay})).get("tags", [])

    async def get_tonies_json_catalog(self) -> list[dict]:
        """Return teddyCloud's full tonies.json catalog: every officially
        released Tonie it knows about (several thousand entries), not
        just ones already in a box's library - teddyCloud downloads and
        keeps this updated from api.revvox.de on its own. Used for the
        wishlist feature (browsing/searching Tonies not yet owned).
        """
        data = await self._get_json("/api/toniesJson")
        return data if isinstance(data, list) else []

    async def _post(self, path: str, *, params: dict | None = None, timeout: float | None = REQUEST_TIMEOUT, **body: Any) -> str:
        try:
            async with self._session.post(
                f"{self._base_url}{path}", params=params, timeout=aiohttp.ClientTimeout(total=timeout), **body,
            ) as resp:
                text = (await resp.text(errors="replace")).strip()
                if resp.status >= 400:
                    raise TeddyCloudApiError(f"HTTP {resp.status} from {path}: {text[:200]}")
                return text
        except (aiohttp.ClientError, TimeoutError) as err:
            raise TeddyCloudConnectionError(f"{path}: {err or type(err).__name__}") from err

    async def list_library(self, path: str) -> list[dict]:
        """The files and folders of one library folder (`/` = the top). Fails for a folder that does not exist."""
        data = await self._get_json("/api/fileIndexV2", params={"special": "library", "path": path})
        return [f for f in data.get("files", []) if f.get("name") != ".."]

    async def create_library_dir(self, path: str) -> None:
        """One level only: the parent has to exist, and a folder that exists already is an error."""
        await self._post("/api/dirCreate", params={"special": "library"}, data=path.strip("/").encode())

    async def delete_library_file(self, path: str) -> None:
        await self._post("/api/fileDelete", params={"special": "library"}, data=path.encode())

    async def delete_library_dir(self, path: str) -> None:
        """Only an empty folder can be deleted."""
        await self._post("/api/dirDelete", params={"special": "library"}, data=path.encode())

    async def upload(self, directory: str, name: str, source: Path | bytes, special: str = "library") -> None:
        """Put one file into an existing library folder; a file on disk is streamed, never held in memory.

        teddyCloud 0.7.1 stores an EMPTY file and still answers "OK" when a network packet happens to end exactly behind the header of the
        form (aiohttp's own FormData sends the two separately, so with it this happened every time). Therefore the body is written here,
        header and first data together, and the size is checked afterwards."""
        size = len(source) if isinstance(source, bytes) else (await self._hass.async_add_executor_job(source.stat)).st_size
        for _ in range(UPLOAD_TRIES):
            boundary = uuid.uuid4().hex
            head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                    f"Content-Type: application/octet-stream\r\n\r\n").encode()
            tail = f"\r\n--{boundary}--\r\n".encode()
            await self._post(
                "/api/fileUpload", params={"special": special, "path": directory}, data=self._upload_body(head, source, tail),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(head) + size + len(tail))},
                timeout=UPLOAD_TIMEOUT)
            listing = await self._get_json("/api/fileIndexV2", params={"special": special, "path": directory})
            stored = next((f.get("size") for f in listing.get("files", []) if f.get("name") == name), None)
            if stored == size:
                return
            _LOGGER.warning("teddycloud: %s arrived with %s instead of %d bytes, sending it again", name, stored, size)
        raise TeddyCloudApiError(f"{name} did not arrive completely")

    async def _upload_body(self, head: bytes, source: Path | bytes, tail: bytes) -> AsyncIterator[bytes]:
        if isinstance(source, bytes):
            yield head + source + tail
            return
        run = self._hass.async_add_executor_job
        handle = await run(source.open, "rb")
        try:
            yield head + await run(handle.read, UPLOAD_CHUNK)
            while chunk := await run(handle.read, UPLOAD_CHUNK):
                yield chunk
            yield tail
        finally:
            await run(handle.close)

    async def encode(self, sources: list[str], target: str) -> None:
        """Turn library files into one TAF, one chapter per source. teddyCloud answers when it is done (about 20 times faster than
        playing it) and carries on even when nobody waits for the answer any more. Hence no time limit here."""
        fields = [("source", s) for s in sources] + [("target", target)]
        await self._post("/api/fileEncode", params={"special": "library"}, data=fields, timeout=None)

    async def get_content_json(self, ruid: str, overlay: str) -> dict:
        """What teddyCloud keeps about one figure (source, nocloud, live, tonie_model ...)."""
        return await self._get_json(f"/content/json/get/{ruid}", params={"overlay": overlay})

    async def set_content_json(self, ruid: str, overlay: str, **fields: str | bool) -> None:
        data = {k: ("true" if v else "false") if isinstance(v, bool) else v for k, v in fields.items()}
        await self._post(f"/content/json/set/{ruid}", params={"overlay": overlay}, data=data)

    async def upsert_custom_tonie(self, entry: dict) -> None:
        """Add or replace one entry of teddyCloud's own title list (tonies.custom.json), found by audio id + hash."""
        await self._post("/api/toniesCustomJsonUpsert", json=entry)

    def build_url(self, path: str) -> str:
        """Turn a server-relative path from an API response into an absolute URL."""
        return f"{self._base_url}{path}"

    def open_content_stream(self, ruid: str, overlay: str):
        """Open a streaming GET to teddyCloud's own content endpoint.

        Always a plain, unranged request: forwarding a client's own Range
        header here is exactly the pattern that used to trigger a real bug
        in teddyCloud's own Range handling (see content_cache.py), so
        callers fetch the full content once and serve Range requests
        themselves from that local cache instead.

        Returns an aiohttp request context manager — the caller enters it
        (`async with`) and streams `.content` itself; this deliberately
        doesn't await or buffer the body. No total timeout: an audio stream
        can run far longer than a normal API call.
        """
        url = self.build_url(f"/content/download/{ruid[0:8].upper()}/{ruid[8:16].upper()}")
        return self._session.get(
            url,
            params={"overlay": overlay, "skip_header": "true"},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=REQUEST_TIMEOUT),
        )
