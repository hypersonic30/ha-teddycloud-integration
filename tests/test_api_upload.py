"""Uploading to teddyCloud, against a real socket whose receiver has the bug of 0.7.1 (see TeddyCloudApiClient.upload)."""
from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import aiohttp
import pytest

from custom_components.teddycloud import api


class BuggyServer:
    """Stores an empty file when a read ends exactly behind the form header - and says OK."""

    def __init__(self, broken: int = 0) -> None:
        self.files: dict[str, bytes] = {}
        self.posts, self.broken = 0, broken

    async def handle(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        if head.startswith("GET"):
            body = json.dumps({"files": [{"name": n, "size": len(d)} for n, d in self.files.items()]}).encode()
        else:
            self.posts += 1
            left, boundary = int(re.search(r"(?i)content-length: (\d+)", head)[1]), re.search(r"boundary=(\w+)", head)[1].encode()
            data, first = b"", None
            while left:
                chunk = await reader.read(min(left, 1 << 20))
                if first is None and b"\r\n\r\n" in data + chunk:
                    first = (data + chunk).endswith(b"\r\n\r\n")
                data, left = data + chunk, left - len(chunk)
            part, content = data.split(b"\r\n\r\n", 1)
            content = content[:content.rindex(b"\r\n--" + boundary)]
            self.files[re.search(rb'filename="([^"]*)"', part)[1].decode()] = b"" if first or self.posts <= self.broken else content
            body = b"OK"
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        await writer.drain()
        writer.close()


@pytest.fixture
async def connect(monkeypatch, socket_enabled):
    opened = []

    async def _connect(server):
        listener = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver()))
        opened.extend((listener, session))
        monkeypatch.setattr(api, "async_get_clientsession", lambda *a, **k: session)

        async def run(func, *args):
            return await asyncio.get_running_loop().run_in_executor(None, func, *args)

        return api.TeddyCloudApiClient(SimpleNamespace(async_add_executor_job=run), f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}")

    yield _connect
    for thing in opened:
        result = thing.close()
        if result is not None:
            await result


@pytest.mark.parametrize("size", [1, 300_000, 700_001])
async def test_file_arrives_complete(connect, tmp_path, size):
    server, path = BuggyServer(), tmp_path / "a.mp3"
    path.write_bytes(bytes(i % 251 for i in range(size)))
    client = await connect(server)
    await client.upload("/x", "001.mp3", path)
    await client.upload("/x", "cover.jpg", b"jpg", special="custom_img")
    assert server.files == {"001.mp3": path.read_bytes(), "cover.jpg": b"jpg"} and server.posts == 2


async def test_file_that_arrived_empty_is_sent_again(connect):
    server = BuggyServer(broken=2)
    await (await connect(server)).upload("/x", "a", b"abc")
    assert server.files == {"a": b"abc"} and server.posts == 3


async def test_giving_up_is_an_error(connect):
    with pytest.raises(api.TeddyCloudApiError, match="did not arrive"):
        await (await connect(BuggyServer(broken=99))).upload("/x", "a", b"abc")
