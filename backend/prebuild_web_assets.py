"""Prebuild lightweight 60s MP3 web preview caches for oversized assets in sound_catalog."""

import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import server  # noqa: E402
import sound_catalog  # noqa: E402


def prebuild():
    built = 0
    reused = 0
    skipped = 0
    total_bytes = 0
    for item in sound_catalog.ALL_SOUNDS:
        rel = item["rel_path"]
        orig = os.path.join(BASE, rel)
        if not os.path.isfile(orig):
            continue
        size = os.path.getsize(orig)
        if size <= server.WEB_ASSET_THRESHOLD:
            skipped += 1
            continue
        digest_key = server._web_asset_cache_path(rel, os.stat(orig))
        existed = os.path.isfile(digest_key) and os.path.getsize(digest_key) > 0
        out_path = server._get_web_asset_path(rel, orig)
        if out_path != orig and os.path.isfile(out_path):
            total_bytes += os.path.getsize(out_path)
            if existed:
                reused += 1
            else:
                built += 1
        else:
            skipped += 1
    print(
        f"PREBUILD WEB ASSETS: built={built}, reused={reused}, skipped={skipped}, "
        f"cache_mb={total_bytes / (1024 * 1024):.2f}"
    )
    return {"built": built, "reused": reused, "skipped": skipped, "total_bytes": total_bytes}


if __name__ == "__main__":
    prebuild()
