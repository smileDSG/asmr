"""Pre-finals boundary & regression test suite:
1. /api/asset premium gating (no preview, preview=0, preview=true, preview=2 -> 403 need_pay)
2. /api/asset?preview=1 returns 200, X-Yexi-Preview: 15s, <= 15.6s, audible mid & smooth fade-out tail
3. /api/asset?preview=1&raw=1 ignores raw=1 (cannot bypass 15s truncation)
4. Short 2s clip boundary (mono & stereo) handled cleanly without crash or silence
5. Fail-closed boundary: read_audio exception -> returns None / HTTP 503, never leaks full master
6. Path traversal (400), non-whitelisted (404), hotlink (403)
7. 6-thread concurrent preview stampede -> all 200, byte-identical, no .tmp residue
8. Pricing alignment (pay.PRODUCTS & /api/pay/products local mode)
9. Frontend JS syntax (ES5 parse), race guards, XSS escaping & DOM hooks
"""

import concurrent.futures
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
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


def _raw_http(url, method="GET", headers=None):
    hdrs = {"User-Agent": "yexi-pre-finals-edge-test/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=25) as resp:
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


def _pick_long_premium_filename():
    import sound_catalog
    import soundfile as sf

    for item in sound_catalog.ALL_SOUNDS:
        if item.get("tier") != "free":
            rel = item.get("rel_path") or ""
            full = os.path.join(BASE, rel)
            if os.path.isfile(full):
                try:
                    info = sf.info(full)
                    if info.duration >= 18.0:
                        return os.path.basename(rel), full, float(info.duration)
                except Exception:
                    continue
    raise AssertionError("Could not find a premium audio file >= 18s for preview test")


def _decode_audio_bytes(raw_bytes):
    import soundfile as sf

    data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32", always_2d=True)
    return data, int(sr)


def test_http_preview_and_pricing_edges():
    print("[1/3] Testing HTTP /api/asset preview gating, truncation, fade-out, bypass, security, concurrency & pricing...")
    prem_name, prem_full, prem_dur = _pick_long_premium_filename()
    q_name = urllib.parse.quote(prem_name)
    print(f"      Selected premium sample: {prem_name} ({prem_dur:.1f}s)")

    tmpdir = tempfile.mkdtemp(prefix="yexi_edge_http_")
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
    env["YEXI_COMMIT_SHA"] = "edgetestsha"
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
        # Wait for /api/health
        ready = False
        for _ in range(60):
            try:
                sc, _, _ = _raw_http(base + "/api/health")
                if sc == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.15)
        assert ready, "Test server did not become ready"

        # 1) Premium gate MUST remain closed for all non-"1" preview values
        for suffix in ("", "&preview=0", "&preview=true", "&preview=2"):
            sc, _, body = _raw_http(f"{base}/api/asset?name={q_name}{suffix}")
            assert sc == 403, f"Expected 403 for suffix='{suffix}', got {sc}"
            payload = json.loads(body.decode("utf-8"))
            assert payload.get("need_pay") is True, f"Expected need_pay=True for suffix='{suffix}', got {payload}"
            assert payload.get("product_id") == "trial3", payload

        # 2) preview=1 returns 200 + X-Yexi-Preview: 15s + truncated audio + smooth fade-out tail
        sc, hdrs, raw_prev = _raw_http(f"{base}/api/asset?name={q_name}&preview=1")
        assert sc == 200, f"preview=1 expected 200, got {sc}"
        assert _hdr_ci(hdrs, "X-Yexi-Preview") == "15s", hdrs
        assert len(raw_prev) > 2048, "preview audio unexpectedly tiny"

        arr, sr = _decode_audio_bytes(raw_prev)
        dur = len(arr) / float(sr)
        assert 1.0 < dur <= 15.6, f"preview duration out of bounds: {dur:.2f}s (orig={prem_dur:.1f}s)"
        mid = arr[int(sr * 2.0) : int(sr * min(dur - 2.0, 10.0))]
        tail = arr[max(0, len(arr) - int(sr * 0.4)) :]
        mid_rms = float(np.sqrt(np.mean(mid ** 2)))
        tail_rms = float(np.sqrt(np.mean(tail ** 2)))
        assert mid_rms > 1e-4, f"preview mid section looks silent (rms={mid_rms})"
        assert tail_rms < mid_rms * 0.65, f"expected faded tail < 65% of mid RMS (mid={mid_rms:.5f}, tail={tail_rms:.5f})"
        print(f"      preview=1 OK: dur={dur:.2f}s, mid_rms={mid_rms:.4f}, tail_rms={tail_rms:.4f}")

        # 3) Anti-bypass: preview=1&raw=1 MUST still return truncated 15s preview (not full master)
        sc_raw, hdrs_raw, raw_bypass = _raw_http(f"{base}/api/asset?name={q_name}&preview=1&raw=1")
        assert sc_raw == 200, f"preview=1&raw=1 expected 200, got {sc_raw}"
        assert _hdr_ci(hdrs_raw, "X-Yexi-Preview") == "15s", hdrs_raw
        assert len(raw_bypass) == len(raw_prev), "preview=1&raw=1 should return identical truncated clip"
        assert len(raw_bypass) < os.path.getsize(prem_full), "preview=1&raw=1 leaked full file"

        # 4) Security checks: traversal, non-whitelist, hotlink
        sc_trav, _, _ = _raw_http(f"{base}/api/asset?name=..%2Fserver.py&preview=1")
        assert sc_trav == 400, f"traversal expected 400, got {sc_trav}"
        sc_miss, _, _ = _raw_http(f"{base}/api/asset?name=not_in_catalog_999.mp3&preview=1")
        assert sc_miss == 404, f"unknown asset expected 404, got {sc_miss}"
        sc_hot, _, _ = _raw_http(
            f"{base}/api/asset?name={q_name}&preview=1",
            headers={"Referer": "https://evil.example/steal.html"},
        )
        assert sc_hot == 403, f"hotlink expected 403, got {sc_hot}"

        # 5) Concurrency stampede: 6 parallel requests on cold-ish cache
        def _hit(_idx):
            return _raw_http(f"{base}/api/asset?name={q_name}&preview=1")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(_hit, range(6)))
        for idx, (s_code, s_hdrs, s_body) in enumerate(results):
            assert s_code == 200, f"concurrent #{idx} got {s_code}"
            assert _hdr_ci(s_hdrs, "X-Yexi-Preview") == "15s"
            assert s_body == raw_prev, f"concurrent #{idx} returned divergent bytes"

        web_dir = os.path.join(cache_dir, "web_assets")
        if os.path.isdir(web_dir):
            leftovers = [n for n in os.listdir(web_dir) if n.endswith(".tmp")]
            assert not leftovers, f"leftover .tmp files found: {leftovers}"

        # 6) Pricing alignment via /api/pay/products (local mode exposes only trial3 at 0.99)
        sc_prod, _, prod_raw = _raw_http(base + "/api/pay/products")
        assert sc_prod == 200, sc_prod
        prod_data = json.loads(prod_raw.decode("utf-8"))
        prods = prod_data.get("products") or []
        assert len(prods) == 1 and prods[0]["id"] == "trial3", f"unexpected local products: {prods}"
        assert prods[0]["price"] == "0.99" and prods[0]["price_cents"] == 99, prods[0]
        print("      HTTP preview, anti-bypass, security, concurrency & pricing: PASS")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_unit_short_audio_fail_closed_and_catalog_pricing():
    print("[2/3] Testing short 2s mono/stereo clips, fail-closed error handling, 3d trial3 window & pay.PRODUCTS alignment...")
    from datetime import datetime, timedelta, timezone
    import pay
    import pay_window
    import server
    import soundfile as sf

    # Check aligned catalog pricing (trial3 weakened to 3d full library, day3=7d, month=990, commercial=3990)
    assert pay.PRODUCTS["trial3"]["price_cents"] == 99
    assert pay.PRODUCTS["trial3"]["quota"] == 3
    assert pay.PRODUCTS["trial3"]["days"] == 3
    assert "3 天" in pay.PRODUCTS["trial3"]["short"]
    assert pay_window.DAYS == 3
    assert pay.PRODUCTS["day3"]["price_cents"] == 290 and pay.PRODUCTS["day3"]["days"] == 7
    assert "七日" in pay.PRODUCTS["day3"]["name"] and "7 天" in pay.PRODUCTS["day3"]["short"]
    assert pay.PRODUCTS["month"]["price_cents"] == 990 and pay.PRODUCTS["month"]["days"] == 30
    assert pay.PRODUCTS["commercial"]["price_cents"] == 3990
    assert "溯源" in pay.PRODUCTS["commercial"]["short"]

    # Exact 3-day pay_window boundary test (0d active, 2d active, 3d expired, re-check does not reset)
    orig_pw_dir, orig_pw_store = pay_window.DATA_DIR, pay_window.STORE
    pw_tmp = tempfile.mkdtemp(prefix="yexi_pw3_")
    try:
        pay_window.DATA_DIR = pw_tmp
        pay_window.STORE = os.path.join(pw_tmp, "nowpay_first_paid.json")
        tz_cn = timezone(timedelta(hours=8))
        now_cn = datetime.now(tz_cn)
        d0 = now_cn.strftime("%Y-%m-%d")
        d2 = (now_cn - timedelta(days=2)).strftime("%Y-%m-%d")
        d3 = (now_cn - timedelta(days=3)).strftime("%Y-%m-%d")

        assert pay_window.is_active("u_new") is False
        assert pay_window.mark_and_check("u_d0") is True
        assert pay_window.is_active("u_d0") is True

        with open(pay_window.STORE, "w", encoding="utf-8") as f:
            json.dump({"u_d0": d0, "u_d2": d2, "u_d3": d3}, f)

        assert pay_window.is_active("u_d0") is True
        assert pay_window.is_active("u_d2") is True
        assert pay_window.is_active("u_d3") is False
        # Calling mark_and_check again on expired buyer MUST NOT reset earliest paid date
        assert pay_window.mark_and_check("u_d3") is False
        with open(pay_window.STORE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["u_d3"] == d3, f"expected earliest date {d3} preserved, got {saved}"
    finally:
        pay_window.DATA_DIR, pay_window.STORE = orig_pw_dir, orig_pw_store
        shutil.rmtree(pw_tmp, ignore_errors=True)

    tmpdir = tempfile.mkdtemp(prefix="yexi_edge_unit_")
    orig_web_dir = server.WEB_ASSET_DIR
    orig_read_audio = server.executor.read_audio
    try:
        server.WEB_ASSET_DIR = os.path.join(tmpdir, "web_assets")
        os.makedirs(server.WEB_ASSET_DIR, exist_ok=True)
        sr = 22050
        t = np.linspace(0, 2.0, sr * 2, endpoint=False, dtype="float32")
        mono = (0.3 * np.sin(2 * np.pi * 220.0 * t)).astype("float32")
        stereo = np.stack([mono, mono], axis=1)

        mono_wav = os.path.join(tmpdir, "short_mono.wav")
        stereo_wav = os.path.join(tmpdir, "short_stereo.wav")
        sf.write(mono_wav, mono, sr)
        sf.write(stereo_wav, stereo, sr)

        for label, path in (("mono", mono_wav), ("stereo", stereo_wav)):
            out = server._get_preview_asset_path(f"test/{label}.wav", path, max_seconds=15.0)
            assert out and os.path.isfile(out), f"{label} short clip failed"
            assert os.path.abspath(out) != os.path.abspath(path), "must never return original file"
            data, out_sr = sf.read(out, dtype="float32", always_2d=True)
            dur = len(data) / float(out_sr)
            assert 1.5 <= dur <= 2.2, f"{label} dur unexpected: {dur:.2f}s"
            assert float(np.max(np.abs(data))) > 0.05, f"{label} clip became silent"

        # Fail-closed test: decode throws -> MUST return None (never orig_path) and leave no .tmp
        def _boom(_p, max_seconds=None):
            raise RuntimeError("simulated codec failure")

        server.executor.read_audio = _boom
        bad_wav = os.path.join(tmpdir, "bad_clip.wav")
        sf.write(bad_wav, stereo, sr)
        res = server._get_preview_asset_path("test/bad_clip.wav", bad_wav, max_seconds=15.0)
        assert res is None, f"fail-closed violated: returned {res}"
        leftovers = [n for n in os.listdir(server.WEB_ASSET_DIR) if n.endswith(".tmp")]
        assert not leftovers, f"leftover .tmp files after failure: {leftovers}"
        print("      Unit short mono/stereo, fail-closed & pricing: PASS")
    finally:
        server.executor.read_audio = orig_read_audio
        server.WEB_ASSET_DIR = orig_web_dir
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_frontend_syntax_and_guards():
    print("[3/3] Testing frontend JS syntax, race-safety guards, XSS escaping & ear summary hooks...")
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node binary not found; cannot verify frontend JS syntax")

    script = r"""
const fs = require('fs');
const path = require('path');
const site = process.argv[1];

function extractInlineScripts(html) {
  const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
  const out = [];
  let m;
  while ((m = re.exec(html))) out.push(m[1]);
  return out;
}

// 1. Parse-check JS files & inline scripts (ES5 compatibility / no syntax error)
const payUi = fs.readFileSync(path.join(site, 'pay_ui.js'), 'utf8');
new Function(payUi);
for (const needle of ['yPayEsc(', 'productId = productId || "trial3"', 'products.length === 1', '3 天全库', 'pricing.html']) {
  if (!payUi.includes(needle)) throw new Error('pay_ui.js missing: ' + needle);
}
if (payUi.includes('30 天全库')) throw new Error('pay_ui.js still contains stale 30 天全库 copy');

// Quick runtime check of yPayEsc
const escFn = new Function(payUi.match(/function yPayEsc\([\s\S]*?\n\}/)[0] + '; return yPayEsc;')();
const xss = escFn('<img src=x onerror="alert(1)">\'&');
if (xss.includes('<') || xss.includes('>') || xss.includes('"') || xss.includes("'")) {
  throw new Error('yPayEsc failed to escape: ' + xss);
}

const indexHtml = fs.readFileSync(path.join(site, 'index.html'), 'utf8');
for (const s of extractInlineScripts(indexHtml)) new Function(s);
for (const needle of [
  'id="lockedPreviewBar"',
  'id="lockedPreviewUnlock"',
  'toggleLockedPreview',
  'stopLockedPreview',
  'yLockedPreviewToken',
  'myToken !== yLockedPreviewToken',
  '&preview=1',
  'window.addEventListener("pagehide"',
  '¥0.99 体验全库 48 段 3 天',
]) {
  if (!indexHtml.includes(needle)) throw new Error('index.html missing: ' + needle);
}
if (indexHtml.includes('解锁全库 41 段 30 天')) throw new Error('index.html still contains stale 30 天 copy');

const meHtml = fs.readFileSync(path.join(site, 'me.html'), 'utf8');
for (const s of extractInlineScripts(meHtml)) new Function(s);
for (const needle of [
  'id="earSummaryBox"',
  'id="earSumTitle"',
  'id="earSumDesc"',
  'id="earSumAction"',
  'function renderEarSummary()',
  'renderEarSummary();',
  'openListView("ear")',
]) {
  if (!meHtml.includes(needle)) throw new Error('me.html missing: ' + needle);
}

// Unit-test renderEarSummary with empty, partial, malformed, and full inputs
const sumMatch = meHtml.match(/function renderEarSummary\(\)\s*\{[\s\S]*?\n\}/);
if (!sumMatch) throw new Error('Could not extract renderEarSummary');
function makeMockEnv(hubData, localEp) {
  const els = {
    earSumTitle: { textContent: '' },
    earSumDesc: { textContent: '' },
    earSumAction: { textContent: '', href: '', attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, onclick: null },
  };
  const fn = new Function('document', 'hubData', 'readLocalJson', 'EAR_PROFILE_KEY', 'PREF_LABELS', 'openListView',
    sumMatch[0] + '; renderEarSummary();');
  fn({ getElementById: (id) => els[id] || null }, hubData, () => localEp, 'k', { warmth_warm: '喜欢暖厚包裹' }, () => {});
  return els;
}
const eEmpty = makeMockEnv({}, null);
if (!eEmpty.earSumTitle.textContent.includes('尚未建立')) throw new Error('empty ear summary wrong: ' + eEmpty.earSumTitle.textContent);

const eBad = makeMockEnv({ ear_profile: { archetype_id: 'x', scores: { warmth: 'not-a-num', crisp: 150 } }, memory: { good_count: 'oops' } }, null);
if (!eBad.earSumDesc.textContent.includes('100%') || !eBad.earSumDesc.textContent.includes('50%')) {
  throw new Error('malformed scores should clamp/fallback safely: ' + eBad.earSumDesc.textContent);
}

const eFull = makeMockEnv({
  ear_profile: { archetype_id: 'rain', archetype_name: '雨幕收藏家', scores: { warmth: 88, crisp: 40, space: 72, nature: 65, immersion: 55 } },
  memory: { preferences: { warmth_warm: 3 }, good_count: 4, bad_count: 1 },
}, null);
if (!eFull.earSumTitle.textContent.includes('雨幕收藏家') || !eFull.earSumDesc.textContent.includes('满意 4 次')) {
  throw new Error('full ear summary unexpected: ' + JSON.stringify(eFull));
}
if (eFull.earSumAction.attrs.href !== '#ear') throw new Error('expected #ear link');

console.log('      Frontend syntax, race guards, XSS & ear summary edge cases: PASS');
"""
    res = subprocess.run([node, "-e", script, SITE_DIR], capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"Frontend check failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
    print(res.stdout.rstrip())


def main():
    test_http_preview_and_pricing_edges()
    test_unit_short_audio_fail_closed_and_catalog_pricing()
    test_frontend_syntax_and_guards()
    print("ALL PRE-FINALS BOUNDARY TESTS PASSED.")


if __name__ == "__main__":
    main()
