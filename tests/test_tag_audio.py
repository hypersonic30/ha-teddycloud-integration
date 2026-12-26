"""Audiobook on a figure (tag_audio.py), against an in-memory teddyCloud that behaves as measured with 0.7.1."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.teddycloud import tag_audio
from custom_components.teddycloud.api import TeddyCloudApiError, TeddyCloudConnectionError
from custom_components.teddycloud.coordinator import _build_library
from custom_components.teddycloud.tag_audio import TagAudio, TagAudioError

from .conftest import FakeStore

ORIGINAL, BLANK = "aabbccdd500304e0", "11223344500304e0"


class FakeCloud:
    """The TeddyCloudApiClient methods tag_audio.py uses."""

    def __init__(self) -> None:
        self.dirs: dict[str, dict[str, dict]] = {"/": {}}
        self.tags = {
            ORIGINAL: {"source": "", "nocloud": False, "live": False, "tonie_model": "10000119"},
            BLANK: {"source": "", "nocloud": True, "live": True, "tonie_model": ""},
        }
        self.cached = {ORIGINAL}
        self.last = BLANK
        self.steps = 3                  # listings until a conversion is finished
        self.encode_error: Exception | None = None
        self.running: dict | None = None
        self.encoded: list[tuple[list[str], str]] = []
        self.custom: list[dict] = []
        self.down = False
        self.writes: list[tuple[str, str, dict]] = []

    def _check(self) -> None:
        if self.down:
            raise TeddyCloudConnectionError("down")

    async def get_setting(self, key, overlay):
        self._check()
        return {"internal.last_ruid": self.last.upper(), "encode.bitrate": "96"}[key]

    async def fetch_tag_index(self, overlay):
        self._check()
        return [await self.get_tag_info(r, overlay) for r in self.tags]

    async def get_tag_info(self, ruid, overlay):
        t = self.tags[ruid]
        name = t["source"].rsplit("/", 1)[-1]
        there = name in self.dirs.get("/hoerbuecher", {}) if t["source"] else ruid in self.cached
        custom = next((c for c in self.custom if there and t["source"] and name in self.dirs["/hoerbuecher"]
                       and c["hash"] == [self.dirs["/hoerbuecher"][name]["tafHeader"]["sha1Hash"]]), None)
        if custom and not t["tonie_model"]:
            t["tonie_model"] = custom["model"]
        info = {"model": t["tonie_model"], "series": "", "episode": "", "picture": "/img_unknown.png", "tracks": []}
        as_info = custom and {"model": custom["model"], "series": custom["series"], "episode": custom["episodes"],
                              "picture": custom["pic"], "tracks": custom["tracks"]}
        if t["tonie_model"] == "10000119":
            info |= {"series": "Aladdin", "episode": "Aladdin", "picture": "https://cdn.example/a.png"}
        elif as_info:
            info = as_info
        tag = {"ruid": ruid, "uid": "E0:04:03:50:" + ":".join(ruid[i:i + 2] for i in (6, 4, 2, 0)).upper(), "type": "tag", "hide": False,
               "valid": there, "exists": there, "hasCloudAuth": ruid == ORIGINAL, "source": t["source"], "tonieInfo": info,
               "trackSeconds": [0, 60]}
        if as_info and info is not as_info:
            tag["sourceInfo"] = as_info
        return tag

    async def get_content_json(self, ruid, overlay):
        self._check()
        return dict(self.tags[ruid])

    async def set_content_json(self, ruid, overlay, **fields):
        self._check()
        self.writes.append((ruid, overlay, fields))
        self.tags[ruid].update(fields)

    async def list_library(self, path):
        self._check()
        if path not in self.dirs:
            raise TeddyCloudApiError("HTTP 500")
        if self.running and path == "/hoerbuecher":
            job = self.running
            job["left"] -= 1
            entry = self.dirs[path][job["name"]]
            entry["size"] += 1000
            if job["left"] <= 0 and not self.encode_error:
                entry["tafHeader"] = {"sha1Hash": f"{len(self.encoded):040d}", "audioId": 77, "trackSeconds": [0] * job["tracks"],
                                      "size": entry["size"] - 4096}
                self.running = None
                job["done"].set()
        return [{"name": n, **f} for n, f in self.dirs[path].items()]

    async def create_library_dir(self, path):
        parent, _, name = path.rpartition("/")
        assert (parent or "/") in self.dirs and path not in self.dirs, "the parent must exist, the folder must not"
        self.dirs[parent or "/"][name] = {"isDir": True}
        self.dirs[path] = {}

    async def delete_library_file(self, path):
        parent, _, name = path.rpartition("/")
        if name not in self.dirs[parent]:
            raise TeddyCloudApiError("HTTP 500")
        del self.dirs[parent][name]

    async def delete_library_dir(self, path):
        if self.dirs[path]:
            raise TeddyCloudApiError("not empty")
        del self.dirs[path]
        parent, _, name = path.rpartition("/")
        del self.dirs[parent][name]

    async def upload(self, directory, name, source, special="library"):
        self._check()
        if special == "library":        # (the size check is in the client, see test_api_upload.py)
            self.dirs[directory][name] = {"isDir": False, "size": 5}

    async def encode(self, sources, target):
        parent, _, name = target.rpartition("/")
        assert name not in self.dirs[parent], "teddyCloud refuses an existing target"
        for s in sources:
            assert s.rpartition("/")[2] in self.dirs[s.rpartition("/")[0]]
        self.encoded.append((sources, target))
        self.dirs[parent][name] = {"isDir": False, "size": 0, "tafHeader": {"sha1Hash": "0" * 40, "audioId": 77, "trackSeconds": [], "size": 2147479551}}
        self.running = {"name": name, "left": self.steps, "tracks": len(sources), "done": asyncio.Event()}
        if self.encode_error:
            self.running = None
            self.dirs[parent][name] = {"isDir": False, "size": 4096, "tafHeader": {"sha1Hash": "0002a91c" + "0" * 32, "audioId": 77, "size": 0}}
            raise self.encode_error             # random bytes where the hash belongs, as seen on the real server
        await self.running["done"].wait()

    async def upsert_custom_tonie(self, entry):
        self.custom.append(entry)


class FakeCache:
    def __init__(self) -> None:
        self.dropped: list[str] = []

    async def invalidate(self, key):
        self.dropped.append(key)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(tag_audio, "Store", FakeStore)
    monkeypatch.setattr(tag_audio, "POLL_S", 0.001)
    monkeypatch.setattr(tag_audio, "STALL_S", 0.1)
    monkeypatch.setattr(tag_audio, "LEFTOVER_STALL_S", 0.05)
    cloud, cache = FakeCloud(), FakeCache()
    refreshed: list[int] = []

    async def refresh():
        refreshed.append(1)

    server = SimpleNamespace(client=cloud, boxes=[{"ID": "box1", "boxName": "Kinderzimmer"}], async_request_refresh=refresh,
                             data={"box1": SimpleNamespace(settings={"cloud.enabled": False})})
    hass = SimpleNamespace(data={"teddycloud": {"_content_cache": cache, "srv": server}})
    files = [tmp_path / "a.mp3", tmp_path / "b.m4a"]
    for f in files:
        f.write_bytes(b"x")
    return SimpleNamespace(tags=TagAudio(hass), cloud=cloud, cache=cache, server=server, files=files, refreshed=refreshed, hass=hass)


async def _book(env, name="Mond [1]", ruid=ORIGINAL):
    taf = await env.tags.async_convert("srv", name, env.files)
    await env.tags.async_describe("srv", taf, name[-2], name, "Mara", ["Eins", "Zwei"], b"jpg")
    await env.tags.async_assign("srv", ruid, name)
    return taf


async def test_figures_original_blank_and_last_placed(env):
    blank, original = await env.tags.async_figures()
    assert (blank["ruid"], blank["kind"], blank["last"], blank["name"], blank["short"]) == (BLANK, "blank", True, "", "2211")
    assert (original["kind"], original["name"], original["last"], original["picture"]) == ("original", "Aladdin", False, "https://cdn.example/a.png")
    assert original["original_safe"] is True and original["boxes"] == ["Kinderzimmer"] and original["content"] is None
    env.cloud.cached.clear()                                      # no copy, and the cloud is off: it could not be brought back
    assert next(f for f in await env.tags.async_figures() if f["ruid"] == ORIGINAL)["original_safe"] is False
    env.server.data["box1"].settings["cloud.enabled"] = True
    assert next(f for f in await env.tags.async_figures() if f["ruid"] == ORIGINAL)["original_safe"] is True


async def test_figure_known_to_two_boxes_is_listed_once(env):
    env.server.boxes.append({"ID": "box2", "boxName": "Reise"})
    figures = await env.tags.async_figures()
    assert len(figures) == 2 and figures[0]["boxes"] == ["Kinderzimmer", "Reise"]


async def test_no_answer_is_an_error_not_an_empty_list(env):
    env.cloud.down = True
    with pytest.raises(TagAudioError) as err:
        await env.tags.async_figures()
    assert err.value.code == "unreachable"


async def test_convert_makes_one_chapter_per_file_and_tidies_up(env):
    seen = []
    taf = await env.tags.async_convert("srv", "Mond [1]", env.files, lambda step, done: seen.append((step, done)))
    assert taf.ready and taf.tracks == 2
    (sources, target), = env.cloud.encoded
    assert [s.rsplit("/", 1)[1] for s in sources] == ["001.mp3", "002.m4a"] and target == "/hoerbuecher/Mond [1].taf"
    assert list(env.cloud.dirs) == ["/", "/hoerbuecher"] and list(env.cloud.dirs["/hoerbuecher"]) == ["Mond [1].taf"]
    assert seen[:3] == [("upload", 0), ("upload", 1), ("encode", 0)] and seen[-1][0] == "encode" and seen[-1][1] > 0


async def test_resume_finds_the_finished_file_only(env):
    assert await env.tags.async_resume("srv", "Mond [1]") is None
    await env.tags.async_convert("srv", "Mond [1]", env.files)
    assert (await env.tags.async_resume("srv", "Mond [1]")).ready


@pytest.mark.parametrize("made, code, ok", [(3, 0, True), (2, 0, False), (3, 1, False)])
async def test_split_calls_ffmpeg_and_checks_the_result(env, monkeypatch, tmp_path, made, code, ok):
    seen = []

    async def spawn(*command, **kw):
        seen.extend(command)
        for i in range(made):
            (tmp_path / f"{i:03d}.mka").write_bytes(b"x")

        async def communicate():
            return b"", b"complaint"
        return SimpleNamespace(communicate=communicate, returncode=code)

    async def run(func, *args):
        return func(*args)

    env.hass.async_add_executor_job = run
    monkeypatch.setattr(tag_audio, "get_ffmpeg_manager", lambda hass: SimpleNamespace(binary="/bin/ff"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    if ok:
        assert [p.name for p in await env.tags.async_split(env.files, [0, 60.5, 200], tmp_path)] == ["000.mka", "001.mka", "002.mka"]
        assert seen[0] == "/bin/ff" and seen[seen.index("-segment_times") + 1] == "60.500,200.000" and seen[seen.index("-c") + 1] == "copy"
        assert (tmp_path / "files.txt").read_text() == f"file '{env.files[0]}'\nfile '{env.files[1]}'\n"
    else:
        with pytest.raises(TagAudioError) as err:
            await env.tags.async_split(env.files, [0, 60.5, 200], tmp_path)
        assert err.value.code == "split_failed"


async def test_finished_taf_is_reused(env):
    await env.tags.async_convert("srv", "Mond [1]", env.files)
    await env.tags.async_convert("srv", "Mond [1]", env.files)
    assert len(env.cloud.encoded) == 1


async def test_after_a_restart_a_running_conversion_is_followed(env):
    env.cloud.dirs |= {"/hoerbuecher": {"Mond [1].taf": {"isDir": False, "size": 9, "tafHeader": {"sha1Hash": "0" * 40}}}}
    env.cloud.dirs["/"]["hoerbuecher"] = {"isDir": True}
    env.cloud.encoded.append(([], ""))
    env.cloud.running = {"name": "Mond [1].taf", "left": 4, "tracks": 2, "done": asyncio.Event()}
    work = tag_audio._work_dir("Mond [1]")
    env.cloud.dirs["/hoerbuecher"][work.rsplit("/", 1)[1]] = {"isDir": True}
    env.cloud.dirs[work] = {"001.mp3": {"isDir": False, "size": 1}}
    assert (await env.tags.async_resume("srv", "Mond [1]")).ready
    assert len(env.cloud.encoded) == 1                            # not started a second time
    assert list(env.cloud.dirs["/hoerbuecher"]) == ["Mond [1].taf"]       # the uploaded pieces are gone


async def test_abandoned_half_file_is_replaced(env):
    env.cloud.dirs |= {"/hoerbuecher": {"Mond [1].taf": {"isDir": False, "size": 9, "tafHeader": {"sha1Hash": "0" * 40}}}}
    env.cloud.dirs["/"]["hoerbuecher"] = {"isDir": True}
    assert (await env.tags.async_convert("srv", "Mond [1]", env.files)).ready
    assert len(env.cloud.encoded) == 1


async def test_refused_conversion_leaves_nothing_behind(env):
    env.cloud.encode_error = TeddyCloudApiError("HTTP 500 broken audio")
    with pytest.raises(TagAudioError) as err:
        await env.tags.async_convert("srv", "Mond [1]", env.files)
    assert err.value.code == "encode_failed" and "broken audio" in err.value.message
    assert env.cloud.dirs["/hoerbuecher"] == {}


async def test_lost_connection_while_encoding_is_not_a_failure(env):
    real = env.cloud.encode

    async def encode(sources, target):
        task = asyncio.create_task(real(sources, target))
        await asyncio.sleep(0)
        env.keep = task
        raise TeddyCloudConnectionError("connection reset")

    env.cloud.encode = encode
    assert (await env.tags.async_convert("srv", "Mond [1]", env.files)).ready


@pytest.mark.parametrize("name", ["", "a/b", "x\\y", "ü" * 101])
async def test_bad_names_are_refused(env, name):
    with pytest.raises(TagAudioError) as err:
        await env.tags.async_convert("srv", name, env.files)
    assert err.value.code == "bad_request" and list(env.cloud.dirs) == ["/"]


async def test_too_many_chapters_are_refused(env):
    with pytest.raises(TagAudioError):
        await env.tags.async_convert("srv", "x", env.files * 50)


async def test_assign_and_release_an_original(env):
    before = dict(env.cloud.tags[ORIGINAL])
    await _book(env)
    assert env.cloud.tags[ORIGINAL] == before | {"source": "lib://hoerbuecher/Mond [1].taf", "nocloud": True}
    figure = next(f for f in await env.tags.async_figures() if f["ruid"] == ORIGINAL)
    assert (figure["kind"], figure["name"], figure["content"], figure["own"]) == ("original", "Aladdin", "Mond [1]", True)
    assert env.cache.dropped == [f"srv_box1_{ORIGINAL}"] and env.refreshed and figure["playable"] is True
    env.cloud.dirs["/hoerbuecher"].clear()
    assert next(f for f in await env.tags.async_figures() if f["ruid"] == ORIGINAL)["playable"] is False
    await env.tags.async_release("srv", ORIGINAL)
    assert env.cloud.tags[ORIGINAL] == before


async def test_book_after_book_release_brings_back_the_first_state(env):
    before = dict(env.cloud.tags[BLANK])
    await _book(env, "Mond [1]", BLANK)
    await _book(env, "Meer [2]", BLANK)
    figure = next(f for f in await env.tags.async_figures() if f["ruid"] == BLANK)
    assert (figure["kind"], figure["content"]) == ("custom", "Meer [2]")          # not the title of the first book
    await env.tags.async_release("srv", BLANK)
    assert env.cloud.tags[BLANK] == before


async def test_own_content_of_a_figure_comes_back(env):
    env.cloud.tags[BLANK] |= {"source": "lib://eigenes/lied.taf"}
    await _book(env, ruid=BLANK)
    await env.tags.async_release("srv", BLANK)
    assert env.cloud.tags[BLANK]["source"] == "lib://eigenes/lied.taf"


async def test_release_leaves_foreign_content_alone(env):
    await _book(env)
    env.cloud.tags[ORIGINAL]["source"] = "lib://eigenes/lied.taf"                 # changed in teddyCloud meanwhile
    env.cloud.writes.clear()
    await env.tags.async_release("srv", ORIGINAL)
    assert env.cloud.writes == []


async def test_release_without_memory_unlocks_the_original(env):
    env.cloud.tags[ORIGINAL] |= {"source": "lib://hoerbuecher/x.taf", "nocloud": True}
    await env.tags.async_release("srv", ORIGINAL)
    assert env.cloud.tags[ORIGINAL] == {"source": "", "nocloud": False, "live": False, "tonie_model": "10000119"}


async def test_assign_notices_when_the_file_is_not_there(env):
    with pytest.raises(TagAudioError) as err:
        await env.tags.async_assign("srv", ORIGINAL, "gibt es nicht")
    assert err.value.code == "not_playable"


async def test_unknown_figure_and_server(env):
    for server, code in (("srv", "unknown_figure"), ("other", "unreachable"), ("_content_cache", "unreachable")):
        with pytest.raises(TagAudioError) as err:
            await env.tags.async_assign(server, "0" * 16, "x")
        assert err.value.code == code


async def test_names_for_figures(env):
    await env.tags.async_set_name(BLANK, " Eule ")
    assert (await env.tags.async_figures())[0]["name"] == "Eule"
    await env.tags.async_set_name(BLANK, "")
    assert (await env.tags.async_figures())[0]["name"] == ""
    with pytest.raises(TagAudioError):
        await env.tags.async_set_name("../x", "Eule")


async def test_library_of_the_box_shows_what_is_played(env):
    await _book(env)
    item, = _build_library([await env.cloud.get_tag_info(ORIGINAL, "")], "srv", "box1")
    assert (item["title"], item["model"], item["picture"]) == ("Mond [1]", "10000119", None)
    assert [c["title"] for c in item["chapters"]] == ["Eins", "Zwei"]
