"""Regression tests for traffic-burst & anti-OOM capacity hardening."""

import builtins
import gzip
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(BASE, "backend")
SITE_DIR = os.path.join(BASE, "product_site")
sys.path.insert(0, BASE)
sys.path.insert(0, BACKEND_DIR)

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(url, method="GET", body=None, headers=None, timeout=15):
    hdrs = {"User-Agent": "yexi-capacity-test/1.0"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        hdr = dict(e.headers)
        e.close()
        return e.code, hdr, raw


def _hdr_ci(hdrs, key):
    kl = key.lower()
    for k, v in hdrs.items():
        if k.lower() == kl:
            return v
    return ""


def test_stream_rate_limit_enforced():
    """1. Verify STREAM_PATHS rate limiting is actually enforced on /api/asset."""
    print("[1/5] Testing /api/asset stream rate limiting...")
    tmpdir = tempfile.mkdtemp(prefix="yexi_cap_rl_")
    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    launcher = os.path.join(tmpdir, "run_rl.py")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(
            f"""
import os, sys, runpy
sys.path.insert(0, {repr(BASE)})
sys.path.insert(0, {repr(BACKEND_DIR)})
os.environ["PORT"] = {repr(str(port))}
os.environ["YEXI_PAY_MODE"] = "mock"
os.environ["YEXI_NOWPAY"] = "0"
os.environ["YEXI_DATA_DIR"] = {repr(os.path.join(tmpdir, "data"))}
os.environ["YEXI_MEMORY_DIR"] = {repr(os.path.join(tmpdir, "memory"))}
os.environ["YEXI_CACHE_DIR"] = {repr(os.path.join(tmpdir, "cache"))}
import rate_limit
rate_limit.RULES["stream"] = (60, 5)
runpy.run_path(os.path.join({repr(BASE)}, "server.py"), run_name="__main__")
"""
        )

    proc = subprocess.Popen(
        [sys.executable, launcher],
        cwd=BASE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                sc, _, raw = _http(base + "/api/health", timeout=3)
                if sc == 200 and json.loads(raw.decode()).get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert ready, "rate-limit test server failed to start"

        asset = urllib.parse.quote("柔和雨.hq.mp3")
        for i in range(5):
            sc, _, b = _http(f"{base}/api/asset?name={asset}", headers={"Range": "bytes=0-1023"})
            assert sc == 206 and len(b) == 1024, f"req #{i+1} expected 206, got {sc}"

        sc, _, raw = _http(f"{base}/api/asset?name={asset}", headers={"Range": "bytes=0-1023"})
        assert sc == 429, f"6th stream request expected 429, got {sc}: {raw[:200]}"
        # Health check must remain exempt
        sc_h, _, _ = _http(base + "/api/health")
        assert sc_h == 200
        print("  -> PASS: stream limit enforced (5x 206, 6th 429, health exempt)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_audio_work_slot_reentrant_and_bounded():
    """2. Verify _audio_work_slot() is reentrant (no deadlock) and bounded across threads."""
    print("[2/5] Testing reentrant & bounded _audio_work_slot()...")
    import server

    # Same-thread nested acquisition must not deadlock
    with server._audio_work_slot():
        with server._audio_work_slot():
            with server._audio_work_slot():
                pass

    # play_excerpt_file nests _audio_work_slot -> extract_excerpt_from_base -> play_file -> render
    tmpdir = tempfile.mkdtemp(prefix="yexi_cap_slot_")
    orig_play = server.PLAY_DIR
    server.PLAY_DIR = os.path.join(tmpdir, "play")
    try:
        items = [{"rel": "scene_assets/柔和雨.hq.mp3", "weight": 1.0, "pan": 0.0, "mode": "loop", "density": 0.4}]
        name, path = server.play_excerpt_file(items, seconds=2, start_sec=0.0, prefix="pub_")
        assert name and os.path.isfile(path) and os.path.getsize(path) > 0
    finally:
        server.PLAY_DIR = orig_play
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Multi-thread bound check
    orig_sem = server.AUDIO_WORK_SEMAPHORE
    cap = 2
    server.AUDIO_WORK_SEMAPHORE = threading.BoundedSemaphore(cap)
    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker():
        nonlocal active, max_active
        with server._audio_work_slot():
            with server._audio_work_slot():
                with guard:
                    active += 1
                    if active > max_active:
                        max_active = active
                time.sleep(0.08)
                with guard:
                    active -= 1

    try:
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
            assert not t.is_alive(), "worker thread deadlocked"
        assert max_active <= cap, f"expected max_active <= {cap}, got {max_active}"
        print(f"  -> PASS: reentrant OK, play_excerpt_file OK, max_active={max_active}/{cap}")
    finally:
        server.AUDIO_WORK_SEMAPHORE = orig_sem


def test_task_submit_queue_limit():
    """3. Verify /api/task/submit enforces TASK_MAX_PENDING and returns 503 with busy=True."""
    print("[3/5] Testing /api/task/submit queue limit...")
    tmpdir = tempfile.mkdtemp(prefix="yexi_cap_task_")
    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    launcher = os.path.join(tmpdir, "run_task.py")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(
            f"""
import os, sys, time, runpy
sys.path.insert(0, {repr(BASE)})
sys.path.insert(0, {repr(BACKEND_DIR)})
os.environ["PORT"] = {repr(str(port))}
os.environ["YEXI_PAY_MODE"] = "mock"
os.environ["YEXI_NOWPAY"] = "0"
os.environ["YEXI_DATA_DIR"] = {repr(os.path.join(tmpdir, "data"))}
os.environ["YEXI_MEMORY_DIR"] = {repr(os.path.join(tmpdir, "memory"))}
os.environ["YEXI_CACHE_DIR"] = {repr(os.path.join(tmpdir, "cache"))}
import importlib, rate_limit
rate_limit.RULES["generate"] = (60, 100)
ns = runpy.run_path(os.path.join({repr(BASE)}, "server.py"), run_name="__not_main__")
ns["TASK_MAX_PENDING"] = 10
with ns["_task_lock"]:
    now = time.time()
    for i in range(10):
        ns["_tasks"][f"busy_{{i}}"] = {{
            "state": "running" if i < 2 else "queued",
            "result": None,
            "error": "",
            "ts": now,
            "owner": "c:seed",
        }}
os.makedirs(ns["OUT_DIR"], exist_ok=True)
srv = ns["YexiHTTPServer"](("127.0.0.1", {port}), ns["Handler"])
srv.serve_forever()
"""
        )

    proc = subprocess.Popen(
        [sys.executable, launcher],
        cwd=BASE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                sc, _, raw = _http(base + "/api/health", timeout=3)
                if sc == 200 and json.loads(raw.decode()).get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert ready, "task-limit test server failed to start"

        sc, hdrs, raw = _http(base + "/api/task/submit", method="POST", body={"say": "窗外夜雨"})
        data = json.loads(raw.decode("utf-8"))
        assert sc == 503, f"expected 503 when queue full, got {sc}: {data}"
        assert data.get("busy") is True and data.get("ok") is False, data
        assert _hdr_ci(hdrs, "Retry-After") == "5", hdrs
        print("  -> PASS: queue full returns 503 busy=True Retry-After=5")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_export_serialization_and_temp_cleanup():
    """4. Verify export semaphore returns None/503 when busy and leaves no .export_*.wav behind."""
    print("[4/5] Testing export serialization & temp file cleanup...")
    import server

    tmpdir = tempfile.mkdtemp(prefix="yexi_cap_exp_")
    orig_out = server.OUT_DIR
    orig_timeout = server.EXPORT_ACQUIRE_TIMEOUT
    server.OUT_DIR = tmpdir
    server.EXPORT_ACQUIRE_TIMEOUT = 0.2
    items = [{"rel": "scene_assets/柔和雨.hq.mp3", "weight": 1.0, "pan": 0.0, "mode": "loop", "density": 0.4}]

    try:
        # Holding the export semaphore must cause _render_wav_to_tempfile to return None
        assert server._EXPORT_RENDER_SEMAPHORE.acquire(blocking=False)
        try:
            res = server._render_wav_to_tempfile(items, 2)
            assert res is None, f"expected None when export semaphore held, got {res}"
        finally:
            server._EXPORT_RENDER_SEMAPHORE.release()

        # Normal render -> stream -> cleanup must leave no .export_*.wav files
        tmp_wav = server._render_wav_to_tempfile(items, 2)
        assert tmp_wav and os.path.isfile(tmp_wav) and os.path.getsize(tmp_wav) > 44

        class DummyWFile:
            def __init__(self):
                self.buf = bytearray()

            def write(self, data):
                self.buf.extend(data)

        class DummyHandler:
            def __init__(self):
                self.wfile = DummyWFile()
                self.status = None
                self.headers_sent = {}

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                self.headers_sent[k] = v

            def send_cors_headers(self):
                pass

            def end_headers(self):
                pass

        dh = DummyHandler()
        server._stream_temp_wav_and_delete(dh, tmp_wav, "test.wav", "YX-TEST-1")
        assert dh.status == 200
        assert len(dh.wfile.buf) == int(dh.headers_sent["Content-Length"])
        assert not os.path.exists(tmp_wav), "temp wav was not deleted after streaming"
        leftovers = [f for f in os.listdir(tmpdir) if f.startswith(".export_")]
        assert not leftovers, f"leftover export temp files: {leftovers}"
    finally:
        server.OUT_DIR = orig_out
        server.EXPORT_ACQUIRE_TIMEOUT = orig_timeout
        shutil.rmtree(tmpdir, ignore_errors=True)

    # End-to-end /api/download busy -> 503 check on isolated server with held semaphore
    tmpdir2 = tempfile.mkdtemp(prefix="yexi_cap_dl_")
    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    launcher = os.path.join(tmpdir2, "run_dl.py")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(
            f"""
import os, sys, runpy
sys.path.insert(0, {repr(BASE)})
sys.path.insert(0, {repr(BACKEND_DIR)})
os.environ["PORT"] = {repr(str(port))}
os.environ["YEXI_PAY_MODE"] = "mock"
os.environ["YEXI_NOWPAY"] = "0"
os.environ["YEXI_DATA_DIR"] = {repr(os.path.join(tmpdir2, "data"))}
os.environ["YEXI_MEMORY_DIR"] = {repr(os.path.join(tmpdir2, "memory"))}
os.environ["YEXI_CACHE_DIR"] = {repr(os.path.join(tmpdir2, "cache"))}
ns = runpy.run_path(os.path.join({repr(BASE)}, "server.py"), run_name="__not_main__")
ns["EXPORT_ACQUIRE_TIMEOUT"] = 0.2
assert ns["_EXPORT_RENDER_SEMAPHORE"].acquire(blocking=False)
os.makedirs(ns["OUT_DIR"], exist_ok=True)
srv = ns["YexiHTTPServer"](("127.0.0.1", {port}), ns["Handler"])
srv.serve_forever()
"""
        )

    proc = subprocess.Popen(
        [sys.executable, launcher],
        cwd=BASE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                sc, _, raw = _http(base + "/api/health", timeout=3)
                if sc == 200 and json.loads(raw.decode()).get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert ready, "download-busy test server failed to start"

        sc, _, _ = _http(base + "/api/register", "POST", {"username": "dl_u1", "password": "Password123!"})
        assert sc == 200
        sc, _, raw = _http(base + "/api/login", "POST", {"username": "dl_u1", "password": "Password123!"})
        assert sc == 200
        tok = json.loads(raw.decode())["token"]
        sc, _, raw = _http(
            base + "/api/pay/create",
            "POST",
            {"product_id": "trial3"},
            headers={"Authorization": "Bearer " + tok},
        )
        assert sc == 200
        order_no = json.loads(raw.decode())["pay_url"].split("order=", 1)[1].split("&", 1)[0]
        sc, _, _ = _http(
            base + "/api/pay/mock_success",
            "POST",
            {"order": order_no},
            headers={"Authorization": "Bearer " + tok},
        )
        assert sc == 200

        sc, hdrs, raw = _http(
            base + "/api/download",
            "POST",
            {"items": [{"path": "柔和雨.hq.mp3", "weight": 1.0}]},
            headers={"Authorization": "Bearer " + tok},
        )
        data = json.loads(raw.decode("utf-8"))
        assert sc == 503 and data.get("busy") is True, (sc, data)
        assert _hdr_ci(hdrs, "Retry-After") == "5", hdrs
        print("  -> PASS: export busy returns None / 503, streaming cleans up temp wav")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        shutil.rmtree(tmpdir2, ignore_errors=True)


def test_server_timeout_concurrency_and_gzip_cache():
    """5. Verify Handler.timeout, YexiHTTPServer max_concurrent_requests=2 fast 503, and gzip cache."""
    print("[5/5] Testing Handler.timeout, YexiHTTPServer conn cap, and static gzip cache...")
    import server

    assert server.Handler.timeout == 30, f"expected Handler.timeout == 30, got {server.Handler.timeout}"

    # Concurrency cap test with tiny handler that holds 2 slots briefly
    entered = threading.Event()
    release_all = threading.Event()
    lock = threading.Lock()
    in_flight = 0

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal in_flight
            with lock:
                in_flight += 1
                if in_flight >= 2:
                    entered.set()
            release_all.wait(timeout=3.0)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass
            with lock:
                in_flight -= 1

        def log_message(self, fmt, *args):
            pass

    srv = server.YexiHTTPServer(("127.0.0.1", 0), SlowHandler, max_concurrent_requests=2)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    results = []

    def _fetch():
        return _http(f"http://127.0.0.1:{port}/", timeout=5)

    try:
        t1 = threading.Thread(target=lambda: results.append(("t1", _fetch())))
        t2 = threading.Thread(target=lambda: results.append(("t2", _fetch())))
        t1.start()
        t2.start()
        assert entered.wait(timeout=3.0), "first two requests did not enter handler"
        sc3, hdr3, raw3 = _fetch()
        assert sc3 == 503, f"3rd concurrent connection expected 503, got {sc3}: {raw3[:200]}"
        assert _hdr_ci(hdr3, "Retry-After") == "3", hdr3
        release_all.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert len(results) == 2 and all(r[1][0] == 200 for r in results), results
    finally:
        release_all.set()
        srv.shutdown()
        srv.server_close()

    # Static text gzip cache test: second request must NOT re-open/read the file
    with server._STATIC_GZIP_LOCK:
        server._STATIC_GZIP_CACHE.clear()
        server._STATIC_GZIP_TOTAL_BYTES = 0

    class DummyWFile:
        def __init__(self):
            self.buf = bytearray()

        def write(self, data):
            self.buf.extend(data)

    class DummyStaticHandler:
        def __init__(self, req_path):
            self.path = req_path
            self.headers = {"Accept-Encoding": "gzip"}
            self._head_only = False
            self.wfile = DummyWFile()
            self.status = None
            self.resp_headers = {}

        def send_response(self, code):
            self.status = code

        def send_header(self, k, v):
            self.resp_headers[k] = v

        def end_headers(self):
            pass

        def send_json(self, obj, code=200):
            self.status = code

    opened = []
    orig_open = builtins.open

    def tracked_open(file, mode="r", *args, **kwargs):
        if "home.html" in str(file):
            opened.append(str(file))
        return orig_open(file, mode, *args, **kwargs)

    builtins.open = tracked_open
    try:
        h1 = DummyStaticHandler("/home.html")
        server.serve_static(h1, "/home.html")
        h2 = DummyStaticHandler("/home.html")
        server.serve_static(h2, "/home.html")
    finally:
        builtins.open = orig_open

    assert h1.status == 200 and h2.status == 200
    assert h1.resp_headers.get("Content-Encoding") == "gzip"
    assert h2.resp_headers.get("Content-Encoding") == "gzip"
    assert len(opened) == 1, f"expected gzip cache hit (1 disk read), got {len(opened)} reads"
    raw_expected = orig_open(os.path.join(SITE_DIR, "home.html"), "rb").read()
    assert gzip.decompress(bytes(h1.wfile.buf)) == raw_expected
    assert gzip.decompress(bytes(h2.wfile.buf)) == raw_expected
    print("  -> PASS: timeout=30, conn cap 503 OK, gzip cache hit (1 read / 2 reqs)")


if __name__ == "__main__":
    test_stream_rate_limit_enforced()
    test_audio_work_slot_reentrant_and_bounded()
    test_task_submit_queue_limit()
    test_export_serialization_and_temp_cleanup()
    test_server_timeout_concurrency_and_gzip_cache()
    print("\nALL CAPACITY HARDENING TESTS PASSED!")
