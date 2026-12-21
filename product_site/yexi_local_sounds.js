// 夜息 · 纯本机音视频导入与 IndexedDB 私有存储（纯 ES5）
// 隐私与合规：文件仅保存在用户本机浏览器 IndexedDB 中，绝不上传服务器，禁止发广场或商用导出

(function(global) {
  var DB_NAME = "yexi_local_sounds_v1";
  var STORE_NAME = "sounds";
  var DB_VER = 1;
  var MAX_FILE_BYTES = 180 * 1024 * 1024; // 180MB 上限，防浏览器解码内存溢出
  var FREE_LIMIT = 1;
  var PIN_KEY = "yexi_local_free_pin_v1";
  var PIN_LOCKED_KEY = "yexi_local_free_pin_locked_v1";

  var dbPromise = null;
  var metaCache = {}; // { "local_xxx": { path, name, desc, ... } }
  var orderedList = [];

  function isLocalPath(path) {
    return String(path || "").indexOf("local_") === 0;
  }

  function getPinnedPath() {
    try {
      return global.localStorage ? (global.localStorage.getItem(PIN_KEY) || "") : "";
    } catch (e) {
      return "";
    }
  }

  function isPinLocked() {
    try {
      return !!(global.localStorage && global.localStorage.getItem(PIN_LOCKED_KEY) === "1");
    } catch (e) {
      return false;
    }
  }

  function clearFreePin() {
    try {
      if (global.localStorage) {
        global.localStorage.removeItem(PIN_KEY);
        global.localStorage.removeItem(PIN_LOCKED_KEY);
      }
    } catch (e) {}
  }

  // 到期后仅允许一开始选择 1 次保留轨道，选定即锁死，杜绝反复切换白嫖
  function confirmFreeChoice(path) {
    if (!path || !isLocalPath(path)) return false;
    if (isPinLocked()) return false;
    try {
      if (global.localStorage) {
        global.localStorage.setItem(PIN_KEY, String(path));
        global.localStorage.setItem(PIN_LOCKED_KEY, "1");
      }
    } catch (e) {}
    return true;
  }

  function _checkFutureTs(val) {
    if (!val) return false;
    var n = Number(val);
    if (!isFinite(n) || n <= 0) return false;
    // 兼容秒级和毫秒级时间戳
    var ms = n < 1e12 ? n * 1000 : n;
    return ms > Date.now();
  }

  function _checkObjMember(obj) {
    if (!obj || typeof obj !== "object") return false;
    if (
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
      _checkFutureTs(obj.membership_expires_at) ||
      _checkFutureTs(obj.expires_at) ||
      _checkFutureTs(obj.vip_until) ||
      _checkFutureTs(obj.entitled_until)
    ) {
      return true;
    }
    return false;
  }

  function isMemberPayload(meData) {
    if (meData === true) return true;
    if (!meData || typeof meData !== "object") return false;
    return _checkObjMember(meData) || _checkObjMember(meData.user) || _checkObjMember(meData.entitlement);
  }

  // 纯只读计算访问状态：绝不修改、绝不删除 IndexedDB 中任何已导入的音视频数据
  function getAccessSnapshot(isMember) {
    var member = !!isMember;
    var total = orderedList.length;
    if (member) {
      // 有效会员/续费成功：清空历史到期锁，100% 立即全解锁
      clearFreePin();
      return {
        isMember: true,
        freeLimit: FREE_LIMIT,
        totalCount: total,
        lockedCount: 0,
        activeFreePath: null,
        needsChoice: false,
        choiceLocked: false,
        canImportMore: true,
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
    // 非会员且本地已存 > 1 条（会员到期场景）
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
      // 尚未做一次性选择：先全部待选，选定 1 条后立刻锁死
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
      };
      req.onsuccess = function(e) { resolve(e.target.result); };
      req.onerror = function() { reject(new Error("打开本机音频库失败")); };
    });
    return dbPromise;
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

  function buildMeta(rec) {
    var isVideo = /^video\//i.test(rec.mime || "") || /\.(mp4|mov|webm|mkv)$/i.test(rec.origName || "");
    return {
      path: rec.path,
      name: rec.name || "本机声音",
      desc: "本机私密 · " + (isVideo ? "已抽音轨" : "本地音频") + " · " + formatDur(rec.durationSec),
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

  function listAll() {
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readonly");
        var store = tx.objectStore(STORE_NAME);
        var req = store.getAll();
        req.onsuccess = function() {
          resolve(refreshCacheFromRecords(req.result || []));
        };
        req.onerror = function() { reject(new Error("读取本机声音列表失败")); };
      });
    });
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

  function importFile(file, audioCtx) {
    if (!file) return Promise.reject(new Error("未选择文件"));
    if (file.size > MAX_FILE_BYTES) {
      return Promise.reject(new Error("文件超过 180MB，建议截取 5~10 分钟精华片段再导入"));
    }

    var ctx = audioCtx;
    var createdTempCtx = false;
    if (!ctx) {
      var Ctx = global.AudioContext || global.webkitAudioContext;
      if (!Ctx) return Promise.reject(new Error("当前浏览器不支持音频解码"));
      ctx = new Ctx();
      createdTempCtx = true;
    }

    return readFileAsArrayBuffer(file).then(function(arrBuf) {
      // decodeAudioData 会消耗传入的 ArrayBuffer，先拷贝一份用于校验解码
      var copyForDecode = arrBuf.slice(0);
      return new Promise(function(resolve, reject) {
        var ret = ctx.decodeAudioData(copyForDecode, resolve, reject);
        if (ret && typeof ret.then === "function") {
          ret.then(resolve, reject);
        }
      }).then(function(decoded) {
        if (createdTempCtx && typeof ctx.close === "function") {
          ctx.close().catch(function() {});
        }
        var path = "local_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6);
        var rec = {
          path: path,
          name: cleanDisplayName(file.name),
          origName: file.name || "",
          mime: file.type || "",
          size: file.size || 0,
          durationSec: decoded.duration || 0,
          createdAt: Date.now(),
          blob: new Blob([arrBuf], { type: file.type || "application/octet-stream" })
        };
        return openDb().then(function(db) {
          return new Promise(function(resolve, reject) {
            var tx = db.transaction(STORE_NAME, "readwrite");
            tx.objectStore(STORE_NAME).put(rec);
            tx.oncomplete = function() {
              var meta = buildMeta(rec);
              metaCache[meta.path] = meta;
              orderedList.unshift(meta);
              resolve(meta);
            };
            tx.onerror = function() { reject(new Error("保存到本机存储失败（可能是浏览器空间不足）")); };
          });
        });
      }, function() {
        if (createdTempCtx && typeof ctx.close === "function") {
          ctx.close().catch(function() {});
        }
        throw new Error("无法从该文件提取音轨，请换用常见的 MP3 / WAV / M4A / MP4 文件");
      });
    });
  }

  function loadArrayBuffer(path) {
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readonly");
        var req = tx.objectStore(STORE_NAME).get(path);
        req.onsuccess = function() {
          var rec = req.result;
          if (!rec || !rec.blob) {
            reject(new Error("本机找不到该私密声音文件（可能已被删除或更换了浏览器）"));
            return;
          }
          readFileAsArrayBuffer(rec.blob).then(resolve, reject);
        };
        req.onerror = function() { reject(new Error("读取本机声音失败")); };
      });
    });
  }

  function remove(path) {
    return openDb().then(function(db) {
      return new Promise(function(resolve, reject) {
        var tx = db.transaction(STORE_NAME, "readwrite");
        tx.objectStore(STORE_NAME).delete(path);
        tx.oncomplete = function() {
          delete metaCache[path];
          orderedList = orderedList.filter(function(m) { return m.path !== path; });
          resolve();
        };
        tx.onerror = function() { reject(new Error("删除失败")); };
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
    FREE_LIMIT: FREE_LIMIT,
    isLocalPath: isLocalPath,
    isMemberPayload: isMemberPayload,
    getAccessSnapshot: getAccessSnapshot,
    getPinnedPath: getPinnedPath,
    isPinLocked: isPinLocked,
    confirmFreeChoice: confirmFreeChoice,
    clearFreePin: clearFreePin,
    listAll: listAll,
    importFile: importFile,
    loadArrayBuffer: loadArrayBuffer,
    remove: remove,
    getMeta: getMeta,
    getCachedList: getCachedList
  };
})(window);
