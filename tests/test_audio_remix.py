"""Integration tests for existing personal & community remixable recipes -> AI remix."""

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(BASE, "backend")
sys.path.insert(0, BASE)
sys.path.insert(0, BACKEND_DIR)

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(url, method="GET", body=None, headers=None):
    hdrs = {"User-Agent": "yexi-remix-test/1.0"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=25) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        e.close()
        return e.code, json.loads(raw.decode("utf-8"))


def _wait_ready(base_url, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            code, obj = _http_json(base_url + "/api/health")
            if code == 200 and obj.get("ok"):
                return
        except (urllib.error.URLError, OSError, http.client.HTTPException, json.JSONDecodeError):
            time.sleep(0.15)
    raise RuntimeError("Isolated test server failed to start in time")


def _poll_task(base_url, task_id, headers=None, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, obj = _http_json(
            f"{base_url}/api/task/status?id={task_id}", headers=headers
        )
        assert code == 200, f"task status unexpected {code}: {obj}"
        if obj.get("state") in ("done", "failed"):
            return obj
        time.sleep(0.1)
    raise RuntimeError(f"Task {task_id} did not finish within {timeout}s")


def _register_and_login(base_url, username, password):
    code, reg = _http_json(
        base_url + "/api/register",
        "POST",
        {"username": username, "password": password},
    )
    assert code == 200 and reg.get("ok"), f"register failed: {code} {reg}"
    code, login = _http_json(
        base_url + "/api/login",
        "POST",
        {"username": username, "password": password},
    )
    assert code == 200 and login.get("ok"), f"login failed: {code} {login}"
    return {"Authorization": "Bearer " + login["token"]}


def run_tests():
    tmpdir = tempfile.mkdtemp(prefix="yexi_remix_test_")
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
    env["YEXI_FREE_IP_LIMIT"] = "50"
    env["DASHSCOPE_API_KEY"] = ""
    env.pop("YEXI_ALERT_WEBHOOK", None)

    # Patch qwen_client.get_key to empty inside child process so test never hits external network;
    # raise test-only rate limit bucket so rapid sequential checks from 127.0.0.1 don't trip 429.
    server_path = os.path.join(BASE, "server.py")
    bootstrap = (
        "import sys, runpy; "
        f"sys.path.insert(0, {BASE!r}); "
        f"sys.path.insert(0, {BACKEND_DIR!r}); "
        "import qwen_client; qwen_client.get_key = lambda: ''; "
        "import rate_limit; rate_limit.RULES['generate'] = (60, 100); rate_limit.RULES['auth'] = (60, 100); "
        f"runpy.run_path({server_path!r}, run_name='__main__')"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", bootstrap],
        cwd=BASE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        try:
            _wait_ready(base)
        except Exception:
            proc.terminate()
            out, _ = proc.communicate(timeout=5)
            raise RuntimeError(f"Server failed to start. Output:\n{out}")

        # Register author (alice) and remixer (bob)
        alice_hdr = _register_and_login(base, "alice_remix", "SafePass123!")
        bob_hdr = _register_and_login(base, "bob_remix", "SafePass456!")
        alice_hdr["X-Yexi-Client"] = "cid_alice_0001"
        bob_hdr["X-Yexi-Client"] = "cid_bob_0002"

        # 1. Alice publishes open post, star_to_fork post, listen_only post, and segmented post
        paid_rel = "ASMR_羽毛轻拂_708086.hq.mp3"
        code, p_open = _http_json(
            base + "/api/community_posts",
            "POST",
            {
                "title": "公开炉火夜雨",
                "story": "暖一点的雨配炉火",
                "group": "雨声",
                "remix_policy": "open",
                "items": [
                    {"path": "母带_城市夜雨_CC0.mp3", "weight": 0.6, "pan": 0.0, "mode": "loop", "density": 0.4},
                    {"path": paid_rel, "weight": 0.4, "pan": 0.2, "mode": "intermittent", "density": 0.35},
                ],
            },
            alice_hdr,
        )
        assert code == 200 and p_open.get("ok"), f"open post failed: {code} {p_open}"
        open_id = p_open["post"]["id"]

        code, p_star = _http_json(
            base + "/api/community_posts",
            "POST",
            {
                "title": "借走解锁远海",
                "story": "远海浪声",
                "group": "自然",
                "remix_policy": "star_to_fork",
                "items": [
                    {"path": "海浪_远海.hq.mp3", "weight": 0.7, "pan": 0.0, "mode": "loop", "density": 0.4},
                    {"path": "夜风.hq.mp3", "weight": 0.3, "pan": -0.2, "mode": "loop", "density": 0.4},
                ],
            },
            alice_hdr,
        )
        assert code == 200 and p_star.get("ok"), f"star post failed: {code} {p_star}"
        star_id = p_star["post"]["id"]

        code, p_lock = _http_json(
            base + "/api/community_posts",
            "POST",
            {
                "title": "私享夜色",
                "story": "仅限聆听",
                "group": "雨声",
                "remix_policy": "listen_only",
                "items": [
                    {"path": "柔和雨.hq.mp3", "weight": 0.8, "pan": 0.0, "mode": "loop", "density": 0.4},
                ],
            },
            alice_hdr,
        )
        assert code == 200 and p_lock.get("ok"), f"lock post failed: {code} {p_lock}"
        lock_id = p_lock["post"]["id"]

        code, p_seg = _http_json(
            base + "/api/community_posts",
            "POST",
            {
                "title": "两段式夜雨",
                "story": "时间线拼接",
                "group": "雨声",
                "remix_policy": "open",
                "segments": [
                    {"minutes": 2, "transition": "crossfade", "tracks": [{"path": "柔和雨.hq.mp3", "weight": 0.7}]},
                    {"minutes": 2, "transition": "crossfade", "tracks": [{"path": "夜风.hq.mp3", "weight": 0.6}]},
                ],
            },
            alice_hdr,
        )
        assert code == 200 and p_seg.get("ok"), f"seg post failed: {code} {p_seg}"
        seg_id = p_seg["post"]["id"]

        # Snapshot Bob's quota before negative tests
        _, q_before = _http_json(base + "/api/quota", headers=bob_hdr)
        free_before = q_before["free_left"]
        assert free_before == 2, f"expected 2 free credits, got {q_before}"

        # 2. Negative: listen_only (non-owner) -> 403 via sync & task/submit, zero quota consumed
        code, deny_lock = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "改得更暖一点",
                "base_recipe": {"source_type": "community_post", "source_id": lock_id},
            },
            bob_hdr,
        )
        assert code == 403 and deny_lock.get("action") == "remix_denied", f"expected 403 listen_only, got {code} {deny_lock}"

        code, sub = _http_json(
            base + "/api/task/submit",
            "POST",
            {
                "say": "改得更暖一点",
                "base_recipe": {"source_type": "community_post", "source_id": lock_id},
            },
            bob_hdr,
        )
        assert code == 200 and sub.get("ok")
        t_res = _poll_task(base, sub["taskId"], bob_hdr)
        assert t_res["state"] == "failed" and t_res.get("result", {}).get("action") == "remix_denied", t_res

        # 3. Negative: unstarred star_to_fork -> 403
        code, deny_star = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "加点雨声",
                "base_recipe": {"source_type": "community_post", "source_id": star_id},
            },
            bob_hdr,
        )
        assert code == 403 and deny_star.get("action") == "remix_denied", f"expected 403 star_to_fork, got {code} {deny_star}"

        # 4. Negative: nonexistent post -> 404
        code, deny_404 = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "加点雨声",
                "base_recipe": {"source_type": "community_post", "source_id": "nonexistent_id_999"},
            },
            bob_hdr,
        )
        assert code == 404 and deny_404.get("action") == "remix_denied", f"expected 404, got {code} {deny_404}"

        # 5. Negative: my_post accessed by non-owner -> 403
        code, deny_owner = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "暖一点",
                "base_recipe": {"source_type": "my_post", "source_id": open_id},
            },
            bob_hdr,
        )
        assert code == 403 and deny_owner.get("action") == "remix_denied", f"expected 403 my_post, got {code} {deny_owner}"

        # 6. Negative: local_* track -> 400
        code, deny_local = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "轻一点",
                "current_tracks": [{"path": "local_secret123", "weight": 0.7}],
                "base_recipe": {
                    "source_type": "custom_recipe",
                    "source_id": "d1",
                    "tracks": [{"path": "local_secret123", "weight": 0.7}],
                },
            },
            bob_hdr,
        )
        assert code == 400 and "私密" in deny_local.get("error", ""), f"expected 400 local, got {code} {deny_local}"

        # 7. Negative: multi-segment post & raw segments -> 400
        code, deny_seg = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "轻一点",
                "base_recipe": {"source_type": "community_post", "source_id": seg_id},
            },
            bob_hdr,
        )
        assert code == 400 and "时间线" in deny_seg.get("error", ""), f"expected 400 seg, got {code} {deny_seg}"

        # Confirm zero quota deducted across all negative tests
        _, q_after_neg = _http_json(base + "/api/quota", headers=bob_hdr)
        assert q_after_neg["free_left"] == free_before, f"quota leaked on negative tests: {q_after_neg}"

        # 8. Positive: open post with paid track + spoofed client tracks -> server overrides with DB authoritative tracks & downgrades for free user
        code, ok_open = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "暖一点",
                "current_tracks": [{"path": "溪流.hq.mp3", "weight": 0.9}],
                "base_recipe": {"source_type": "community_post", "source_id": open_id},
                "seconds": 10,
            },
            bob_hdr,
        )
        assert code == 200 and ok_open.get("ok"), f"open remix failed: {code} {ok_open}"
        assert ok_open.get("remix_of", {}).get("id") == open_id, f"missing remix_of: {ok_open}"
        assert ok_open.get("billing_mode") == "new", ok_open.get("billing_mode")
        assert ok_open.get("free_edits_left") == 3, ok_open.get("free_edits_left")
        assert ok_open.get("catalog_downgraded") is True, f"expected free-tier downgrade: {ok_open}"
        # Verify spoofed stream track was NOT used as the authoritative base
        out_paths = [t["path"] for t in ok_open["tracks"]]
        assert "溪流.hq.mp3" not in out_paths, f"spoofed track leaked in: {out_paths}"
        assert paid_rel not in out_paths, f"paid track leaked to free user: {out_paths}"
        assert ok_open["quota"]["free_left"] == 1, ok_open["quota"]

        # 9. Positive: Bob borrows star_to_fork post -> allowed -> follow-up edit uses free_edit
        code, vote_res = _http_json(
            base + "/api/community_vote",
            "POST",
            {"recipe_id": star_id, "tag": "borrow", "delta": 1},
            bob_hdr,
        )
        assert code == 200 and vote_res.get("ok"), f"borrow failed: {code} {vote_res}"

        code, ok_star = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "加一点夜风",
                "base_recipe": {"source_type": "community_post", "source_id": star_id},
                "seconds": 10,
            },
            bob_hdr,
        )
        assert code == 200 and ok_star.get("ok"), f"star remix failed: {code} {ok_star}"
        assert ok_star.get("remix_of", {}).get("id") == star_id
        lin_id = ok_star["lineage_id"]
        assert ok_star["quota"]["free_left"] == 0

        # Follow-up free edit using lineage_id does not consume quota
        code, ok_edit = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "再轻柔一点",
                "lineage_id": lin_id,
                "current_tracks": ok_star["tracks"],
                "base_recipe": {"source_type": "community_post", "source_id": star_id},
                "seconds": 10,
            },
            bob_hdr,
        )
        assert code == 200 and ok_edit.get("ok"), f"follow-up edit failed: {code} {ok_edit}"
        assert ok_edit.get("billing_mode") == "free_edit", ok_edit
        assert ok_edit.get("free_edits_left") == 2, ok_edit
        assert ok_edit.get("remix_of", {}).get("id") == star_id

        # 10. Positive: Alice owns listen_only post -> can remix her own via my_post + builtin r1
        code, ok_mine = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "加点夜风",
                "base_recipe": {"source_type": "my_post", "source_id": lock_id},
                "seconds": 10,
            },
            alice_hdr,
        )
        assert code == 200 and ok_mine.get("ok"), f"my_post remix failed: {code} {ok_mine}"
        assert ok_mine.get("remix_of") is None

        code, ok_builtin = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "轻一点",
                "base_recipe": {"source_type": "builtin", "source_id": "r1"},
                "seconds": 10,
            },
            alice_hdr,
        )
        assert code == 200 and ok_builtin.get("ok"), f"builtin remix failed: {code} {ok_builtin}"
        assert ok_builtin.get("remix_of", {}).get("id") == "r1"

        # 11. Direct unit check for custom_recipe & ai_recipe + prompt formatting
        import audio_remix
        fmt = audio_remix.format_base_recipe_prompt({
            "source_type": "community_post",
            "title": "窗边夜雨",
            "author": "林间",
            "story": "很暖",
            "is_remix": True,
        })
        assert "窗边夜雨" in fmt and "林间" in fmt and "不要说「我刚才为你配的」" in fmt

        # 12. Positive: Alice custom_recipe works via free_edit or new (using fresh user carol)
        carol_hdr = _register_and_login(base, "carol_remix", "SafePass789!")
        carol_hdr["X-Yexi-Client"] = "cid_carol_0003"
        code, ok_custom = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "轻一点",
                "base_recipe": {
                    "source_type": "custom_recipe",
                    "source_id": "local_draft_1",
                    "title": "我的雨夜草稿",
                    "tracks": [{"path": "柔和雨.hq.mp3", "weight": 0.7}],
                },
                "seconds": 10,
            },
            carol_hdr,
        )
        assert code == 200 and ok_custom.get("ok"), f"custom_recipe failed: {code} {ok_custom}"
        assert ok_custom.get("remix_of") is None
        assert "我的雨夜草稿" in ok_custom.get("reply", "")

        code, ok_ai = _http_json(
            base + "/api/agent_chat",
            "POST",
            {
                "say": "再轻柔一点",
                "base_recipe": {
                    "source_type": "ai_recipe",
                    "source_id": "k1",
                    "title": "旧AI夜雨",
                    "tracks": [{"path": "柔和雨.hq.mp3", "weight": 0.6}],
                },
                "seconds": 10,
            },
            carol_hdr,
        )
        assert code == 200 and ok_ai.get("ok"), f"ai_recipe failed: {code} {ok_ai}"
        assert ok_ai.get("remix_of") is None

        print("ALL AUDIO REMIX TESTS PASSED (12/12 checks)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    run_tests()
