import asyncio
import time

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.services.media_manager import MediaManager


@pytest.mark.parametrize("deleted,changed", [(False, False), (True, False), (False, True)])
def test_dav_lifecycle(tmp_path, monkeypatch, deleted, changed):
    monkeypatch.setattr(settings, "joydav_url", "https://example.org/dav/space/JoyBot/")
    monkeypatch.setattr(settings, "joydav_user", "bot")
    monkeypatch.setattr(settings, "joydav_password", SecretStr("test"))
    monkeypatch.setattr(settings, "joydav_conditional_delete", True)
    manager = MediaManager(str(tmp_path))
    url = "https://example.org/photo.jpg"
    calls = []

    async def download(self, source, dest):
        dest.write_bytes(b"jpeg")

    def handle(req):
        calls.append(req.method)
        assert req.url.path.startswith("/dav/space/JoyBot/")
        if req.method == "PUT":
            assert req.content == b"jpeg" and req.headers["If-None-Match"] == "*"
            return httpx.Response(201, headers={"ETag": '"version1"'})
        if req.method == "GET":
            return httpx.Response(404 if deleted else 200, content=b"remote")
        assert req.method == "DELETE" and req.headers["If-Match"] == '"version1"'
        return httpx.Response(404 if deleted else 412 if changed else 204)

    manager.dav.options["transport"] = httpx.MockTransport(handle)
    monkeypatch.setattr(MediaManager, "_download_file_stream", download)

    async def scenario():
        await manager.prefetch(url, "jpg")
        assert manager.prefetched(url) and not list(manager.tmp_dir.iterdir())
        await manager.prefetch(url, "jpg")
        if deleted:
            with pytest.raises(httpx.HTTPStatusError):
                await manager.process_media(url, "jpg")
        else:
            path, mime = await manager.process_media(url, "jpg")
            assert path.read_bytes() == b"remote"
            await manager.cleanup_file(path)
        await manager.cleanup_old_media()
        assert calls == ["PUT", "GET"]
        await manager.dav.expire(time.time() + 1)
        assert calls == ["PUT", "GET", "DELETE"]
        assert not manager.prefetched(url)

    asyncio.run(scenario())


@pytest.mark.parametrize("existing,corrupt", [(False, False), (True, False), (True, True)])
def test_migration(tmp_path, monkeypatch, existing, corrupt):
    from scripts.migrate_dav import migrate

    monkeypatch.setattr(settings, "joydav_url", "https://example.org/dav/JoyBot/")
    monkeypatch.setattr(settings, "joydav_user", "bot")
    monkeypatch.setattr(settings, "joydav_password", SecretStr("test"))
    old = MediaManager(tmp_path / "old", local_only=True)
    manager = MediaManager(tmp_path / "new")
    url = "https://example.org/photo.png"
    path = old._raw_path(url) if existing else old._processed_path(url, "image/jpeg")
    path.write_bytes(b"original")

    def handle(req):
        if existing or req.method == "HEAD":
            assert req.url.path.endswith("/" + path.name)
        else:
            assert not req.url.path.endswith("/" + path.name)
        if req.method == "HEAD":
            return httpx.Response(200 if existing else 404)
        if req.method == "PUT":
            assert not existing and req.content == b"original"
            return httpx.Response(201, headers={"ETag": '"v1"'})
        assert req.method == "GET"
        return httpx.Response(200, content=b"changed" if corrupt else b"original")

    manager.dav.options["transport"] = httpx.MockTransport(handle)
    if corrupt:
        with pytest.raises(ValueError, match="checksum"):
            asyncio.run(migrate(old.media_dir, manager))
        assert not manager.prefetched(url)
    else:
        asyncio.run(migrate(old.media_dir, manager))
        assert manager.prefetched(url)
        copy, _ = asyncio.run(manager.process_media(url, "image"))
        assert copy.read_bytes() == b"original"
    assert path.read_bytes() == b"original"


