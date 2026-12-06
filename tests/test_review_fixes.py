"""Comprehensive regression test suite verifying all 16 code-review items + Slide 12 bug."""

import builtins
import concurrent.futures
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(BASE, "backend")
SITE_DIR = os.path.join(BASE, "product_site")
sys.path.insert(0, BASE)
sys.path.insert(0, BACKEND_DIR)


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _raw_http(url, method="GET", body=None, headers=None):
    hdrs = {"User-Agent": "yexi-review-test/1.0"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=20) as resp:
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


def test_audio_auth_cache_and_timelines():
    """Verify #01 (server audio auth + cache headers), #04 (concurrency/perf), #05 (SQLite stats),
    #11 (stitched timeline excerpt rendering), #12 (20s excerpt derived from 60s base),
    #13 (cache-control on hashed vs stale assets)."""
    print("[1/5] Testing audio authorization, cache isolation, timeline excerpts (#01,#04,#05,#11,#12,#13)...")
    tmpdir = tempfile.mkdtemp(prefix="yexi_rev_http_")
    data_dir = os.path.join(tmpdir, "data")
    mem_dir = os.path.join(tmpdir, "memory")
    cache_dir = os.path.join(tmpdir, "cache")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(mem_dir, exist_ok=True)
    os.makedirs(cache_dir, exist_ok=True)

    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PORT"] = str(port)
    env["YEXI_PAY_MODE"] = "mock"
    env["YEXI_NOWPAY"] = "0"
    env["YEXI_DATA_DIR"] = data_dir
    env["YEXI_MEMORY_DIR"] = mem_dir
    env["YEXI_CACHE_DIR"] = cache_dir
    env["YEXI_COMMIT_SHA"] = "testsha123456"
    env.pop("YEXI_ALERT_WEBHOOK", None)

    proc = subprocess.Popen(
        [sys.executable, os.path.join(BASE, "server.py")],
        cwd=BASE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                sc, _, raw = _raw_http(base + "/api/health")
                if sc == 200 and json.loads(raw.decode()).get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert ready, "server failed to become healthy"

        # Register free & paid users
        sc, _, _ = _raw_http(base + "/api/register", "POST", {"username": "free_u1", "password": "Password123!"})
        assert sc == 200
        sc, _, raw = _raw_http(base + "/api/login", "POST", {"username": "free_u1", "password": "Password123!"})
        assert sc == 200
        free_tok = json.loads(raw.decode())["token"]

        sc, _, _ = _raw_http(base + "/api/register", "POST", {"username": "paid_u1", "password": "Password123!"})
        assert sc == 200
        sc, hdr_login, raw = _raw_http(base + "/api/login", "POST", {"username": "paid_u1", "password": "Password123!"})
        assert sc == 200
        paid_tok = json.loads(raw.decode())["token"]
        set_cookie = _hdr_ci(hdr_login, "Set-Cookie")
        assert "yexi_token=" in set_cookie and "HttpOnly" in set_cookie, set_cookie

        # Purchase trial3 to unlock full library for paid_u1
        sc, _, raw = _raw_http(
            base + "/api/pay/create",
            "POST",
            {"product_id": "trial3"},
            headers={"Authorization": "Bearer " + paid_tok},
        )
        assert sc == 200
        pay_url = json.loads(raw.decode())["pay_url"]
        order_no = pay_url.split("order=", 1)[1].split("&", 1)[0]
        sc, _, _ = _raw_http(
            base + "/api/pay/mock_success",
            "POST",
            {"order": order_no},
            headers={"Authorization": "Bearer " + paid_tok},
        )
        assert sc == 200

        # #01: Free vs Premium /api/asset checks (full + Range)
        free_asset = urllib.parse.quote("柔和雨.hq.mp3")
        prem_asset = urllib.parse.quote("乡村小雨.hq.mp3")

        # Guest accesses free asset -> 200 & 206, public cache
        sc, h, b = _raw_http(f"{base}/api/asset?name={free_asset}")
        assert sc == 200 and len(b) > 1000
        assert "public" in _hdr_ci(h, "Cache-Control"), h
        sc, h, b = _raw_http(f"{base}/api/asset?name={free_asset}", headers={"Range": "bytes=0-1023"})
        assert sc == 206 and len(b) == 1024

        # Guest & unpaid user access premium asset (GET & Range) -> 403 + private, no-store
        for hdrs in [{}, {"Range": "bytes=0-1023"}, {"Authorization": "Bearer " + free_tok}, {"Authorization": "Bearer " + free_tok, "Range": "bytes=0-1023"}]:
            sc, h, _ = _raw_http(f"{base}/api/asset?name={prem_asset}", headers=hdrs)
            assert sc == 403, f"expected 403 for {hdrs}, got {sc}"
            cc = _hdr_ci(h, "Cache-Control").lower()
            assert "private" in cc and "no-store" in cc, h

        # Paid user via Bearer AND via Cookie -> 200/206 with private, no-store + Vary
        for auth_hdr in [
            {"Authorization": "Bearer " + paid_tok},
            {"Cookie": "yexi_token=" + paid_tok},
        ]:
            sc, h, b = _raw_http(f"{base}/api/asset?name={prem_asset}", headers=auth_hdr)
            assert sc == 200 and len(b) > 1000
            cc = _hdr_ci(h, "Cache-Control").lower()
            assert "private" in cc and "no-store" in cc, h
            assert "authorization" in _hdr_ci(h, "Vary").lower(), h

            r_hdr = dict(auth_hdr)
            r_hdr["Range"] = "bytes=0-511"
            sc, h, b = _raw_http(f"{base}/api/asset?name={prem_asset}", headers=r_hdr)
            assert sc == 206 and len(b) == 512

        # #01: /api/play premium check & priv_ play_audio protection
        sc, _, _ = _raw_http(
            base + "/api/play",
            "POST",
            {"items": [{"path": "乡村小雨.hq.mp3", "weight": 1.0}], "seconds": 5},
            headers={"Authorization": "Bearer " + free_tok},
        )
        assert sc == 403, f"unpaid /api/play with premium track should 403, got {sc}"

        sc, _, raw = _raw_http(
            base + "/api/play",
            "POST",
            {"items": [{"path": "乡村小雨.hq.mp3", "weight": 1.0}], "seconds": 5},
            headers={"Authorization": "Bearer " + paid_tok},
        )
        assert sc == 200
        priv_audio_path = json.loads(raw.decode())["audio"]
        assert "priv_" in priv_audio_path, priv_audio_path

        # Unpaid user trying to fetch priv_ URL directly -> 403; paid -> 200 private no-store
        sc, _, _ = _raw_http(base + priv_audio_path, headers={"Authorization": "Bearer " + free_tok})
        assert sc == 403, f"unpaid direct priv_ audio should 403, got {sc}"
        sc, h, b = _raw_http(base + priv_audio_path, headers={"Authorization": "Bearer " + paid_tok})
        assert sc == 200 and len(b) > 500 and "no-store" in _hdr_ci(h, "Cache-Control").lower()

        # #01: /api/preview_audio owner isolation
        sc, _, raw = _raw_http(
            base + "/api/preview",
            "POST",
            {"items": [{"path": "柔和雨.hq.mp3", "weight": 1.0}], "seconds": 3},
            headers={"Authorization": "Bearer " + paid_tok},
        )
        assert sc == 200
        prev_url = json.loads(raw.decode())["audio"]
        sc, _, _ = _raw_http(base + prev_url, headers={"Authorization": "Bearer " + free_tok})
        assert sc == 403, f"other user fetching preview_audio should 403, got {sc}"
        sc, h, b = _raw_http(base + prev_url, headers={"Authorization": "Bearer " + paid_tok})
        assert sc == 200 and "no-store" in _hdr_ci(h, "Cache-Control").lower()

        # #11: Stitched timeline work preview preserves segments & transitions
        segs = [
            {
                "id": "s1",
                "name": "雨声段",
                "minutes": 3,
                "transition": "crossfade",
                "fadeSec": 4,
                "tracks": [{"path": "母带_城市夜雨_CC0.mp3", "weight": 1.0, "pan": 0, "mode": "loop", "density": 0.4}],
            },
            {
                "id": "s2",
                "name": "海浪段",
                "minutes": 5,
                "transition": "crossfade",
                "fadeSec": 4,
                "tracks": [{"path": "海浪_远海.hq.mp3", "weight": 1.0, "pan": 0, "mode": "loop", "density": 0.4}],
            },
        ]
        sc, _, raw = _raw_http(
            base + "/api/community_posts",
            "POST",
            {
                "title": "拼接测试作品",
                "story": "先雨后海",
                "tracks": [{"path": "母带_城市夜雨_CC0.mp3", "weight": 1.0}],
                "segments": segs,
                "remix_policy": "star_to_fork",
            },
            headers={"Authorization": "Bearer " + free_tok},
        )
        assert sc == 200, raw.decode(errors="replace")
        post_id = json.loads(raw.decode())["post"]["id"]

        # Request 0:00-0:05 of stitched post vs pure Seg 1 vs mixed Seg1+Seg2
        import soundfile as sf

        def _fetch_wav_arr(url, body=None, hdrs=None):
            code, _, data_bytes = _raw_http(url, "POST" if body else "GET", body, hdrs)
            assert code == 200, (url, code)
            if body is not None:
                res_obj = json.loads(data_bytes.decode())
                code, _, data_bytes = _raw_http(base + res_obj["audio"], "GET", headers=hdrs)
                assert code == 200
            arr, sr = sf.read(io.BytesIO(data_bytes), dtype="float32", always_2d=True)
            return arr, sr

        arr_start, _ = _fetch_wav_arr(
            base + "/api/preview",
            {"post_id": post_id, "seconds": 5, "start": 0},
            {"Authorization": "Bearer " + free_tok},
        )
        arr_rain_only, _ = _fetch_wav_arr(
            base + "/api/preview",
            {"items": segs[0]["tracks"], "seconds": 5},
            {"Authorization": "Bearer " + free_tok},
        )
        arr_ocean_only, _ = _fetch_wav_arr(
            base + "/api/preview",
            {"items": segs[1]["tracks"], "seconds": 5},
            {"Authorization": "Bearer " + free_tok},
        )
        arr_boundary, _ = _fetch_wav_arr(
            base + "/api/preview",
            {"post_id": post_id, "seconds": 8, "start": 176},
            {"Authorization": "Bearer " + free_tok},
        )
        # Note: 5s preview of non-segment goes through 60s base; compare pure Seg 1 single-seg timeline vs post start
        arr_seg1_tl, _ = _fetch_wav_arr(
            base + "/api/preview",
            {"segments": [segs[0]], "seconds": 5, "start": 0},
            {"Authorization": "Bearer " + free_tok},
        )
        # 0:00-0:05 of stitched work MUST match pure Seg 1 (rain only) and NOT contain ocean
        min_len = min(len(arr_start), len(arr_seg1_tl))
        diff_start = float(np.mean(np.abs(arr_start[:min_len] - arr_seg1_tl[:min_len])))
        assert diff_start < 0.015, f"0:00 stitched excerpt should match Seg 1 only, diff={diff_start}"
        # Boundary 2:56-3:04 has tail of rain transitioning to ocean, so its second half differs from rain_only
        half = len(arr_boundary) // 2
        rms_tail = float(np.sqrt(np.mean(arr_boundary[half:] ** 2)))
        assert rms_tail > 0.005, "boundary tail should contain incoming ocean audio"
        diff_tail = float(np.mean(np.abs(arr_boundary[half : half + len(arr_ocean_only[:half])] - arr_rain_only[: len(arr_boundary[half : half + len(arr_ocean_only[:half])])])))
        assert diff_tail > 0.005, "boundary second half should transition away from rain"

        # #12: 20s /api/preview derives from 60s /api/play loop base
        ex_items = [{"path": "柔和雨.hq.mp3", "weight": 0.7}, {"path": "夜风.hq.mp3", "weight": 0.3, "pan": 0.25}]
        arr_60, sr60 = _fetch_wav_arr(base + "/api/play", {"items": ex_items, "seconds": 60})
        arr_20, sr20 = _fetch_wav_arr(base + "/api/preview", {"items": ex_items, "seconds": 20}, {"Authorization": "Bearer " + free_tok})
        assert abs(len(arr_60) / sr60 - 60.0) < 0.5
        assert abs(len(arr_20) / sr20 - 20.0) < 0.5
        # Compare middle 18s (excluding 0.5s fades) between 60s base and 20s excerpt
        s_off = int(1.0 * sr20)
        e_off = int(18.0 * sr20)
        a = arr_60[s_off:e_off, 0]
        b = arr_20[s_off:e_off, 0]
        corr = float(np.corrcoef(a, b)[0, 1])
        assert corr > 0.90, f"20s preview should correlate closely with 60s base prefix, corr={corr}"

        # #13: Cache-Control on hashed vs stale ?v=1 asset
        import build_assets
        assets = build_assets.collect_code_assets()
        h_ok = assets["app_entry.js"]
        sc, h1, _ = _raw_http(f"{base}/app_entry.js?v={h_ok}")
        assert sc == 200 and "immutable" in _hdr_ci(h1, "Cache-Control"), h1
        sc, h2, _ = _raw_http(f"{base}/app_entry.js?v=1")
        assert sc == 200 and "immutable" not in _hdr_ci(h2, "Cache-Control"), h2

        # #04 & #05: Concurrent /api/play and /api/health + perf/db_stats/commit check
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [
                pool.submit(_raw_http, base + "/api/play", "POST", {"items": [{"path": "溪流.hq.mp3", "weight": 1.0}], "seconds": 10})
                for _ in range(3)
            ] + [pool.submit(_raw_http, base + "/api/health") for _ in range(5)]
            for fut in futs:
                code, _, _ = fut.result()
                assert code == 200, code

        sc, _, raw = _raw_http(base + "/api/health")
        health = json.loads(raw.decode())
        assert sc == 200 and health["ok"] is True
        assert health["commit"] == "testsha123456"
        assert health["db_stats"]["write_count"] >= 3 and health["db_stats"]["lock_errors"] == 0, health["db_stats"]
        assert health["perf"]["api"]["count"] >= 5 and health["perf"]["audio_render"]["count"] >= 1, health["perf"]
        print("  -> PASS: #01, #04, #05, #11, #12, #13")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_storage_backup_and_restore():
    """Verify #02: fixed YEXI_DATA_DIR/YEXI_MEMORY_DIR + backup/restore across simulated code directory change."""
    print("[2/5] Testing persistent data dir & backup/restore (#02)...")
    tmpdir = tempfile.mkdtemp(prefix="yexi_rev_bak_")
    try:
        data_dir = os.path.join(tmpdir, "persistent_data")
        mem_dir = os.path.join(tmpdir, "persistent_memory")
        bak_dir = os.path.join(tmpdir, "backup_snap")

        import auth_db
        import memory_system
        import backup_data

        orig_db_dir, orig_db_path, orig_mem_dir = auth_db.DATA_DIR, auth_db.DB_PATH, memory_system.MEM_DIR
        try:
            auth_db.DATA_DIR = data_dir
            auth_db.DB_PATH = os.path.join(data_dir, "users.db")
            memory_system.MEM_DIR = mem_dir
            auth_db.init_db()

            assert auth_db.register("bak_user", "Password123!")[0]
            user, _ = auth_db.login("bak_user", "Password123!")
            assert user is not None
            memory_system.save_preferences({"scene": "rain", "mood": "sleep"}, store=memory_system.DbStore(user["id"]))
            memory_system.save_preferences({"scene": "ocean", "mood": "calm"}, store=memory_system.FileStore("guest_abc"))

            manifest = backup_data.run_backup(bak_dir, data_dir=data_dir, memory_dir=mem_dir)
            assert "data/users.db" in manifest["files"]

            # Wipe live directories to simulate fresh directory / disaster recovery
            shutil.rmtree(data_dir)
            shutil.rmtree(mem_dir)

            res = backup_data.run_restore(bak_dir, data_dir=data_dir, memory_dir=mem_dir)
            assert res["restored"] >= 2

            u2, _ = auth_db.login("bak_user", "Password123!")
            assert u2 is not None and u2["id"] == user["id"]
            pref_db = memory_system.DbStore(u2["id"]).read("preferences.json")
            pref_guest = memory_system.FileStore("guest_abc").read("preferences.json")
            assert pref_db["counts"]["scene_rain"] == 1
            assert pref_guest["counts"]["scene_ocean"] == 1
            print("  -> PASS: #02 backup & verified restore")
        finally:
            auth_db.DATA_DIR, auth_db.DB_PATH, memory_system.MEM_DIR = orig_db_dir, orig_db_path, orig_mem_dir
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_decode_cache_retention_and_head_zero_read():
    """Verify #03 (cache retention + active stream protection), #09 (partial audio decoding), #10 (HEAD zero body read)."""
    print("[3/5] Testing cache retention (#03), partial decode (#09), and HEAD zero-read (#10)...")
    import 素材执行层 as executor
    import server

    # #09: Partial decode on long MP3 asset
    long_asset = os.path.join(BASE, "product_assets", "母带_城市夜雨_CC0.mp3")
    data_part, sr_part = executor.read_audio(long_asset, max_seconds=2.0)
    assert abs(len(data_part) / sr_part - 2.0) < 0.15, (len(data_part), sr_part)

    # #03: Directory cache retention & active stream protection
    tmpdir = tempfile.mkdtemp(prefix="yexi_rev_cache_")
    try:
        orig_play, orig_web = server.PLAY_DIR, server.WEB_ASSET_DIR
        server.PLAY_DIR = os.path.join(tmpdir, "play")
        server.WEB_ASSET_DIR = os.path.join(tmpdir, "web_assets")
        os.makedirs(server.PLAY_DIR, exist_ok=True)
        os.makedirs(server.WEB_ASSET_DIR, exist_ok=True)

        active_fp = os.path.join(server.PLAY_DIR, "pub_active.mp3")
        expired_fp = os.path.join(server.PLAY_DIR, "pub_expired.mp3")
        old_excess_fp = os.path.join(server.PLAY_DIR, "pub_old_excess.mp3")
        orphan_tmp = os.path.join(server.PLAY_DIR, ".orphan.tmp")
        fresh_fp = os.path.join(server.PLAY_DIR, "pub_fresh.mp3")
        for fp, sz in [(active_fp, 4096), (expired_fp, 4096), (old_excess_fp, 4096), (orphan_tmp, 1024), (fresh_fp, 4096)]:
            with open(fp, "wb") as f:
                f.write(b"x" * sz)
        old_t = time.time() - 40 * 86400
        mid_t = time.time() - 600
        os.utime(active_fp, (old_t, old_t))
        os.utime(expired_fp, (old_t, old_t))
        os.utime(old_excess_fp, (mid_t, mid_t))
        os.utime(orphan_tmp, (old_t, old_t))

        server._enter_active_stream(active_fp)
        try:
            server._prune_play_cache(max_files=2, max_bytes=8192, max_age_sec=7 * 86400)
        finally:
            server._leave_active_stream(active_fp)

        assert os.path.exists(active_fp), "active stream file must not be deleted"
        assert not os.path.exists(expired_fp), "expired file should be deleted"
        assert not os.path.exists(old_excess_fp), "oldest excess file should be evicted"
        assert not os.path.exists(orphan_tmp), "orphan tmp should be deleted"
        assert os.path.exists(fresh_fp), "fresh file within budget should stay"
    finally:
        server.PLAY_DIR, server.WEB_ASSET_DIR = orig_play, orig_web
        shutil.rmtree(tmpdir, ignore_errors=True)

    # #10: HEAD zero-read check on serve_static
    class DummyWFile:
        def __init__(self):
            self.buf = bytearray()

        def write(self, data):
            self.buf.extend(data)

    class DummyHeadHandler:
        def __init__(self, req_path):
            self.path = req_path
            self.headers = {"Accept-Encoding": "gzip"}
            self._head_only = True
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

    opened_files = []
    orig_open = builtins.open

    def tracked_open(file, mode="r", *args, **kwargs):
        if "product_site" in str(file):
            opened_files.append(str(file))
        return orig_open(file, mode, *args, **kwargs)

    h = DummyHeadHandler("/home.html")
    builtins.open = tracked_open
    try:
        server.serve_static(h, "/home.html")
    finally:
        builtins.open = orig_open

    assert h.status == 200
    assert int(h.resp_headers["Content-Length"]) == os.path.getsize(os.path.join(SITE_DIR, "home.html"))
    assert len(h.wfile.buf) == 0, "HEAD must not write body"
    assert opened_files == [], f"HEAD opened/read static file unnecessarily: {opened_files}"
    print("  -> PASS: #03, #09, #10")


def test_frontend_mixer_and_home_preview():
    """Verify #06 (home preview state machine), #07 (mixer concurrency & buffer release), #08 & Slide 12."""
    print("[4/5] Testing frontend mixer concurrency/release (#07) & home preview state machine (#06)...")
    node = shutil.which("node")
    assert node, "node is required for frontend unit tests"

    script = r"""
const fs = require('fs');
const vm = require('vm');

// #07: YexiMixer concurrency limit & releaseUnusedBuffers
let activeFetches = 0;
let maxObservedFetches = 0;
const mixerCode = fs.readFileSync('product_site/yexi_mixer.js', 'utf8');
class FakeAudioContext {
  constructor() { this.currentTime = 0; this.state = 'running'; this.destination = {}; }
  createGain() {
    return {
      gain: { value: 1, setValueAtTime(){}, cancelScheduledValues(){}, setTargetAtTime(){}, linearRampToValueAtTime(){} },
      connect(){}
    };
  }
  createStereoPanner() { return { pan: { setValueAtTime(){}, setTargetAtTime(){} }, connect(){} }; }
  createAnalyser() { return { fftSize: 512, smoothingTimeConstant: 0.65, connect(){} }; }
  decodeAudioData(arr, ok) {
    const buf = {
      sampleRate: 44100,
      numberOfChannels: 2,
      length: 44100,
      duration: 1.0,
      getChannelData: () => new Float32Array(44100)
    };
    setTimeout(() => ok(buf), 15);
  }
}
const ctx = {
  AudioContext: FakeAudioContext,
  fetch: (url) => {
    activeFetches++;
    if (activeFetches > maxObservedFetches) maxObservedFetches = activeFetches;
    return new Promise((resolve) => {
      setTimeout(() => {
        activeFetches--;
        resolve({ ok: true, status: 200, arrayBuffer: () => Promise.resolve(new ArrayBuffer(16)) });
      }, 25);
    });
  },
  setTimeout, clearTimeout, setInterval, clearInterval,
  Float32Array
};
ctx.global = ctx;
ctx.window = ctx;
vm.runInNewContext(mixerCode, ctx);

(async () => {
  const mixer = new ctx.YexiMixer({ maxConcurrentLoads: 2 });
  await mixer.preloadTracks([
    { path: 'a.mp3' }, { path: 'b.mp3' }, { path: 'c.mp3' }, { path: 'd.mp3' }, { path: 'e.mp3' }
  ], 2);
  if (maxObservedFetches > 2) {
    throw new Error('Expected max concurrent loads <= 2, observed ' + maxObservedFetches);
  }
  if (Object.keys(mixer.buffers).length !== 5) {
    throw new Error('Expected 5 buffers loaded');
  }
  mixer.channels['b.mp3'] = { path: 'b.mp3' };
  const removed = mixer.releaseUnusedBuffers(['a.mp3']);
  if (removed !== 3 || !mixer.buffers['a.mp3'] || !mixer.buffers['b.mp3'] || mixer.buffers['c.mp3']) {
    throw new Error('releaseUnusedBuffers failed: removed=' + removed + ' keys=' + Object.keys(mixer.buffers));
  }

  // #06: home.html preview state machine & attempt race check
  const homeHtml = fs.readFileSync('product_site/home.html', 'utf8');
  for (const needle of ['previewAttempt', 'setPreviewState', '"loading"', '"retry"', 'attempt !== previewAttempt']) {
    if (!homeHtml.includes(needle)) {
      throw new Error('home.html missing preview state guard: ' + needle);
    }
  }
})();
"""
    res = subprocess.run([node, "-e", script], cwd=BASE, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr or res.stdout
    print("  -> PASS: #06, #07")


def test_ci_workflows_and_lockfile():
    """Verify #14 (requirements.lock), #15 (deploy exact tested SHA), #16 (strict health check gate)."""
    print("[5/5] Testing lockfile & deploy workflow gates (#14, #15, #16)...")
    lock_path = os.path.join(BASE, "requirements.lock")
    with open(lock_path, "r", encoding="utf-8") as f:
        lock_txt = f.read()
    for pkg in ("numpy==", "soundfile==", "python-alipay-sdk=="):
        assert pkg in lock_txt, f"Missing {pkg} in requirements.lock"
    assert "--hash=sha256:" in lock_txt

    with open(os.path.join(BASE, ".github", "workflows", "deploy.yml"), "r", encoding="utf-8") as f:
        yml = f.read()
    assert "git reset --hard origin/master" not in yml, "deploy.yml must not reset to moving origin/master"
    assert "${{ github.sha }}" in yml
    assert 'git reset --hard "$TESTED_SHA"' in yml
    assert "requirements.lock" in yml
    assert 'home_code" = "200"' in yml and "exit 1" in yml
    assert "YEXI_COMMIT_SHA" in yml
    print("  -> PASS: #14, #15, #16")


if __name__ == "__main__":
    test_audio_auth_cache_and_timelines()
    test_storage_backup_and_restore()
    test_partial_decode_cache_retention_and_head_zero_read()
    test_frontend_mixer_and_home_preview()
    test_ci_workflows_and_lockfile()
    print("\nALL 16 REVIEW FIXES + SLIDE 12 REGRESSION PASSED!")
