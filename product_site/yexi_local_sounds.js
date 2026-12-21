// 夜息 · 纯本机私密音频导入与加密存储（纯 ES5）
// 隐私与防窃取：严格校验扩展名/MIME/文件头/时长/大小与配额；仅存加密密文于本机 IndexedDB（按账号隔离），绝不上传服务器，禁止导出与分享

(function(global) {
  var DB_NAME = "yexi_local_sounds_v1";
  var STORE_NAME = "sounds";
  var KEY_STORE = "keys";
  var DB_VER = 2;

  var LIMITS = {
    MAX_FILE_BYTES: 20 * 1024 * 1024,   // 单条上限 20MB
    MIN_FILE_BYTES: 1024,               // 最小 1KB
    MAX_TOTAL_BYTES: 60 * 1024 * 1024,  // 单账号总上限 60MB
    MAX_COUNT: 10,                      // 单账号最多 10 条
    MIN_DURATION_SEC: 1,                // 最短 1 秒
    MAX_DURATION_SEC: 15 * 60,          // 最长 15 分钟（防压缩静音炸弹）
    ALLOWED_EXTS: ["mp3", "wav", "m4a", "ogg", "aac", "flac"],
    ALLOWED_MIMES: [
      "audio/mpeg", "audio/mp3",
      "audio/wav", "audio/x-wav", "audio/wave",
      "audio/mp4", "audio/x-m4a", "audio/m4a",
      "audio/ogg", "application/ogg",
      "audio/aac", "audio/x-aac",
      "audio/flac", "audio/x-flac"
    ]
  };

  var M4A_BRANDS = {
    "M4A ": true, "M4B ": true, "isom": true, "iso2": true,
    "mp42": true, "mp41": true, "dash": true, "3gp4": true,
    "3gp5": true, "F4A ": true
  };

  var FMT_LABELS = {
    mp3: "MP3",
    wav: "WAV",
    m4a: "M4A",
    ogg: "OGG",
    aac: "AAC",
    flac: "FLAC"
  };

  var dbPromise = null;
  var currentOwnerKey = "g:default";
  var keyCache = {};   // { ownerKey: { mode: "aes-gcm-v2"|"xor-v2", key: CryptoKey|Uint8Array } }
  var metaCache = {};  // { "local_xxx": meta }
  var orderedList = [];
  var FREE_LIMIT = 1;

  function isLocalPath(path) {
    return String(path || "").indexOf("local_") === 0;
  }

  function _pinKey() {
    return "yexi_local_free_pin_v1:" + currentOwnerKey;
  }

  function _pinLockedKey() {
    return "yexi_local_free_pin_locked_v1:" + currentOwnerKey;
  }

  function getPinnedPath() {
    try {
      return global.localStorage ? (global.localStorage.getItem(_pinKey()) || "") : "";
    } catch (e) {
      return "";
    }
  }

  function isPinLocked() {
    try {
      return !!(global.localStorage && global.localStorage.getItem(_pinLockedKey()) === "1");
    } catch (e) {
      return false;
    }
  }

  function clearFreePin() {
    try {
      if (global.localStorage) {
        global.localStorage.removeItem(_pinKey());
        global.localStorage.removeItem(_pinLockedKey());
      }
    } catch (e) {}
  }

  // 到期后仅允许一开始选 1 次保留轨道，选定即锁死防反复切换；按账号隔离
  function confirmFreeChoice(path) {
    if (!path || !isLocalPath(path)) return false;
    if (isPinLocked()) return false;
    try {
      if (global.localStorage) {
        global.localStorage.setItem(_pinKey(), String(path));
        global.localStorage.setItem(_pinLockedKey(), "1");
      }
    } catch (e) {}
    return true;
  }

  function _checkFutureTs(val) {
    if (!val) return false;
    var n = Number(val);
    if (!isFinite(n) || n <= 0) return false;
    var ms = n < 1e12 ? n * 1000 : n;
    return ms > Date.now();
  }

  function _checkObjMember(obj) {
    if (!obj || typeof obj !== "object") return false;
    if (
      obj.unlocked === true ||
      obj.is_member === true ||
      obj.is_vip === true ||
      obj.is_pro === true ||
      obj.entitled === true ||
      obj.paid === true ||
      obj.membership_active === true ||
      obj.has_active_plan === true
    ) {
      return true;
    }
    var plan = String(obj.plan || obj.tier || obj.member_tier || "").toLowerCase().trim();
    if (plan && plan !== "free" && plan !== "none" && plan !== "guest" && plan !== "expired") {
      return true;
    }
    if (
      _checkFutureTs(obj.catalog_expire_at) ||
      _checkFutureTs(obj.membership_expires_at) ||
      _checkFutureTs(obj.expires_at) ||
      _checkFutureTs(obj.vip_until) ||
      _checkFutureTs(obj.entitled_until)
    ) {
      return true;
    }
    return false;
  }

  // 兼容 /api/quota、/api/entitlement、/api/me 三种真实后端结构
  function isMemberPayload(data) {
    if (data === true) return true;
    if (!data || typeof data !== "object") return false;
    if (_checkObjMember(data) || _checkObjMember(data.user) || _checkObjMember(data.quota)) {
      return true;
    }
    var ents = data.entitlements;
    if (ents && typeof ents === "object") {
      if (
        (ents.full && ents.full.active) ||
        (ents.full_library && ents.full_library.active) ||
        (ents.commercial && ents.commercial.active)
      ) {
        return true;
      }
    }
    return false;
  }

  // 纯只读计算访问状态：绝不修改、绝不删除 IndexedDB 中任何加密音频数据
  function getAccessSnapshot(isMember) {
    var member = !!isMember;
    var total = orderedList.length;
    if (member) {
      clearFreePin();
      return {
        isMember: true,
        freeLimit: FREE_LIMIT,
        totalCount: total,
        lockedCount: 0,
        activeFreePath: null,
        needsChoice: false,
        choiceLocked: false,
        canImportMore: total < LIMITS.MAX_COUNT,
        isLocked: function() { return false; }
      };
    }
    if (total <= FREE_LIMIT) {
      clearFreePin();
      return {
        isMember: false,
        freeLimit: FREE_LIMIT,
        totalCount: total,
        lockedCount: 0,
        activeFreePath: total === 1 ? orderedList[0].path : null,
        needsChoice: false,
        choiceLocked: false,
        canImportMore: total < FREE_LIMIT,
        isLocked: function() { return false; }
      };
    }
    var lockedChoice = isPinLocked();
    var pinned = getPinnedPath();
    var pinnedExists = false;
    for (var i = 0; i < total; i++) {
      if (orderedList[i].path === pinned) {
        pinnedExists = true;
        break;
      }
    }
    if (!lockedChoice) {
      return {
        isMember: false,
        freeLimit: FREE_LIMIT,
        totalCount: total,
        lockedCount: total,
        activeFreePath: null,
        needsChoice: true,
        choiceLocked: false,
        canImportMore: false,
        isLocked: function(path) { return isLocalPath(path); }
      };
    }
    var activePath = pinnedExists ? pinned : "";
    return {
      isMember: false,
      freeLimit: FREE_LIMIT,
      totalCount: total,
      lockedCount: Math.max(0, total - (activePath ? 1 : 0)),
      activeFreePath: activePath || null,
      needsChoice: false,
      choiceLocked: true,
      canImportMore: false,
      isLocked: function(path) {
        return isLocalPath(path) && (!activePath || String(path) !== activePath);
      }
    };
  }

  function hasWebCryptoAes() {
    return !!(global.crypto && global.crypto.subtle &&
      typeof global.crypto.subtle.generateKey === "function" &&
      typeof global.crypto.subtle.encrypt === "function" &&
      typeof global.crypto.subtle.decrypt === "function" &&
      typeof global.crypto.getRandomValues === "function");
  }

  function getRandomBytes(len) {
    var arr = new Uint8Array(len);
    if (global.crypto && typeof global.crypto.getRandomValues === "function") {
      global.crypto.getRandomValues(arr);
      return arr;
    }
    for (var i = 0; i < len; i++) {
      arr[i] = Math.floor(Math.random() * 256);
    }
    return arr;
  }

  function setOwner(ownerKey) {
    var next = String(ownerKey || "").trim();
    if (!next) next = "g:default";
    if (next.length > 80) next = next.slice(0, 80);
    if (next !== currentOwnerKey) {
      currentOwnerKey = next;
      metaCache = {};
      orderedList = [];
    }
    return currentOwnerKey;
  }

  function getOwner() {
    return currentOwnerKey;
  }

  function openDb() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise(function(resolve, reject) {
      if (!global.indexedDB) {
        reject(new Error("当前浏览器不支持本机离线存储 (IndexedDB)"));
        return;
      }
      var req = global.indexedDB.open(DB_NAME, DB_VER);
      req.onupgradeneeded = function(e) {
        var db = e.target.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: "path" });
        }
        if (!db.objectStoreNames.contains(KEY_STORE)) {
          db.createObjectStore(KEY_STORE, { keyPath: "id" });
        }
      };
      req.onsuccess = function(e) { resolve(e.target.result); };
      req.onerror = function() {
        dbPromise = null;
        reject(new Error("打开本机音频库失败"));
      };
    });
    return dbPromise;
  }

  function inArray(arr, val) {
    for (var i = 0; i < arr.length; i++) {
      if (arr[i] === val) return true;
    }
    return false;
  }

  function extractExt(filename) {
    var s = String(filename || "").trim();
    var dot = s.lastIndexOf(".");
    if (dot <= 0 || dot === s.length - 1) return "";
    return s.slice(dot + 1).toLowerCase();
  }

  function cleanDisplayName(filename) {
    var base = String(filename || "我的声音").replace(/\.[^.]+$/, "").trim();
    if (base.length > 22) base = base.slice(0, 22) + "…";
    return base || "本机声音";
  }

  function formatDur(sec) {
    var s = Math.max(0, Math.round(sec || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m > 0 ? (m + "分" + (r < 10 ? "0" : "") + r + "秒") : (r + "秒");
  }

  function formatSize(bytes) {
    var b = Math.max(0, Number(bytes) || 0);
    if (b >= 1024 * 1024) {
      return (Math.round((b / (1024 * 1024)) * 10) / 10) + "MB";
    }
    return Math.max(1, Math.round(b / 1024)) + "KB";
  }

  function bytesToAscii(bytes, start, len) {
    var out = "";
    var end = Math.min(bytes.length, start + len);
    for (var i = start; i < end; i++) {
      out += String.fromCharCode(bytes[i]);
    }
    return out;
  }

  // 第 1 层校验：文件大小、扩展名、MIME
  function validateFileMeta(file) {
    if (!file) {
      return { ok: false, error: "未选择文件" };
    }
    var size = Number(file.size) || 0;
    if (size < LIMITS.MIN_FILE_BYTES) {
      return { ok: false, error: "文件过小或为空，请选有效的音频文件" };
    }
    if (size > LIMITS.MAX_FILE_BYTES) {
      return {
        ok: false,
        error: "文件超过 " + Math.round(LIMITS.MAX_FILE_BYTES / (1024 * 1024)) + "MB 上限，请先剪短或压缩后再导入"
      };
    }

    var ext = extractExt(file.name);
    if (!ext || !inArray(LIMITS.ALLOWED_EXTS, ext)) {
      return {
        ok: false,
        error: "不支持该文件格式，仅限 MP3 / WAV / M4A / OGG / AAC / FLAC 音频"
      };
    }

    var rawMime = String(file.type || "").split(";")[0].trim().toLowerCase();
    if (rawMime && !inArray(LIMITS.ALLOWED_MIMES, rawMime)) {
      return {
        ok: false,
        error: "文件类型不受支持（仅限纯音频，不支持视频或其它文件）"
      };
    }

    return { ok: true, ext: ext, mime: rawMime, size: size };
  }

  // 第 3 层校验：文件头魔数嗅探（防改后缀伪装、HTML/脚本/可执行文件/视频混入）
  function sniffAudioFormat(arrBuf, expectedExt) {
    if (!arrBuf || arrBuf.byteLength < 16) {
      return { ok: false, error: "文件内容过短，无法识别为合法音频" };
    }
    var b = new Uint8Array(arrBuf, 0, Math.min(arrBuf.byteLength, 256));
    var exp = String(expectedExt || "").toLowerCase();

    // 跳过 UTF-8 BOM 与空白后检测文本/HTML/XML/SVG 注入特征
    var p = 0;
    if (b.length >= 3 && b[0] === 0xEF && b[1] === 0xBB && b[2] === 0xBF) p = 3;
    while (p < b.length && (b[p] === 0x20 || b[p] === 0x09 || b[p] === 0x0A || b[p] === 0x0D)) p++;
    if (p < b.length && b[p] === 0x3C) { // '<'
      return { ok: false, error: "检测到非音频内容（疑似网页或脚本文件）" };
    }

    // 显式拦截常见危险文件或视频容器签名
    if (b[0] === 0x4D && b[1] === 0x5A) { // MZ (PE/EXE)
      return { ok: false, error: "检测到可执行文件特征，已拒绝导入" };
    }
    if (b[0] === 0x7F && b[1] === 0x45 && b[2] === 0x4C && b[3] === 0x46) { // ELF
      return { ok: false, error: "检测到可执行文件特征，已拒绝导入" };
    }
    if (b[0] === 0x50 && b[1] === 0x4B && b[2] === 0x03 && b[3] === 0x04) { // PK ZIP/APK/Office
      return { ok: false, error: "检测到压缩包特征，已拒绝导入" };
    }
    if (b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4E && b[3] === 0x47) { // PNG
      return { ok: false, error: "检测到图片文件特征，仅支持纯音频" };
    }
    if (b[0] === 0xFF && b[1] === 0xD8 && b[2] === 0xFF) { // JPEG
      return { ok: false, error: "检测到图片文件特征，仅支持纯音频" };
    }
    if (bytesToAscii(b, 0, 4) === "GIF8") {
      return { ok: false, error: "检测到图片文件特征，仅支持纯音频" };
    }
    if (bytesToAscii(b, 0, 4) === "%PDF") {
      return { ok: false, error: "检测到 PDF 文档特征，仅支持纯音频" };
    }
    if (b[0] === 0x1A && b[1] === 0x45 && b[2] === 0xDF && b[3] === 0xA3) { // EBML/MKV/WebM
      return { ok: false, error: "检测到视频容器（MKV/WebM），仅支持纯音频" };
    }

    var detected = "";
    var hasId3 = (b[0] === 0x49 && b[1] === 0x44 && b[2] === 0x33); // "ID3"
    var ftyp = bytesToAscii(b, 4, 4);

    if (bytesToAscii(b, 0, 4) === "RIFF" && bytesToAscii(b, 8, 4) === "WAVE") {
      detected = "wav";
    } else if (bytesToAscii(b, 0, 4) === "OggS") {
      detected = "ogg";
    } else if (bytesToAscii(b, 0, 4) === "fLaC") {
      detected = "flac";
    } else if (ftyp === "ftyp") {
      var brand = bytesToAscii(b, 8, 4);
      if (brand === "qt  ") {
        return { ok: false, error: "检测到 QuickTime 视频文件，仅支持纯音频" };
      }
      if (!M4A_BRANDS[brand]) {
        return { ok: false, error: "不支持的容器编码，请换用常见 M4A / MP3 / WAV 音频" };
      }
      detected = "m4a";
    } else if (b[0] === 0xFF && (b[1] & 0xF6) === 0xF0) {
      detected = "aac";
    } else if (hasId3) {
      detected = (exp === "aac" || exp === "flac") ? exp : "mp3";
    } else {
      // 跳过最多 128 个前导 0x00 寻找 MPEG 帧同步
      var i = 0;
      while (i < b.length - 1 && i < 128 && b[i] === 0x00) i++;
      if (i < b.length - 1 && b[i] === 0xFF && (b[i + 1] & 0xE0) === 0xE0 &&
          (b[i + 1] & 0x18) !== 0x08 && (b[i + 1] & 0x06) !== 0x00) {
        detected = "mp3";
      }
    }

    if (!detected) {
      return { ok: false, error: "文件头不是受支持的音频格式，可能已损坏或被改写后缀" };
    }

    if (exp) {
      var compat = (detected === exp) ||
        (exp === "aac" && (detected === "m4a" || hasId3)) ||
        (exp === "mp3" && hasId3) ||
        (exp === "flac" && hasId3);
      if (!compat) {
        return {
          ok: false,
          error: "文件后缀（." + exp + "）与实际音频格式（" + (FMT_LABELS[detected] || detected) + "）不一致"
        };
      }
    }

    return { ok: true, format: detected };
  }

  // ===== 按账号隔离的本地密钥管理 =====
  function getOrCreateOwnerKeyRecord(ownerKey) {
    var ok = ownerKey || currentOwnerKey;
    if (keyCache[ok]) return Promise.resolve(keyCache[ok]);

    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(KEY_STORE, "readonly");
        var req = tx.objectStore(KEY_STORE).get("k:" + ok);
        req.onsuccess = function() {
          if (req.result && req.result.key) {
            var cached = { mode: req.result.mode, key: req.result.key };
            keyCache[ok] = cached;
            resolve(cached);
            return;
          }
          // 创建新密钥（优先非导出 AES-GCM-256，降级为 32 字节随机流混淆）
          var makeKey;
          if (hasWebCryptoAes()) {
            makeKey = global.crypto.subtle.generateKey(
              { name: "AES-GCM", length: 256 },
              false, // 不可导出，防止脚本读取原始密钥字节
              ["encrypt", "decrypt"]
            ).then(function(ck) {
              return { mode: "aes-gcm-v2", key: ck };
            });
          } else {
            makeKey = Promise.resolve({ mode: "xor-v2", key: getRandomBytes(32) });
          }
          makeKey.then(function(rec) {
            var wtx = db.transaction(KEY_STORE, "readwrite");
            wtx.objectStore(KEY_STORE).put({ id: "k:" + ok, mode: rec.mode, key: rec.key, createdAt: Date.now() });
            wtx.oncomplete = function() {
              keyCache[ok] = rec;
              resolve(rec);
            };
            wtx.onerror = function() {
              reject(new Error("初始化本机加密密钥失败"));
            };
          }, reject);
        };
        req.onerror = function() { reject(new Error("读取本机加密密钥失败")); };
      });
    });
  }

  function xorTransform(bytes, secret, nonce) {
    var out = new Uint8Array(bytes.length);
    var sl = secret.length;
    var nl = nonce.length;
    for (var i = 0; i < bytes.length; i++) {
      var k = (secret[i % sl] ^ nonce[i % nl] ^ ((i * 131 + (i >> 8) * 17) & 0xFF)) & 0xFF;
      out[i] = bytes[i] ^ k;
    }
    return out;
  }

  function encryptBytes(plainBuf, ownerKey) {
    return getOrCreateOwnerKeyRecord(ownerKey).then(function(krec) {
      if (krec.mode === "aes-gcm-v2" && hasWebCryptoAes()) {
        var iv = getRandomBytes(12);
        return global.crypto.subtle.encrypt(
          { name: "AES-GCM", iv: iv },
          krec.key,
          plainBuf
        ).then(function(cipherBuf) {
          return { enc: "aes-gcm-v2", iv: iv, cipher: cipherBuf };
        });
      }
      var nonce = getRandomBytes(16);
      var keyBytes = (krec.key instanceof Uint8Array) ? krec.key : new Uint8Array(krec.key);
      var xored = xorTransform(new Uint8Array(plainBuf), keyBytes, nonce);
      return { enc: "xor-v2", iv: nonce, cipher: xored.buffer };
    });
  }

  function decryptBytes(rec, ownerKey) {
    return getOrCreateOwnerKeyRecord(ownerKey).then(function(krec) {
      if (rec.enc === "aes-gcm-v2") {
        if (!hasWebCryptoAes() || krec.mode !== "aes-gcm-v2") {
          throw new Error("当前环境无法解密该本机音频，请回到导入时的安全环境重试");
        }
        return global.crypto.subtle.decrypt(
          { name: "AES-GCM", iv: rec.iv },
          krec.key,
          rec.cipher
        );
      }
      if (rec.enc === "xor-v2") {
        if (krec.mode !== "xor-v2") {
          throw new Error("密钥模式不匹配，无法读取该本机音频");
        }
        var keyBytes = (krec.key instanceof Uint8Array) ? krec.key : new Uint8Array(krec.key);
        var plain = xorTransform(new Uint8Array(rec.cipher), keyBytes, rec.iv);
        return plain.buffer;
      }
      throw new Error("未知的本机音频封装格式");
    });
  }

  function buildMeta(rec) {
    var fmtLabel = FMT_LABELS[rec.fmt] || "音频";
    return {
      path: rec.path,
      name: rec.name || "本机声音",
      desc: "本机加密 · " + fmtLabel + " · " + formatDur(rec.durationSec) + " · " + formatSize(rec.size),
      group: "本机",
      layer: "texture",
      defaultWeight: 0.72,
      defaultPan: 0,
      defaultMode: "loop",
      defaultDensity: 0.4,
      icon: "",
      img: "img/moon-water.jpg",
      accent: "#e9b783",
      license: "仅限本机个人收听",
      source: "本机导入",
      isLocal: true,
      fmt: rec.fmt || "",
      size: Number(rec.size) || 0,
      durationSec: rec.durationSec || 0,
      createdAt: rec.createdAt || 0
    };
  }

  function refreshCacheFromRecords(records) {
    metaCache = {};
    orderedList = [];
    records.sort(function(a, b) { return (b.createdAt || 0) - (a.createdAt || 0); });
    for (var i = 0; i < records.length; i++) {
      var m = buildMeta(records[i]);
      metaCache[m.path] = m;
      orderedList.push(m);
    }
    return orderedList.slice();
  }

  function readFileAsArrayBuffer(file) {
    if (file && typeof file.arrayBuffer === "function") {
      return file.arrayBuffer();
    }
    return new Promise(function(resolve, reject) {
      var reader = new FileReader();
      reader.onload = function() { resolve(reader.result); };
      reader.onerror = function() { reject(new Error("读取本地文件失败")); };
      reader.readAsArrayBuffer(file);
    });
  }

  // 自动将旧版明文 v1 记录迁移为加密 v2 记录并归属当前 ownerKey
  function migrateLegacyRecord(db, rec, ownerKey) {
    return readFileAsArrayBuffer(rec.blob).then(function(buf) {
      var ext = extractExt(rec.origName) || "mp3";
      var sniff = sniffAudioFormat(buf, ext);
      var fmt = sniff.ok ? sniff.format : ext;
      return encryptBytes(buf, ownerKey).then(function(encObj) {
        var nextRec = {
          path: rec.path,
          ownerKey: ownerKey,
          name: rec.name || "本机声音",
          fmt: fmt,
          size: Number(rec.size) || buf.byteLength || 0,
          durationSec: rec.durationSec || 0,
          createdAt: rec.createdAt || Date.now(),
          enc: encObj.enc,
          iv: encObj.iv,
          cipher: encObj.cipher
        };
        return new Promise(function(resolve, reject) {
          var tx = db.transaction(STORE_NAME, "readwrite");
          tx.objectStore(STORE_NAME).put(nextRec);
          tx.oncomplete = function() { resolve(nextRec); };
          tx.onerror = function() { reject(new Error("迁移本机声音失败")); };
        });
      });
    });
  }

  function listAll() {
    var owner = currentOwnerKey;
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readonly");
        var req = tx.objectStore(STORE_NAME).getAll();
        req.onsuccess = function() { resolve(req.result || []); };
        req.onerror = function() { reject(new Error("读取本机声音列表失败")); };
      }).then(function(allRecs) {
        var mine = [];
        var migChain = Promise.resolve();
        for (var i = 0; i < allRecs.length; i++) {
          (function(rec) {
            if (!rec || !rec.path) return;
            if (rec.blob && !rec.cipher && !rec.ownerKey) {
              migChain = migChain.then(function() {
                return migrateLegacyRecord(db, rec, owner).then(function(migrated) {
                  mine.push(migrated);
                }).catch(function() {});
              });
            } else if (rec.ownerKey === owner && rec.cipher) {
              mine.push(rec);
            }
          })(allRecs[i]);
        }
        return migChain.then(function() {
          if (owner !== currentOwnerKey) {
            return orderedList.slice();
          }
          return refreshCacheFromRecords(mine);
        });
      });
    });
  }

  function getUsage() {
    var total = 0;
    for (var i = 0; i < orderedList.length; i++) {
      total += Number(orderedList[i].size) || 0;
    }
    return {
      count: orderedList.length,
      totalBytes: total,
      maxCount: LIMITS.MAX_COUNT,
      maxTotalBytes: LIMITS.MAX_TOTAL_BYTES
    };
  }

  function decodeWithCtx(ctx, buf) {
    return new Promise(function(resolve, reject) {
      var ret = ctx.decodeAudioData(buf, resolve, reject);
      if (ret && typeof ret.then === "function") {
        ret.then(resolve, reject);
      }
    });
  }

  function importFile(file, audioCtx) {
    var metaCheck = validateFileMeta(file);
    if (!metaCheck.ok) {
      return Promise.reject(new Error(metaCheck.error));
    }

    // 第 2 层校验：当前账号数量与总容量配额
    var usage = getUsage();
    if (usage.count >= LIMITS.MAX_COUNT) {
      return Promise.reject(new Error("最多保存 " + LIMITS.MAX_COUNT + " 条本机声音，请先删除不常用的再导入"));
    }
    if (usage.totalBytes + metaCheck.size > LIMITS.MAX_TOTAL_BYTES) {
      return Promise.reject(new Error("本机声音总容量超过 " + Math.round(LIMITS.MAX_TOTAL_BYTES / (1024 * 1024)) + "MB 上限，请先清理部分条目"));
    }

    var owner = currentOwnerKey;
    var ctx = audioCtx;
    var createdTempCtx = false;
    if (!ctx) {
      var Ctx = global.AudioContext || global.webkitAudioContext;
      if (!Ctx) return Promise.reject(new Error("当前浏览器不支持音频解码"));
      ctx = new Ctx();
      createdTempCtx = true;
    }

    function closeTemp() {
      if (createdTempCtx && typeof ctx.close === "function") {
        try { ctx.close().catch(function() {}); } catch (e) {}
      }
    }

    return readFileAsArrayBuffer(file).then(function(arrBuf) {
      var sniff = sniffAudioFormat(arrBuf, metaCheck.ext);
      if (!sniff.ok) {
        closeTemp();
        throw new Error(sniff.error);
      }

      // decodeAudioData 会消耗传入的 ArrayBuffer，先拷贝一份校验解码
      var copyForDecode = arrBuf.slice(0);
      return decodeWithCtx(ctx, copyForDecode).then(function(decoded) {
        closeTemp();
        if (!decoded || !decoded.numberOfChannels || decoded.numberOfChannels < 1) {
          throw new Error("该文件没有有效音轨，请换用常见音频文件");
        }
        var dur = Number(decoded.duration) || 0;
        if (dur < LIMITS.MIN_DURATION_SEC) {
          throw new Error("音频时长过短（至少需 1 秒）");
        }
        if (dur > LIMITS.MAX_DURATION_SEC) {
          throw new Error("音频超过 " + Math.round(LIMITS.MAX_DURATION_SEC / 60) + " 分钟上限，请截取片段后再导入");
        }

        return encryptBytes(arrBuf, owner).then(function(encObj) {
          var path = "local_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6);
          var rec = {
            path: path,
            ownerKey: owner,
            name: cleanDisplayName(file.name),
            fmt: sniff.format,
            size: metaCheck.size,
            durationSec: dur,
            createdAt: Date.now(),
            enc: encObj.enc,
            iv: encObj.iv,
            cipher: encObj.cipher
          };
          return openDb().then(function(db) {
            return new Promise(function(resolve, reject) {
              var tx = db.transaction(STORE_NAME, "readwrite");
              tx.objectStore(STORE_NAME).put(rec);
              tx.oncomplete = function() {
                var meta = buildMeta(rec);
                if (owner === currentOwnerKey) {
                  metaCache[meta.path] = meta;
                  orderedList.unshift(meta);
                }
                resolve(meta);
              };
              tx.onerror = function() {
                reject(new Error("保存到本机加密存储失败（可能是浏览器空间不足）"));
              };
            });
          });
        });
      }, function() {
        closeTemp();
        throw new Error("无法解码该音频文件，请换用标准的 MP3 / WAV / M4A / OGG / AAC / FLAC 文件");
      });
    });
  }

  // 防窃取：不对外暴露原始字节或 Blob，解密后直接送入 AudioContext 解码并返回 AudioBuffer
  function decodeAudioData(path, audioCtx) {
    if (!audioCtx || typeof audioCtx.decodeAudioData !== "function") {
      return Promise.reject(new Error("缺少可用的音频解码上下文"));
    }
    var owner = currentOwnerKey;
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readonly");
        var req = tx.objectStore(STORE_NAME).get(path);
        req.onsuccess = function() {
          var rec = req.result;
          if (!rec || !rec.cipher) {
            reject(new Error("本机找不到该私密声音文件（可能已被删除或更换了浏览器）"));
            return;
          }
          if (rec.ownerKey !== owner) {
            reject(new Error("无权读取其他账号在本机导入的私密声音"));
            return;
          }
          decryptBytes(rec, owner).then(function(plainBuf) {
            return decodeWithCtx(audioCtx, plainBuf);
          }).then(resolve, reject);
        };
        req.onerror = function() { reject(new Error("读取本机声音失败")); };
      });
    });
  }

  function remove(path) {
    var owner = currentOwnerKey;
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readwrite");
        var store = tx.objectStore(STORE_NAME);
        var req = store.get(path);
        req.onsuccess = function() {
          var rec = req.result;
          if (rec && rec.ownerKey && rec.ownerKey !== owner) {
            reject(new Error("无权删除其他账号的本机声音"));
            return;
          }
          store.delete(path);
        };
        tx.oncomplete = function() {
          delete metaCache[path];
          orderedList = orderedList.filter(function(m) { return m.path !== path; });
          resolve();
        };
        tx.onerror = function() { reject(new Error("删除失败")); };
      });
    });
  }

  function clearAll() {
    var owner = currentOwnerKey;
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction([STORE_NAME, KEY_STORE], "readwrite");
        var store = tx.objectStore(STORE_NAME);
        var kstore = tx.objectStore(KEY_STORE);
        var req = store.getAll();
        req.onsuccess = function() {
          var all = req.result || [];
          for (var i = 0; i < all.length; i++) {
            if (all[i] && all[i].ownerKey === owner) {
              store.delete(all[i].path);
            }
          }
          kstore.delete("k:" + owner);
        };
        tx.oncomplete = function() {
          delete keyCache[owner];
          if (owner === currentOwnerKey) {
            metaCache = {};
            orderedList = [];
            clearFreePin();
          }
          resolve();
        };
        tx.onerror = function() { reject(new Error("清空本机声音失败")); };
      });
    });
  }

  function getMeta(path) {
    return metaCache[path] || null;
  }

  function getCachedList() {
    return orderedList.slice();
  }

  global.YexiLocalSounds = {
    LIMITS: LIMITS,
    FREE_LIMIT: FREE_LIMIT,
    isLocalPath: isLocalPath,
    isMemberPayload: isMemberPayload,
    getAccessSnapshot: getAccessSnapshot,
    getPinnedPath: getPinnedPath,
    isPinLocked: isPinLocked,
    confirmFreeChoice: confirmFreeChoice,
    clearFreePin: clearFreePin,
    setOwner: setOwner,
    getOwner: getOwner,
    validateFileMeta: validateFileMeta,
    sniffAudioFormat: sniffAudioFormat,
    listAll: listAll,
    importFile: importFile,
    decodeAudioData: decodeAudioData,
    remove: remove,
    clearAll: clearAll,
    getMeta: getMeta,
    getCachedList: getCachedList,
    getUsage: getUsage
  };
})(window);