def test_probe(tmp_path, monkeypatch):
    from scripts.check_dav import check

    monkeypatch.setattr(settings, "joydav_url", "https://example.org/dav/JoyBot/")
    monkeypatch.setattr(settings, "joydav_user", "bot")
    monkeypatch.setattr(settings, "joydav_password", SecretStr("test"))
    dav = MediaManager(tmp_path).dav
    files = {}

    def handle(req):
        name = req.url.path
        if req.method == "PUT":
            assert req.headers["If-None-Match"] == "*"
            if name in files:
                return httpx.Response(412)
            files[name] = req.content
            return httpx.Response(201, headers={"ETag": '"version"'})
        if req.method == "DELETE":
            if req.headers["If-Match"] != '"version"':
                return httpx.Response(412)
            del files[name]
            return httpx.Response(204)
        if name not in files:
            return httpx.Response(404)
        return httpx.Response(200, content=files[name])

    dav.options["transport"] = httpx.MockTransport(handle)
    asyncio.run(check(dav))
    assert not files


def test_server_ignoring_preconditions(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "joydav_url", "https://example.org/dav/JoyBot/")
    monkeypatch.setattr(settings, "joydav_user", "public")
    monkeypatch.setattr(settings, "joydav_password", SecretStr("test"))
    monkeypatch.setattr(settings, "joydav_conditional_delete", False)
    manager = MediaManager(tmp_path)
    names = set()

    async def download(self, source, dest):
        dest.write_bytes(b"jpeg")

    def handle(req):
        assert req.method == "PUT"
        assert req.url.path not in names
        names.add(req.url.path)
        return httpx.Response(201, headers={"ETag": '"v1"'})

    manager.dav.options["transport"] = httpx.MockTransport(handle)
    monkeypatch.setattr(MediaManager, "_download_file_stream", download)

    async def scenario():
        for _ in range(2):
            await manager.prefetch("https://example.org/test.jpg", "jpg")
            await manager.dav.expire(time.time() + 1)
        assert len(names) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["normal", "edited", "replaced", "race", "retry", "missing", "collision"])
def test_opencloud_expiry(tmp_path, monkeypatch, case):
    monkeypatch.setattr(settings, "joydav_url", "https://example.org/dav/JoyBot/")
    monkeypatch.setattr(settings, "joydav_user", "public")
    monkeypatch.setattr(settings, "joydav_password", SecretStr("test"))
    monkeypatch.setattr(settings, "joydav_opencloud_cleanup", True)
    dav = MediaManager(tmp_path).dav
    name = "a" * 64 + ".jpg"
    other = "b" * 64 + ".jpg"
    identity = ("bot-id", '"v1"')
    foreign = ("user-id", '"v1"')
    objects = {name: identity, other: foreign}
    deleted = []
    attempts = []

    def handle(req):
        key = req.url.path.split("/")[-1]
        assert key != other
        if req.method == "HEAD":
            if key not in objects:
                return httpx.Response(404)
            fid, tag = objects[key]
            return httpx.Response(200, headers={"OC-FileId": fid, "ETag": tag})
        if req.method == "MOVE":
            dst = req.headers["Destination"].split("/")[-1]
            assert req.headers["Overwrite"] == "F"
            if case == "collision":
                objects[dst] = foreign
                return httpx.Response(412)
            if case == "race" and key == name:
                objects[key] = foreign
            objects[dst] = objects.pop(key)
            return httpx.Response(201)
        assert req.method == "DELETE" and key != name
        attempts.append(key)
        if case == "retry" and len(attempts) == 1:
            return httpx.Response(503)
        deleted.append(objects.pop(key))
        return httpx.Response(204)

    dav.options["transport"] = httpx.MockTransport(handle)
    now = time.time()
    dav.record_upload(name, *identity, now)
    dav.query("INSERT INTO cache VALUES (?,?,?,?,?)", ("x", other, "image/jpeg", '"v1"', 0))
    asyncio.run(dav.expire(now + 1))
    assert not attempts and objects[name] == identity
    dav.query("UPDATE uploads SET created=?", (now - 48 * 3600 - 1,))
    if case == "edited":
        objects[name] = ("bot-id", '"v2"')
    if case == "replaced":
        objects[name] = foreign
    if case == "missing":
        del objects[name]
    asyncio.run(dav.expire(now))
    if case == "collision":
        assert dav.query("SELECT staged FROM uploads") == [(None,)]
    if case == "retry":
        assert dav.query("SELECT staged FROM uploads")[0][0] == attempts[0]
        asyncio.run(dav.expire(now))
    assert objects[other] == foreign
    assert deleted == ([identity] if case in ("normal", "retry") else [])
    if case in ("race", "replaced"):
        assert objects[name] == foreign
