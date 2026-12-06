"""Online WAL-safe SQLite + persistent data backup and restore CLI for 夜息.

Usage:
  python backend/backup_data.py backup --out <backup_dir>
  python backend/backup_data.py restore --from <backup_dir> [--data-dir <dir>] [--memory-dir <dir>]
"""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import storage_paths  # noqa: E402

DATA_JSON_FILES = (
    "nowpay_first_paid.json",
    "lineage_edits.json",
    "nowpay_orders.json",
)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _copy_file_atomic(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + f".{secrets.token_hex(4)}.tmp"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _sqlite_backup(src_db, dst_db):
    os.makedirs(os.path.dirname(dst_db), exist_ok=True)
    tmp = dst_db + f".{secrets.token_hex(4)}.tmp"
    src_conn = sqlite3.connect(src_db, timeout=30.0)
    try:
        dst_conn = sqlite3.connect(tmp)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    os.replace(tmp, dst_db)


def run_backup(out_dir, data_dir=None, memory_dir=None):
    data_dir = os.path.abspath(data_dir or storage_paths.get_data_dir())
    memory_dir = os.path.abspath(memory_dir or storage_paths.get_memory_dir())
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    files_manifest = {}

    db_src = os.path.join(data_dir, "users.db")
    if os.path.isfile(db_src):
        db_dst = os.path.join(out_dir, "data", "users.db")
        _sqlite_backup(db_src, db_dst)
        files_manifest["data/users.db"] = {
            "size": os.path.getsize(db_dst),
            "sha256": _sha256_file(db_dst),
        }

    for fname in DATA_JSON_FILES:
        src = os.path.join(data_dir, fname)
        if os.path.isfile(src):
            dst = os.path.join(out_dir, "data", fname)
            _copy_file_atomic(src, dst)
            files_manifest["data/" + fname] = {
                "size": os.path.getsize(dst),
                "sha256": _sha256_file(dst),
            }

    if os.path.isdir(memory_dir):
        for root, _, filenames in os.walk(memory_dir):
            for fn in sorted(filenames):
                if fn.startswith(".") or fn.endswith(".tmp"):
                    continue
                src = os.path.join(root, fn)
                rel = os.path.relpath(src, memory_dir).replace("\\", "/")
                dst = os.path.join(out_dir, "memory", rel.replace("/", os.sep))
                _copy_file_atomic(src, dst)
                files_manifest["memory/" + rel] = {
                    "size": os.path.getsize(dst),
                    "sha256": _sha256_file(dst),
                }

    manifest = {
        "version": 1,
        "created_at": time.time(),
        "source_data_dir": data_dir,
        "source_memory_dir": memory_dir,
        "files": files_manifest,
    }
    manifest_path = os.path.join(out_dir, "manifest.json")
    tmp_manifest = manifest_path + f".{secrets.token_hex(4)}.tmp"
    with open(tmp_manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    os.replace(tmp_manifest, manifest_path)
    return manifest


def run_restore(backup_dir, data_dir=None, memory_dir=None):
    backup_dir = os.path.abspath(backup_dir)
    data_dir = os.path.abspath(data_dir or storage_paths.get_data_dir())
    memory_dir = os.path.abspath(memory_dir or storage_paths.get_memory_dir())
    manifest_path = os.path.join(backup_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise FileNotFoundError("Missing manifest.json in backup directory: " + backup_dir)

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    files_manifest = manifest.get("files") or {}
    for rel, meta in files_manifest.items():
        src = os.path.join(backup_dir, rel.replace("/", os.sep))
        if not os.path.isfile(src):
            raise FileNotFoundError("Backup file missing: " + rel)
        actual_hash = _sha256_file(src)
        if actual_hash != meta.get("sha256"):
            raise ValueError(f"Checksum mismatch for {rel}: expected {meta.get('sha256')}, got {actual_hash}")

    restored = 0
    for rel in sorted(files_manifest.keys()):
        src = os.path.join(backup_dir, rel.replace("/", os.sep))
        if rel == "data/users.db":
            dst = os.path.join(data_dir, "users.db")
            # Remove stale WAL/SHM sidecars if restoring onto a closed DB path
            for suffix in ("-wal", "-shm"):
                side = dst + suffix
                if os.path.exists(side):
                    try:
                        os.remove(side)
                    except OSError:
                        pass
            _sqlite_backup(src, dst)
            restored += 1
        elif rel.startswith("data/"):
            sub = rel[len("data/"):]
            dst = os.path.join(data_dir, sub.replace("/", os.sep))
            _copy_file_atomic(src, dst)
            restored += 1
        elif rel.startswith("memory/"):
            sub = rel[len("memory/"):]
            dst = os.path.join(memory_dir, sub.replace("/", os.sep))
            _copy_file_atomic(src, dst)
            restored += 1

    return {"restored": restored, "data_dir": data_dir, "memory_dir": memory_dir}


def main():
    parser = argparse.ArgumentParser(description="夜息持久化数据备份与恢复工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="创建一致性备份")
    p_bak.add_argument("--out", required=True, help="备份输出目录")
    p_bak.add_argument("--data-dir", default=None)
    p_bak.add_argument("--memory-dir", default=None)

    p_res = sub.add_parser("restore", help="从备份目录校验并恢复")
    p_res.add_argument("--from", dest="src", required=True, help="备份目录")
    p_res.add_argument("--data-dir", default=None)
    p_res.add_argument("--memory-dir", default=None)

    args = parser.parse_args()
    if args.cmd == "backup":
        m = run_backup(args.out, data_dir=args.data_dir, memory_dir=args.memory_dir)
        print(f"BACKUP OK: {len(m['files'])} files -> {os.path.abspath(args.out)}")
    elif args.cmd == "restore":
        r = run_restore(args.src, data_dir=args.data_dir, memory_dir=args.memory_dir)
        print(f"RESTORE OK: {r['restored']} files -> data={r['data_dir']} memory={r['memory_dir']}")


if __name__ == "__main__":
    main()
