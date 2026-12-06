"""Build-time content-hash asset versioning & manifest sync for product_site/*.html.

Usage:
  python backend/build_assets.py            # Update ?v=<sha256[:12]> in HTML and write .asset_manifest.json
  python backend/build_assets.py --check    # Verify all HTML JS/CSS references match current content hashes
  python backend/build_assets.py --emit-dist product_site/dist_assets
                                            # Emit <stem>.<hash12>.<ext> copies alongside existing files
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(BASE, "product_site")
MANIFEST_PATH = os.path.join(SITE_DIR, ".asset_manifest.json")

_REF_RE = re.compile(
    r"""(?P<prefix><(?:script\b[^>]*\bsrc|link\b[^>]*\bhref)=["'])(?P<ref>[^"']+)(?P<suffix>["'])""",
    re.I,
)


def file_digest12(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:12]


def collect_code_assets():
    assets = {}
    for fn in sorted(os.listdir(SITE_DIR)):
        if fn.startswith("_"):
            continue
        if not fn.lower().endswith((".js", ".css")):
            continue
        full = os.path.join(SITE_DIR, fn)
        if os.path.isfile(full):
            assets[fn] = file_digest12(full)
    return assets


def list_html_files():
    return sorted(
        fn for fn in os.listdir(SITE_DIR) if fn.endswith(".html") and not fn.startswith("_")
    )


def rewrite_or_check(check_only=False, emit_dist=None):
    assets = collect_code_assets()
    html_files = list_html_files()
    stale = []
    updated_files = []

    for fn in html_files:
        fpath = os.path.join(SITE_DIR, fn)
        with open(fpath, "r", encoding="utf-8") as f:
            orig = f.read()

        def _replace(m):
            ref = m.group("ref").strip()
            if ref.startswith(("http://", "https://", "//", "data:", "#")):
                return m.group(0)
            clean_ref = ref.split("?", 1)[0].split("#", 1)[0].lstrip("/")
            if clean_ref not in assets:
                return m.group(0)
            expected = f"{clean_ref}?v={assets[clean_ref]}"
            if ref != expected:
                stale.append((fn, ref, expected))
            return f"{m.group('prefix')}{expected}{m.group('suffix')}"

        new_txt = _REF_RE.sub(_replace, orig)
        if not check_only and new_txt != orig:
            with open(fpath, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_txt)
            updated_files.append(fn)

    if check_only:
        if not os.path.isfile(MANIFEST_PATH):
            stale.append((".asset_manifest.json", "missing", "present"))
        else:
            try:
                with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                if manifest.get("assets") != assets:
                    stale.append((".asset_manifest.json", "outdated", "synced"))
            except Exception:
                stale.append((".asset_manifest.json", "corrupt", "valid json"))
        if stale:
            for fn, got, exp in stale:
                print(f"[STALE] {fn}: {got} != {exp}")
            return 1
        print(f"ASSET CHECK OK: {len(assets)} assets across {len(html_files)} HTML files match SHA-256 hashes")
        return 0

    manifest_data = {"version": 1, "assets": assets}
    with open(MANIFEST_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest_data, f, ensure_ascii=False, indent=2)

    if emit_dist:
        dist_dir = os.path.abspath(emit_dist)
        os.makedirs(dist_dir, exist_ok=True)
        for fn, digest in assets.items():
            stem, ext = os.path.splitext(fn)
            src = os.path.join(SITE_DIR, fn)
            dst = os.path.join(dist_dir, f"{stem}.{digest}{ext}")
            if not os.path.isfile(dst):
                shutil.copy2(src, dst)

    print(
        f"ASSET BUILD OK: {len(assets)} assets hashed, {len(updated_files)} HTML files updated"
    )
    return 0


def main():
    parser = argparse.ArgumentParser(description="夜息静态资源指纹构建工具")
    parser.add_argument("--check", action="store_true", help="只检查 HTML 引用与清单是否最新")
    parser.add_argument("--emit-dist", default=None, help="可选：额外输出带指纹文件名副本的目录")
    args = parser.parse_args()
    sys.exit(rewrite_or_check(check_only=args.check, emit_dist=args.emit_dist))


if __name__ == "__main__":
    main()
