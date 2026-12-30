"""One dedicated OpenCloud folder. Local SQLite stores ownership, never media."""
import asyncio
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing
from urllib.parse import urlsplit

import httpx


log = logging.getLogger(__name__)
OBJECT = re.compile(r"[0-9a-f]{64}\.[a-z0-9]{1,5}")
LEGACY = re.compile(r"(?:raw_[0-9a-f]{24}\.(?:jpg|jpeg|png|bin)|proc_[0-9a-f]{24}\.(?:jpg|mp4))")


def valid_name(name):
    return LEGACY.fullmatch(name) or OBJECT.fullmatch(name)


class DavCache:
    def __init__(self, manager, settings, transport=None):
        self.manager = manager
        self.opencloud_cleanup = settings.joydav_opencloud_cleanup
        self.conditional_delete = settings.joydav_conditional_delete and not self.opencloud_cleanup
        url = urlsplit(settings.joydav_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment or not url.path.rstrip("/")
                or not settings.joydav_user or not settings.joydav_password):
            raise ValueError("Configure a dedicated HTTPS WebDAV folder and credentials")
        self.options = dict(base_url=url.geturl().rstrip("/") + "/",
                            auth=(settings.joydav_user, settings.joydav_password.get_secret_value()),
                            transport=transport, timeout=90, trust_env=False)
        scope = hashlib.sha256((settings.joydav_user + self.options["base_url"]).encode()).hexdigest()
        self.db = manager.media_dir / f".dav-{scope}.sqlite"
        self.query("CREATE TABLE IF NOT EXISTS cache (id TEXT PRIMARY KEY, name TEXT, "
                   "mime TEXT, etag TEXT, created REAL)")

        self.query("CREATE TABLE IF NOT EXISTS uploads (name TEXT PRIMARY KEY, "
                   "file_id TEXT NOT NULL, etag TEXT NOT NULL, created REAL NOT NULL, staged TEXT)")

    def query(self, sql, args=()):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(sql, args).fetchall()

    @staticmethod
    def key(url):
        return hashlib.sha256(url.encode()).hexdigest()

    def lookup(self, url):
        key = self.key(url)
        proc = "proc_" + self.key(url + "|processed")[:24]
        raw = "raw_" + key[:24]
        ids = (key, proc + ".mp4", proc + ".jpg", raw + ".jpg", raw + ".jpeg",
               raw + ".png", raw + ".bin")
        rows = self.query("SELECT id,name,mime FROM cache WHERE id IN (?,?,?,?,?,?,?)", ids)
        matches = {i: (name, mime) for i, name, mime in rows}
        return next((matches[i] for i in ids if i in matches), None)

    def known(self, url):
        return self.lookup(url) is not None

    async def fetch(self, client, name, mime):
        if not valid_name(name):
            raise ValueError("Invalid media name")
        path = self.manager.tmp_dir / (os.urandom(16).hex() + "." + name.split(".")[-1])
        try:
            async with client.stream("GET", name) as response:
                response.raise_for_status()
                with path.open("xb") as f:
                    async for chunk in response.aiter_bytes():
                        if f.tell() + len(chunk) > self.manager.max_size:
                            raise ValueError("Oversized WebDAV file")
                        f.write(chunk)
                    if not f.tell():
                        raise ValueError("Empty WebDAV file")
            return path, mime
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    async def upload(self, client, path, ext, mime):
        # OpenCloud can ignore If-None-Match. Never reuse an object path.
        name = secrets.token_hex(32) + "." + ext
        if not valid_name(name) or not 0 < path.stat().st_size <= self.manager.max_size:
            raise ValueError(f"Invalid media file: {name}")
        async def chunks():
            with path.open("rb") as source:
                while data := await asyncio.to_thread(source.read, 262144):
                    yield data

        result = await client.put(name, content=chunks(), headers={
            "If-None-Match": "*", "Content-Length": str(path.stat().st_size),
            "Content-Type": mime})
        if result.status_code != 201:
            raise RuntimeError(f"WebDAV create failed: {result.status_code}")
        tag = result.headers.get("etag")
        if self.opencloud_cleanup:
            self.record_upload(name, result.headers.get("oc-fileid"), tag, time.time())
        return name, tag

    def record_upload(self, name, file_id, tag, created):
        if not (OBJECT.fullmatch(name) and file_id and re.fullmatch(r'"[^"]+"', tag or "")):
            log.warning("WebDAV upload lacks reliable identity, preserving object")
            return
        self.query("INSERT OR IGNORE INTO uploads VALUES (?,?,?,?,NULL)",
                   (name, file_id, tag, created))

    async def process(self, url, kind):
        key = self.key(url)
        cached = self.lookup(url)
        async with httpx.AsyncClient(**self.options) as client:
            if cached:
                # A web deletion must not trigger an automatic CDN download.
                return await self.fetch(client, *cached)
            with tempfile.TemporaryDirectory(dir=self.manager.tmp_dir) as tmp:
                local = type(self.manager)(tmp, local_only=True)
                path, mime = await local.process_media(url, kind)
                ext = path.suffix.lower().lstrip(".")
                if not re.fullmatch("[a-z0-9]{1,5}", ext):
                    ext = "bin"
                name, etag = await self.upload(client, path, ext, mime)
                self.query("INSERT OR IGNORE INTO cache VALUES (?,?,?,?,?)",
                           (key, name, mime, etag, time.time()))
                out = self.manager.tmp_dir / (os.urandom(16).hex() + "." + ext)
                path.replace(out)
                return out, mime

    @staticmethod
    async def _identity(client, name):
        response = await client.head(name)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        identity = response.headers.get("oc-fileid"), response.headers.get("etag")
        if not all(identity):
            raise RuntimeError("Incomplete WebDAV identity")
        return identity

    async def _remove_upload(self, client, name, file_id, tag, staged):
        # Never DELETE a published path: this server ignores If-Match.
        expected = (file_id, tag)
        if not OBJECT.fullmatch(name) or (staged is not None and (
                staged == name or not re.fullmatch(r"[0-9a-f]{64}\.tmp", staged))):
            raise ValueError("Invalid upload path")
        current = await self._identity(client, staged) if staged else None
        if current is None:
            if await self._identity(client, name) != expected:
                return  # Manually removed, replaced or edited.
            if not staged:
                staged = secrets.token_hex(32) + ".tmp"
                # Persist before MOVE so a timeout or restart cannot orphan the file.
                changed = self.query("UPDATE uploads SET staged=? WHERE name=? AND staged IS NULL "
                                     "RETURNING name", (staged, name))
                if not changed:
                    raise RuntimeError("Cleanup already running")
            moved = await client.request("MOVE", name, headers={
                "Destination": str(client.base_url.join(staged)), "Overwrite": "F",
                "If-Match": tag})
            if moved.status_code == 412:
                # Destination occupied: choose a fresh path on the next cycle.
                self.query("UPDATE uploads SET staged=NULL WHERE name=? AND staged=?", (name, staged))
            if moved.status_code != 201:
                raise RuntimeError(f"WebDAV MOVE failed: {moved.status_code}")
            current = await self._identity(client, staged)
            if current and current != expected:
                # A replacement raced the MOVE. Never overwrite a new occupant.
                restored = await client.request("MOVE", staged, headers={
                    "Destination": str(client.base_url.join(name)), "Overwrite": "F"})
                if restored.status_code != 201:
                    log.error("WebDAV replacement preserved at %s (original %s)", staged, name)
        if current != expected:
            return
        result = await client.delete(staged, headers={"If-Match": tag})
        if result.status_code not in (200, 204, 404):
            raise RuntimeError(f"WebDAV DELETE failed: {result.status_code}")

    async def _expire_uploads(self, client, cutoff):
        rows = self.query("SELECT name,file_id,etag,staged FROM uploads WHERE created < ?",
                          (cutoff,))
        for row in rows:
            try:
                await self._remove_upload(client, *row)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                log.warning("WebDAV cleanup deferred for %s (%s)", row[0], type(exc).__name__)
                continue
            self.query("DELETE FROM uploads WHERE name=? AND file_id=?", row[:2])

    async def expire(self, cutoff):
        if self.opencloud_cleanup:
            # Retire the URL index independently of transient cloud failures.
            cutoff = min(cutoff, time.time() - 48 * 3600)
            self.query("DELETE FROM cache WHERE created < ?", (cutoff,))
            async with httpx.AsyncClient(**self.options) as client:
                await self._expire_uploads(client, cutoff)
            return
        rows = self.query("SELECT id,name,etag,created FROM cache WHERE created < ?", (cutoff,))
        async with httpx.AsyncClient(**self.options) as client:
            for key, name, etag, created in rows:
                if not valid_name(name):
                    continue
                if self.conditional_delete and etag and re.fullmatch(r'"[^"]+"', etag):
                    response = await client.delete(name, headers={"If-Match": etag})
                    if response.status_code not in (200, 204, 404, 412):
                        raise RuntimeError(f"WebDAV DELETE failed: {response.status_code}")
                self.query("DELETE FROM cache WHERE id=? AND created=?", (key, created))
