"""One dedicated OpenCloud folder. Local SQLite stores ownership, never media."""
import asyncio
import hashlib
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing
from urllib.parse import urlsplit

import httpx


LEGACY = re.compile(r"(?:raw_[0-9a-f]{24}\.(?:jpg|jpeg|png|bin)|proc_[0-9a-f]{24}\.(?:jpg|mp4))")


def valid_name(name):
    return LEGACY.fullmatch(name) or re.fullmatch(r"[0-9a-f]{64}\.[a-z0-9]{1,5}", name)


class DavCache:
    def __init__(self, manager, settings, transport=None):
        self.manager = manager
        self.conditional_delete = settings.joydav_conditional_delete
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
        return name, result.headers.get("etag")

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

    async def expire(self, cutoff):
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
