"""Security & validation tests for local private audio import:
1. Frontend unit tests (Node VM):
   - Format validation (ext, MIME, magic bytes, dangerous signatures, video containers)
   - Size, duration, count, and total capacity limits
   - Encrypted-at-rest storage (no blob/origName, ciphertext hides magic bytes), both AES-GCM and XOR fallback
   - Owner isolation (cross-account decodeAudioData rejected) & clearAll cryptographic erasure
   - No raw loadArrayBuffer exposed on window.YexiLocalSounds
   - Leak prevention in yEncodeMix, yDecodeMix, exportWav, exportTimelineWav
2. Static UI checks:
   - Unobtrusive collapsed <details class="local-import-collapse"> (no open attr)
   - File input accept excludes video/* and audio/* wildcards
   - postMessage origin checks in index.html, stitch.html, diy.html
3. Live HTTP backend defense-in-depth checks:
   - GET /api/asset?name=local_* -> 403
   - POST /api/recipes, /api/play, /api/preview, /api/community_posts, /api/download, /api/export_commercial with local_* -> 400
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(BASE, "product_site")


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(url, method="GET", body=None, token=None):
    data = None
    headers = {"User-Agent": "yexi-local-sec-test/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        e.close()
        return e.code, raw


def test_frontend_vm():
    print("[1/3] Running Node VM tests for yexi_local_sounds.js, yexi_catalog.js, yexi_mixer.js...")
    node = shutil.which("node")
    assert node, "node is required for frontend security tests"

    js_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const webcrypto = require('crypto').webcrypto;

function makeFakeIndexedDB() {
  const stores = {};
  const db = {
    objectStoreNames: {
      contains: (name) => !!stores[name]
    },
    createObjectStore: (name, opts) => {
      stores[name] = { keyPath: opts.keyPath, data: new Map() };
      return stores[name];
    },
    transaction: (names, mode) => {
      const tx = { oncomplete: null, onerror: null };
      let pending = 0;
      let finished = false;
      function scheduleComplete() {
        if (finished || pending > 0) return;
        finished = true;
        setImmediate(() => { if (tx.oncomplete) tx.oncomplete(); });
      }
      function fireErr(e) {
        if (finished) return;
        finished = true;
        setImmediate(() => { if (tx.onerror) tx.onerror(e); });
      }
      tx.objectStore = (storeName) => {
        const st = stores[storeName];
        return {
          get: (k) => {
            pending++;
            const req = { onsuccess: null, onerror: null, result: undefined };
            setImmediate(() => {
              req.result = st.data.get(k);
              if (req.onsuccess) req.onsuccess({ target: req });
              pending--;
              scheduleComplete();
            });
            return req;
          },
          getAll: () => {
            pending++;
            const req = { onsuccess: null, onerror: null, result: [] };
            setImmediate(() => {
              req.result = Array.from(st.data.values());
              if (req.onsuccess) req.onsuccess({ target: req });
              pending--;
              scheduleComplete();
            });
            return req;
          },
          put: (val) => {
            pending++;
            const req = { onsuccess: null, onerror: null };
            setImmediate(() => {
              try {
                st.data.set(val[st.keyPath], val);
                if (req.onsuccess) req.onsuccess({ target: req });
                pending--;
                scheduleComplete();
              } catch (e) { fireErr(e); }
            });
            return req;
          },
          delete: (k) => {
            pending++;
            const req = { onsuccess: null, onerror: null };
            setImmediate(() => {
              st.data.delete(k);
              if (req.onsuccess) req.onsuccess({ target: req });
              pending--;
              scheduleComplete();
            });
            return req;
          }
        };
      };
      // If transaction has no operations queued immediately, complete next tick
      setImmediate(scheduleComplete);
      return tx;
    }
  };
  return {
    _stores: stores,
    open: () => {
      const req = { onupgradeneeded: null, onsuccess: null, onerror: null };
      setImmediate(() => {
        if (req.onupgradeneeded) req.onupgradeneeded({ target: { result: db } });
        if (req.onsuccess) req.onsuccess({ target: { result: db } });
      });
      return req;
    }
  };
}

function makeBuf(headerBytes, totalLen) {
  const arr = new Uint8Array(Math.max(headerBytes.length, totalLen || 2048));
  for (let i = 0; i < headerBytes.length; i++) arr[i] = headerBytes[i];
  for (let i = headerBytes.length; i < arr.length; i++) arr[i] = (i * 37 + 11) & 0xff;
  return arr.buffer;
}

function asciiBytes(s) {
  const out = [];
  for (let i = 0; i < s.length; i++) out.push(s.charCodeAt(i));
  return out;
}

function makeFile(name, type, buf) {
  return {
    name,
    type,
    size: buf.byteLength,
    arrayBuffer: () => Promise.resolve(buf.slice(0))
  };
}

function loadLocalSounds(cryptoObj) {
  const idb = makeFakeIndexedDB();
  const win = {
    indexedDB: idb,
    crypto: cryptoObj,
    AudioContext: function() {
      this.close = () => Promise.resolve();
      this.decodeAudioData = (ab, ok) => {
        const res = { duration: 12.5, numberOfChannels: 2, sampleRate: 44100 };
        if (ok) ok(res);
        return Promise.resolve(res);
      };
    }
  };
  win.window = win;
  const code = fs.readFileSync('product_site/yexi_local_sounds.js', 'utf8');
  vm.runInNewContext(code, win);
  return { Y: win.YexiLocalSounds, idb, win };
}

(async () => {
  // === Part A: AES-GCM mode ===
  const { Y, idb } = loadLocalSounds(webcrypto);
  assert.strictEqual(typeof Y.loadArrayBuffer, 'undefined', 'loadArrayBuffer must NOT be exposed');
  assert.strictEqual(typeof Y.decodeAudioData, 'function', 'decodeAudioData must be exposed');
  assert.strictEqual(Y.LIMITS.MAX_FILE_BYTES, 20 * 1024 * 1024);
  assert.strictEqual(Y.LIMITS.MAX_COUNT, 10);
  assert.strictEqual(Y.LIMITS.MAX_DURATION_SEC, 900);

  // Format meta checks
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.mp3', type: 'audio/mpeg', size: 4096 }).ok, true);
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.wav', type: 'audio/wav', size: 4096 }).ok, true);
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.m4a', type: 'audio/x-m4a', size: 4096 }).ok, true);
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.ogg', type: 'application/ogg', size: 4096 }).ok, true);
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.aac', type: 'audio/aac', size: 4096 }).ok, true);
  assert.strictEqual(Y.validateFileMeta({ name: 'rain.flac', type: 'audio/flac', size: 4096 }).ok, true);

  for (const bad of [
    { name: 'video.mp4', type: 'video/mp4', size: 4096 },
    { name: 'clip.mov', type: 'video/quicktime', size: 4096 },
    { name: 'movie.mkv', type: 'video/x-matroska', size: 4096 },
    { name: 'payload.exe', type: 'application/octet-stream', size: 4096 },
    { name: 'song.mp3.exe', type: 'audio/mpeg', size: 4096 },
    { name: 'evil.html', type: 'text/html', size: 4096 },
    { name: 'evil.svg', type: 'image/svg+xml', size: 4096 },
    { name: 'fake.mp3', type: 'video/mp4', size: 4096 },
    { name: 'tiny.mp3', type: 'audio/mpeg', size: 100 },
    { name: 'huge.mp3', type: 'audio/mpeg', size: 21 * 1024 * 1024 },
  ]) {
    assert.strictEqual(Y.validateFileMeta(bad).ok, false, 'should reject ' + JSON.stringify(bad));
  }

  // Magic byte checks
  const wavBuf = makeBuf([...asciiBytes('RIFF'), 0x24, 0, 0, 0, ...asciiBytes('WAVE')]);
  const mp3Id3Buf = makeBuf([...asciiBytes('ID3'), 3, 0, 0, 0, 0, 0, 0]);
  const mp3SyncBuf = makeBuf([0xFF, 0xFB, 0x90, 0x00]);
  const oggBuf = makeBuf(asciiBytes('OggS'));
  const flacBuf = makeBuf(asciiBytes('fLaC'));
  const m4aBuf = makeBuf([0, 0, 0, 0x20, ...asciiBytes('ftyp'), ...asciiBytes('M4A ')]);
  const aacBuf = makeBuf([0xFF, 0xF1, 0x50, 0x80]);

  assert.strictEqual(Y.sniffAudioFormat(wavBuf, 'wav').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(mp3Id3Buf, 'mp3').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(mp3SyncBuf, 'mp3').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(oggBuf, 'ogg').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(flacBuf, 'flac').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(m4aBuf, 'm4a').ok, true);
  assert.strictEqual(Y.sniffAudioFormat(aacBuf, 'aac').ok, true);

  // Disguised & dangerous magic bytes
  assert.strictEqual(Y.sniffAudioFormat(makeBuf(asciiBytes('<html><script>')), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf(asciiBytes('  \n<svg onload=1>')), 'wav').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0x4D, 0x5A, 0x90, 0x00]), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0x7F, 0x45, 0x4C, 0x46]), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0x50, 0x4B, 0x03, 0x04]), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0x89, 0x50, 0x4E, 0x47]), 'wav').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0xFF, 0xD8, 0xFF, 0xE0]), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf(asciiBytes('GIF89a')), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf(asciiBytes('%PDF-1.7')), 'mp3').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0x1A, 0x45, 0xDF, 0xA3]), 'm4a').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(makeBuf([0, 0, 0, 0x14, ...asciiBytes('ftypqt  ')]), 'm4a').ok, false);
  assert.strictEqual(Y.sniffAudioFormat(wavBuf, 'mp3').ok, false, 'extension/format mismatch must fail');

  // Duration limits via fake ctx
  Y.setOwner('u:alice');
  const shortCtx = {
    decodeAudioData: (ab, ok) => { ok({ duration: 0.5, numberOfChannels: 2 }); }
  };
  await assert.rejects(() => Y.importFile(makeFile('short.wav', 'audio/wav', wavBuf), shortCtx));
  const bombCtx = {
    decodeAudioData: (ab, ok) => { ok({ duration: 901, numberOfChannels: 2 }); }
  };
  await assert.rejects(() => Y.importFile(makeFile('bomb.wav', 'audio/wav', wavBuf), bombCtx));

  // Valid AES-GCM import & encrypted-at-rest check
  const okCtx = {
    decodeAudioData: (ab, ok) => {
      const res = { duration: 15, numberOfChannels: 2, _len: ab.byteLength };
      if (ok) ok(res);
      return Promise.resolve(res);
    }
  };
  const meta = await Y.importFile(makeFile('night_rain.wav', 'audio/wav', wavBuf), okCtx);
  assert.ok(meta.path.startsWith('local_'));
  const stored = idb._stores.sounds.data.get(meta.path);
  assert.strictEqual(stored.enc, 'aes-gcm-v2');
  assert.strictEqual(stored.blob, undefined, 'must NOT store plaintext blob');
  assert.strictEqual(stored.origName, undefined, 'must NOT store origName');
  const cipherPrefix = String.fromCharCode(...new Uint8Array(stored.cipher, 0, 4));
  assert.notStrictEqual(cipherPrefix, 'RIFF', 'ciphertext must not start with plaintext RIFF');

  // Owner decode succeeds
  const decoded = await Y.decodeAudioData(meta.path, okCtx);
  assert.strictEqual(decoded._len, wavBuf.byteLength);

  // Other owner cannot list or decode
  Y.setOwner('u:bob');
  const bobList = await Y.listAll();
  assert.strictEqual(bobList.length, 0, 'bob must not see alice local sounds');
  await assert.rejects(() => Y.decodeAudioData(meta.path, okCtx), 'bob must not decode alice local sound');

  // Switch back to alice & test count quota (10 items max)
  Y.setOwner('u:alice');
  await Y.listAll();
  for (let i = 1; i < 10; i++) {
    await Y.importFile(makeFile(`s${i}.wav`, 'audio/wav', wavBuf), okCtx);
  }
  assert.strictEqual(Y.getUsage().count, 10);
  await assert.rejects(() => Y.importFile(makeFile('s11.wav', 'audio/wav', wavBuf), okCtx), '11th item must be rejected');

  // ClearAll destroys records and key
  await Y.clearAll();
  assert.strictEqual(Y.getUsage().count, 0);
  assert.strictEqual(idb._stores.keys.data.has('k:u:alice'), false, 'owner key must be deleted');
  assert.strictEqual((await Y.listAll()).length, 0);

  // === Part B: Total capacity limit (60MB) ===
  const { Y: Y2 } = loadLocalSounds(webcrypto);
  Y2.setOwner('u:quota');
  const buf18mb = makeBuf([...asciiBytes('RIFF'), 0x24, 0, 0, 0, ...asciiBytes('WAVE')], 18 * 1024 * 1024);
  for (let i = 0; i < 3; i++) {
    await Y2.importFile(makeFile(`big${i}.wav`, 'audio/wav', buf18mb), okCtx);
  }
  await assert.rejects(() => Y2.importFile(makeFile('big4.wav', 'audio/wav', buf18mb), okCtx), 'exceeding 60MB total must fail');

  // === Part C: XOR fallback mode (no crypto.subtle) ===
  const { Y: Yx, idb: idbx } = loadLocalSounds({ getRandomValues: (a) => webcrypto.getRandomValues(a) });
  Yx.setOwner('g:fallback');
  const xm = await Yx.importFile(makeFile('fb.wav', 'audio/wav', wavBuf), okCtx);
  const xrec = idbx._stores.sounds.data.get(xm.path);
  assert.strictEqual(xrec.enc, 'xor-v2');
  assert.notStrictEqual(String.fromCharCode(...new Uint8Array(xrec.cipher, 0, 4)), 'RIFF');
  const xdec = await Yx.decodeAudioData(xm.path, okCtx);
  assert.strictEqual(xdec._len, wavBuf.byteLength);

  // === Part D: yexi_catalog.js share-link leak prevention ===
  const catCtx = {
    btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
    atob: (s) => Buffer.from(s, 'base64').toString('binary')
  };
  catCtx.window = catCtx;
  vm.runInNewContext(fs.readFileSync('product_site/yexi_catalog.js', 'utf8'), catCtx);
  assert.strictEqual(catCtx.yEncodeMix({ title: 'only local', tracks: [{ path: 'local_abc', weight: 0.7 }] }), '');
  const mixedCode = catCtx.yEncodeMix({
    title: 'mixed',
    tracks: [
      { path: 'local_abc', weight: 0.7, pan: 0, mode: 'loop', density: 0.4 },
      { path: '柔和雨.hq.mp3', weight: 0.6, pan: 0, mode: 'loop', density: 0.4 }
    ]
  });
  const decMixed = catCtx.yDecodeMix(mixedCode);
  assert.strictEqual(decMixed.tracks.length, 1);
  assert.strictEqual(decMixed.tracks[0].path, '柔和雨.hq.mp3');
  const forged = Buffer.from(JSON.stringify({ t: 'evil', k: [['local_secret', 0.8, 0, 'l', 0.4]] })).toString('base64url');
  assert.strictEqual(catCtx.yDecodeMix(forged), null);

  // === Part E: yexi_mixer.js export guards ===
  const mixCtx = { OfflineAudioContext: function() {}, console };
  mixCtx.window = mixCtx;
  vm.runInNewContext(fs.readFileSync('product_site/yexi_mixer.js', 'utf8'), mixCtx);
  const mixer = new mixCtx.YexiMixer({});
  await assert.rejects(() => mixer.exportWav([{ path: 'local_xyz', weight: 0.5 }], 0.8, 10));
  await assert.rejects(() => mixer.exportTimelineWav([{ tracks: [{ path: 'local_xyz', weight: 0.5 }], durationSec: 10 }], 0.8, {}));

  console.log('  -> PASS: all Node VM validation, encryption, isolation & leak tests passed');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run([node, "-e", js_script], cwd=BASE, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"Node VM test failed:\n{res.stdout}\n{res.stderr}")
    print(res.stdout.strip())


def test_static_ui():
    print("[2/3] Checking unobtrusive import UI and postMessage origin checks...")
    with open(os.path.join(SITE_DIR, "index.html"), "r", encoding="utf-8") as f:
        idx = f.read()
    m = re.search(r'<details\b[^>]*class="local-import-collapse"[^>]*>', idx)
    assert m, "index.html must render local import inside <details class=\"local-import-collapse\">"
    assert " open" not in m.group(0).lower(), "local import <details> must be collapsed by default"
    inp_m = re.search(r'<input\b[^>]*id="localFileInput"[^>]*>', idx)
    assert inp_m, "localFileInput missing in index.html"
    assert "video/*" not in inp_m.group(0), "localFileInput must not accept video/*"
    assert "audio/*" not in inp_m.group(0), "localFileInput must not accept audio/* wildcard"

    for fn in ("index.html", "stitch.html", "diy.html"):
        with open(os.path.join(SITE_DIR, fn), "r", encoding="utf-8") as f:
            txt = f.read()
        assert "e.origin !== location.origin" in txt, f"{fn} must verify e.origin on message events"
    print("  -> PASS: unobtrusive UI & origin checks verified")


def test_backend_http():
    print("[3/3] Testing live backend local_* defense-in-depth guards...")
    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    tmpdir = tempfile.TemporaryDirectory(prefix="yexi_locsec_")
    env = os.environ.copy()
    env["PORT"] = str(port)
    env["YEXI_PAY_MODE"] = "mock"
    env["YEXI_DATA_DIR"] = tmpdir.name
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
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise AssertionError(f"server exited early:\n{out[-1000:]}")
            try:
                sc, _ = _http(base + "/api/health")
                if sc == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert ready, "timed out waiting for /api/health"

        # Register + login temporary user for auth-protected routes
        uname = f"locsec_{int(time.time())}"
        sc, raw = _http(base + "/api/register", "POST", {"username": uname, "password": "TestPassword123!"})
        assert sc == 200, f"register failed: {sc} {raw}"
        sc, raw = _http(base + "/api/login", "POST", {"username": uname, "password": "TestPassword123!"})
        assert sc == 200, f"login failed: {sc} {raw}"
        token = json.loads(raw.decode("utf-8"))["token"]

        # GET /api/asset?name=local_* must return 403
        sc, _ = _http(base + "/api/asset?name=local_abc123")
        assert sc == 403, f"/api/asset local_* expected 403, got {sc}"

        mixed_items = [
            {"path": "柔和雨.hq.mp3", "weight": 0.6},
            {"path": "local_abc123", "weight": 0.5},
        ]
        # POST endpoints must reject mixed local_* tracks with 400
        for ep, payload in (
            ("/api/recipes", {"title": "t", "tracks": mixed_items}),
            ("/api/community_posts", {"title": "t", "tracks": mixed_items}),
            ("/api/play", {"items": mixed_items}),
            ("/api/preview", {"items": mixed_items}),
            ("/api/download", {"items": mixed_items}),
            ("/api/export_commercial", {"items": mixed_items, "seconds": 30}),
        ):
            sc, raw = _http(base + ep, "POST", payload, token=token)
            assert sc == 400, f"{ep} with local_* expected 400, got {sc}: {raw.decode('utf-8', 'ignore')}"

        # Also check segments path on /api/recipes
        sc, raw = _http(
            base + "/api/recipes",
            "POST",
            {"title": "seg", "segments": [{"tracks": mixed_items, "durationSec": 60}]},
            token=token,
        )
        assert sc == 400, f"/api/recipes segments with local_* expected 400, got {sc}"

        print("  -> PASS: all backend local_* endpoints reject as expected (403/400)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        tmpdir.cleanup()


if __name__ == "__main__":
    test_frontend_vm()
    test_static_ui()
    test_backend_http()
    print("\nLOCAL SOUNDS SECURITY TESTS PASSED!")
