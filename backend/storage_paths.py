"""Centralized persistent storage path resolution for data, guest memory, and audio caches.

Defaults preserve the repository-relative paths (`data/`, `memory/`, `agent_output/`) when
`YEXI_DATA_DIR`, `YEXI_MEMORY_DIR`, and `YEXI_CACHE_DIR` are unset. In production, set
`YEXI_DATA_DIR=/var/lib/yexi` (or similar fixed directory outside the deploy directory)
in `/etc/yexi.env` so code updates/directory swaps never lose user accounts or preferences.
"""

import os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENV_FILE = "/etc/yexi.env"


def _read_env_value(key):
    val = os.environ.get(key, "").strip()
    if val:
        return val
    if os.path.isfile(_ENV_FILE):
        try:
            with open(_ENV_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    if s.startswith(key + "="):
                        return s.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return ""


def get_data_dir():
    raw = _read_env_value("YEXI_DATA_DIR")
    return os.path.abspath(raw) if raw else os.path.join(BASE, "data")


def get_memory_dir():
    raw = _read_env_value("YEXI_MEMORY_DIR")
    if raw:
        return os.path.abspath(raw)
    data_override = _read_env_value("YEXI_DATA_DIR")
    if data_override:
        return os.path.join(os.path.abspath(data_override), "memory")
    return os.path.join(BASE, "memory")


def get_cache_dir():
    raw = _read_env_value("YEXI_CACHE_DIR")
    return os.path.abspath(raw) if raw else os.path.join(BASE, "agent_output")


DATA_DIR = get_data_dir()
DB_PATH = os.path.join(DATA_DIR, "users.db")
MEM_DIR = get_memory_dir()
CACHE_DIR = get_cache_dir()
