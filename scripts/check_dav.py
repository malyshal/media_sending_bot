"""Probe a fresh random object only. No existing objects are modified."""
import asyncio
import secrets

import httpx

from app.services.media_manager import MediaManager


async def check(dav):
    name = secrets.token_hex(32) + ".bin"
    data = secrets.token_bytes(32)
    async with httpx.AsyncClient(**dav.options) as client:
        created = await client.put(name, content=data, headers={"If-None-Match": "*"})
        if created.status_code != 201:
            raise RuntimeError(f"Probe PUT: {created.status_code} ({name})")
        tag = created.headers.get("etag")
        if not tag or not tag.startswith('"') or not tag.endswith('"'):
            raise RuntimeError(f"No strong PUT ETag. Inspect probe {name}")
        copy = await client.get(name)
        if copy.status_code != 200 or copy.content != data:
            raise RuntimeError(f"Probe GET: {copy.status_code}")
        stale = await client.delete(name, headers={"If-Match": '"stale-probe"'})
        if stale.status_code == 412:
            result = await client.delete(name, headers={"If-Match": tag})
            result.raise_for_status()
        elif stale.status_code in (200, 204):
            print("Server ignores If-Match. Keep JOYDAV_CONDITIONAL_DELETE=false")
            if dav.conditional_delete:
                raise RuntimeError("Unsafe conditional deletion enabled")
        else:
            raise RuntimeError(f"Probe DELETE: {stale.status_code}")
        if (await client.head(name)).status_code != 404:
            raise RuntimeError(f"Probe still present or HEAD unsupported: {name}")
        print("WebDAV checks passed")


if __name__ == "__main__":
    asyncio.run(check(MediaManager().dav))
