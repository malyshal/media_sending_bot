"""Run with the bot stopped: python -m scripts.migrate_dav /old/media."""
import argparse
import asyncio
import hashlib
import time
from pathlib import Path

import httpx

from app.services.dav_cache import LEGACY
from app.services.media_manager import MediaManager


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


async def migrate(source, manager):
    dav = manager.dav
    if not dav or not source.is_dir() or source.resolve() == manager.media_dir.resolve():
        raise ValueError("Configure WebDAV and separate source and local directories")
    files = []
    for path in source.iterdir():
        if path.name.startswith(("raw_", "proc_")):
            if (not LEGACY.fullmatch(path.name) or path.is_symlink() or not path.is_file()
                    or not 0 < path.stat().st_size <= manager.max_size):
                raise ValueError(f"Inspect unsupported cache entry: {path.name}")
            files.append(path)
    if not files:
        raise ValueError("No cached files found")
    async with httpx.AsyncClient(**dav.options) as client:
        for index, path in enumerate(files, 1):
            name = path.name
            mime = {".png": "image/png", ".mp4": "video/mp4"}.get(path.suffix, "image/jpeg")
            etag = None
            previous = dav.query("SELECT name FROM cache WHERE id=?", (name,))
            remote = previous[0][0] if previous else name
            response = await client.head(remote)
            if response.status_code == 404 and not previous:
                remote, etag = await dav.upload(client, path, path.suffix[1:], mime)
            else:
                response.raise_for_status()
            copy, _ = await dav.fetch(client, remote, mime)
            try:
                if digest(path) != digest(copy):
                    raise ValueError(f"WebDAV checksum mismatch: {name}")
            finally:
                copy.unlink(missing_ok=True)
            dav.query("INSERT OR IGNORE INTO cache VALUES (?,?,?,?,?)",
                      (name, remote, mime, etag, time.time()))
            if index % 100 == 0 or index == len(files):
                print(f"Verified {index}/{len(files)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    asyncio.run(migrate(parser.parse_args().source, MediaManager()))
