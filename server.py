# 轻量后端 API + 静态页面：一个端口同时服务前后端
# key 只在这个文件所在的服务端读取，绝不发给浏览器
# 只用标准库 http.server，不装 Flask

import contextlib
import gzip
import http.cookies
import json
import hashlib
import hmac
import mimetypes
import os
import random
import re
import secrets
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.parse
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend"))

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import alerts
import storage_paths
import understanding_brain
import sound_catalog
import audio_remix
import 素材执行层 as executor
import feedback_translate as ft
import memory_system as memory
import auth_db
import rate_limit
import pay_window
import lineage
import input_guard
import pay
import nowpay

# 部署平台通过 PORT 环境变量注入端口，本机开发默认 8000
PORT = int(os.environ.get("PORT", "8000"))
BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = storage_paths.CACHE_DIR
SITE_DIR = os.path.join(BASE, "product_site")
SERVER_STARTED_AT = time.time()


def _resolve_commit_sha():
    env_sha = storage_paths._read_env_value("YEXI_COMMIT_SHA")
    if env_sha:
        return env_sha[:40]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=BASE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return out.decode("utf-8", errors="ignore").strip()[:40]
    except Exception:
        return ""


SERVER_COMMIT_SHA = _resolve_commit_sha()

# 请求体上限：不限制的话，一个超大 Content-Length 就能把内存吃满。
# 1MB 对本项目所有接口都绰绰有余（社区帖子、反馈、意图 JSON 都很小）。
MAX_BODY_BYTES = 1024 * 1024


class BodyTooLarge(Exception):
    """请求体超过上限。"""

    pass


class BadContentLength(Exception):
    """Content-Length 不是合法数字。"""

    pass

# 意见箱管理口令：只放服务端环境变量，不写死在前端。
# 本机没配就用开发口令；线上（YEXI_PAY_MODE=prod）没配必须拒绝启动，
# 绝不能让 dev 默认口令流到公网管理接口上。
_ADMIN_TOKEN_ENV = os.environ.get("YEXI_ADMIN_TOKEN", "").strip()
if pay.PAY_MODE == "prod" and not _ADMIN_TOKEN_ENV:
    raise RuntimeError(
        "生产模式必须设置 YEXI_ADMIN_TOKEN："
        "请在 /etc/yexi.env 配置，并确认 systemd 服务引用了 EnvironmentFile=/etc/yexi.env"
    )
ADMIN_TOKEN = _ADMIN_TOKEN_ENV or "yexi-dev-admin"
if not _ADMIN_TOKEN_ENV:
    print("[安全警告] YEXI_ADMIN_TOKEN 未设置，使用开发默认口令，仅限本地开发", flush=True)


def _admin_ok(handler):
    """管理接口鉴权：比对 X-Admin-Token 请求头，用 constant-time 防时序攻击。"""
    raw = (handler.headers.get("X-Admin-Token") or "").strip()
    return hmac.compare_digest(raw, ADMIN_TOKEN)


def _hotlink_blocked(handler):
    """防盗链：只拦「明确来自外站」的图片/音频请求，不确定的一律放行。
    原则（依据 MDN + 本项目 Referrer-Policy）：
      - 没有 Referer：放行（可能是用户直接打开、或浏览器隐私设置主动省略）
      - 本机/本地开发：放行
      - Referer 的 host 和请求 host 一致（同源）：放行
      - 明确是别的网站：拦截（这就是白嫖带宽的盗链）
    注意：curl 可以伪造 Referer，所以这层只防浏览器里的普通盗链，
    防不住蓄意下载——CC0 音频本来也允许下载，目标只是别让别人网页白嫖带宽。
    """
    ref = (handler.headers.get("Referer") or "").strip()
    if not ref:
        return False
    try:
        ref_host = urllib.parse.urlparse(ref).hostname or ""
    except Exception:
        return False  # 解析不了就放行，宁可漏拦也不误伤
    if not ref_host:
        return False

    # 本机/本地开发白名单
    if ref_host in ("localhost", "127.0.0.1", "::1"):
        return False

    # 和请求目标 host 一致 = 同源，放行
    req_host = (handler.headers.get("Host") or "").split(":")[0].strip().lower()
    if ref_host.lower() == req_host:
        return False

    # 到这里仍是外站 Referer，但可能是我们自己的公网域名/IP（从 GitHub 部署手册看是 IP 访问）
    # 若 ref_host 就是请求 host 的另一种写法，也放行——上面已覆盖大多数情况
    return True


from collections import OrderedDict

_STATIC_DIGEST_LOCK = threading.Lock()
_STATIC_DIGEST_CACHE = {}  # path -> (mtime_ns, size, digest12)
_STATIC_GZIP_LOCK = threading.Lock()
_STATIC_GZIP_CACHE = OrderedDict()  # (full, mtime_ns, size) -> bytes
_STATIC_GZIP_TOTAL_BYTES = 0
_STATIC_GZIP_MAX_ITEMS = 64
_STATIC_GZIP_MAX_FILE_BYTES = 1024 * 1024
_STATIC_GZIP_MAX_TOTAL_BYTES = 8 * 1024 * 1024
_FINGERPRINT_ASSET_RE = re.compile(r"^(.+)\.([0-9a-f]{12})\.(js|css)$", re.I)

_ACTIVE_STREAMS_LOCK = threading.Lock()
_ACTIVE_STREAMS = {}  # abspath -> refcount

_PERF_LOCK = threading.Lock()
_PERF_STATS = {
    "api": {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "samples": []},
    "audio_render": {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "samples": []},
    "audio_stream": {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "samples": []},
}


def _record_perf(bucket, elapsed_ms):
    with _PERF_LOCK:
        b = _PERF_STATS.get(bucket)
        if not b:
            return
        b["count"] += 1
        b["total_ms"] += elapsed_ms
        if elapsed_ms > b["max_ms"]:
            b["max_ms"] = elapsed_ms
        samples = b["samples"]
        samples.append(round(elapsed_ms, 2))
        if len(samples) > 100:
            del samples[:-100]


def _get_perf_stats():
    with _PERF_LOCK:
        out = {}
        for k, b in _PERF_STATS.items():
            cnt = b["count"]
            samples = sorted(b["samples"])
            p95 = samples[int(0.95 * (len(samples) - 1))] if samples else 0.0
            out[k] = {
                "count": cnt,
                "avg_ms": round(b["total_ms"] / cnt, 2) if cnt else 0.0,
                "p95_ms": round(p95, 2),
                "max_ms": round(b["max_ms"], 2),
            }
        return out


def _enter_active_stream(fpath):
    ap = os.path.abspath(fpath)
    with _ACTIVE_STREAMS_LOCK:
        _ACTIVE_STREAMS[ap] = _ACTIVE_STREAMS.get(ap, 0) + 1


def _leave_active_stream(fpath):
    ap = os.path.abspath(fpath)
    with _ACTIVE_STREAMS_LOCK:
        cur = _ACTIVE_STREAMS.get(ap, 0)
        if cur <= 1:
            _ACTIVE_STREAMS.pop(ap, None)
        else:
            _ACTIVE_STREAMS[ap] = cur - 1


def _is_active_stream(fpath):
    ap = os.path.abspath(fpath)
    with _ACTIVE_STREAMS_LOCK:
        return _ACTIVE_STREAMS.get(ap, 0) > 0


def _static_file_digest(full, st=None):
    if st is None:
        st = os.stat(full)
    key = os.path.abspath(full)
    with _STATIC_DIGEST_LOCK:
        cached = _STATIC_DIGEST_CACHE.get(key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    with open(full, "rb") as f:
        data = f.read()
    if full.lower().endswith((".js", ".css")):
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    digest = hashlib.sha256(data).hexdigest()[:12]
    with _STATIC_DIGEST_LOCK:
        _STATIC_DIGEST_CACHE[key] = (st.st_mtime_ns, st.st_size, digest)
    return digest


def _resolve_fingerprinted_asset(full, rel):
    """支持 <name>.<12hex>.(js|css) 过渡访问：优先 dist_assets，回退同名源文件。"""
    if os.path.isfile(full):
        return full, ""
    norm_rel = rel.replace("\\", "/")
    if "/" in norm_rel:
        return full, ""
    m = _FINGERPRINT_ASSET_RE.match(norm_rel)
    if not m:
        return full, ""
    stem, req_hash, ext = m.group(1), m.group(2).lower(), m.group(3).lower()
    dist_cand = os.path.normpath(os.path.join(SITE_DIR, "dist_assets", norm_rel))
    if dist_cand.startswith(os.path.abspath(SITE_DIR) + os.sep) and os.path.isfile(dist_cand):
        return dist_cand, req_hash
    orig_cand = os.path.normpath(os.path.join(SITE_DIR, f"{stem}.{ext}"))
    if orig_cand.startswith(os.path.abspath(SITE_DIR) + os.sep) and os.path.isfile(orig_cand):
        return orig_cand, req_hash
    return full, ""


def _is_client_gone(ex):
    """客户端主动断开（关标签、刷新、取消请求）或传输超时时写 socket 会收到 RST/EPIPE/ETIMEDOUT。
    这不是服务端错误，不记 500、不告警、不打印栈。"""
    if isinstance(ex, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return True
    return isinstance(ex, OSError) and ex.errno in (32, 103, 104, 110, 10053, 10054, 10060)


def serve_static(handler, path):
    # 只服务 product_site 里的文件；API 路径不在这里处理。
    # 拆出查询串（?v=12 这类版本号），缓存策略要看它。
    # 注意：调用方传进来的 path 已经被 urlparse 剥过查询串了，
    # 所以这里要从 handler.path 取原始的完整地址。
    clean_path, _, query = handler.path.partition("?")
    if clean_path == "/" or clean_path == "":
        clean_path = "/home.html"
    rel = urllib.parse.unquote(clean_path).lstrip("/")
    full = os.path.normpath(os.path.join(SITE_DIR, rel))
    # 防路径穿越：解析后必须仍在 SITE_DIR 里面
    if not full.startswith(os.path.abspath(SITE_DIR) + os.sep):
        handler.send_json({"error": "forbidden"}, 403)
        return
    if clean_path == "/favicon.ico" and not os.path.isfile(full):
        icon_fallback = os.path.join(SITE_DIR, "pwa-icon-192.png")
        if os.path.isfile(icon_fallback):
            full = icon_fallback
    full, path_hash = _resolve_fingerprinted_asset(full, rel)
    if not os.path.isfile(full):
        handler.send_json({"error": "not found"}, 404)
        return
    # 防盗链：只拦图片/音频这类"值得偷"的静态资源，HTML/CSS/JS 不拦
    # （页面本身要能被正常链接、被搜索引擎/微信抓取预览）
    if full.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp3", ".wav", ".ogg")):
        if _hotlink_blocked(handler):
            handler.send_json({"error": "forbidden"}, 403)
            return
    # 图片自动转 WebP（内容协商）：浏览器说支持 image/webp 且磁盘上有同名 .webp，
    # 就发 WebP，体积比 JPG 省 40% 左右；不支持的浏览器照拿原 JPG，不用改一行前端代码。
    # 转换脚本见 legacy/scripts/make_webp.py，改过原图后重跑一次即可。
    accept_encoding = handler.headers.get("Accept-Encoding", "")
    accept_type = handler.headers.get("Accept", "")
    want_webp = "image/webp" in accept_type and full.lower().endswith(
        (".jpg", ".jpeg", ".png")
    )
    webp_path = os.path.splitext(full)[0] + ".webp"
    if want_webp and os.path.isfile(webp_path):
        full = webp_path

    st = os.stat(full)
    file_size = st.st_size
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    is_text = (
        ctype.startswith("text/")
        or "javascript" in ctype
        or "json" in ctype
        or "svg" in ctype
        or "xml" in ctype
    )
    if is_text and "charset=" not in ctype:
        ctype += "; charset=utf-8"

    # 缓存策略：
    # - HTML 会随功能更新，短缓存（5 分钟），改版后最多等 5 分钟生效
    # - 带内容指纹（?v=<12hex> 或 <name>.<12hex>.(js|css)）且指纹与当前文件内容一致时才长缓存 immutable；
    #   若版本号过期/未匹配，降级为短缓存，防止浏览器长期锁定旧脚本
    # - 其他图片/json 一小时
    is_html = clean_path.endswith(".html") or clean_path == "/"
    is_versioned_code = full.lower().endswith((".js", ".css"))
    qs_map = urllib.parse.parse_qs(query) if query else {}
    req_v = (qs_map.get("v", [""])[0] or "").strip().lower()
    if is_html:
        cache = "public, max-age=300"
    elif is_versioned_code and (path_hash or req_v):
        digest12 = _static_file_digest(full, st)
        if path_hash == digest12 or req_v == digest12:
            cache = "public, max-age=31536000, immutable"
        else:
            cache = "public, max-age=300, must-revalidate"
    else:
        cache = "public, max-age=3600"

    # HEAD 请求只查文件属性，不读正文内容，避免 100MB 下载文件在探活时被读进内存
    if getattr(handler, "_head_only", False):
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(file_size))
        handler.send_header("Cache-Control", cache)
        handler.send_header("Vary", "Accept, Accept-Encoding")
        handler.end_headers()
        return

    # gzip：小中体积文本类资源压缩后再发，体积通常能省 60%~75%。
    # 对 <= 1MB 的文本资源做有界内存缓存，避免重复读盘和反复压缩。
    # 图片/音频/APK 直接分块流式传输，不占大块内存。
    if is_text and "gzip" in accept_encoding and 512 < file_size <= 4 * 1024 * 1024:
        gz_body = None
        cache_key = None
        if file_size <= _STATIC_GZIP_MAX_FILE_BYTES:
            cache_key = (full, st.st_mtime_ns, st.st_size)
            with _STATIC_GZIP_LOCK:
                cached = _STATIC_GZIP_CACHE.get(cache_key)
                if cached is not None:
                    gz_body = cached
        if gz_body is None:
            with open(full, "rb") as f:
                raw_body = f.read()
            gz_body = gzip.compress(raw_body, compresslevel=6)
            if cache_key is not None and len(gz_body) <= _STATIC_GZIP_MAX_TOTAL_BYTES:
                with _STATIC_GZIP_LOCK:
                    global _STATIC_GZIP_TOTAL_BYTES
                    old = _STATIC_GZIP_CACHE.pop(cache_key, None)
                    if old is not None:
                        _STATIC_GZIP_TOTAL_BYTES -= len(old)
                    while (
                        len(_STATIC_GZIP_CACHE) >= _STATIC_GZIP_MAX_ITEMS
                        or _STATIC_GZIP_TOTAL_BYTES + len(gz_body) > _STATIC_GZIP_MAX_TOTAL_BYTES
                    ) and _STATIC_GZIP_CACHE:
                        _, oldest_val = _STATIC_GZIP_CACHE.popitem(last=False)
                        _STATIC_GZIP_TOTAL_BYTES -= len(oldest_val)
                    _STATIC_GZIP_CACHE[cache_key] = gz_body
                    _STATIC_GZIP_TOTAL_BYTES += len(gz_body)
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(gz_body)))
        handler.send_header("Cache-Control", cache)
        handler.send_header("Vary", "Accept, Accept-Encoding")
        handler.send_header("Content-Encoding", "gzip")
        handler.end_headers()
        try:
            handler.wfile.write(gz_body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        return

    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(file_size))
    handler.send_header("Cache-Control", cache)
    handler.send_header("Vary", "Accept, Accept-Encoding")
    handler.end_headers()
    with open(full, "rb") as src:
        try:
            shutil.copyfileobj(src, handler.wfile, 256 * 1024)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def _stream_audio_file(handler, fpath, ctype, restricted=False, extra_headers=None):
    """流式发送音频文件并支持 Range 分片（限制开放式 Range 单次最大 512KB，避免弱网/代理长连接超时）。"""
    t0 = time.monotonic()
    total = os.path.getsize(fpath)
    if total <= 0:
        handler.send_json({"error": "音频不存在"}, 404)
        return

    CHUNK = 256 * 1024
    OPEN_RANGE_MAX = 512 * 1024
    start, end = 0, total - 1
    is_partial = False

    rng = handler.headers.get("Range", "")
    if rng.startswith("bytes=") and "," not in rng:
        spec = rng[6:].strip()
        parts = spec.split("-", 1)
        if len(parts) == 2:
            try:
                if parts[0] == "":
                    suffix = int(parts[1])
                    if suffix <= 0:
                        raise ValueError("empty suffix")
                    start = max(0, total - suffix)
                    end = total - 1
                elif parts[1] == "":
                    start = int(parts[0])
                    end = min(total - 1, start + OPEN_RANGE_MAX - 1)
                else:
                    start = int(parts[0])
                    end = min(int(parts[1]), total - 1)
                if not (0 <= start <= end < total):
                    handler.send_response(416)
                    handler.send_cors_headers()
                    handler.send_header("Content-Range", f"bytes */{total}")
                    handler.end_headers()
                    return
                is_partial = True
            except ValueError:
                start, end = 0, total - 1
                is_partial = False

    length = end - start + 1
    handler.send_response(206 if is_partial else 200)
    handler.send_header("Content-Type", ctype)
    handler.send_cors_headers()
    handler.send_header("Accept-Ranges", "bytes")
    if restricted:
        handler.send_header("Cache-Control", "private, no-store")
        handler.send_header("Pragma", "no-cache")
        handler.send_header("Vary", "Authorization, Cookie")
    else:
        handler.send_header("Cache-Control", "public, max-age=86400")
    if is_partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
    if extra_headers:
        for hk, hv in extra_headers:
            handler.send_header(hk, hv)
    handler.send_header("Content-Length", str(length))
    handler.end_headers()

    if getattr(handler, "_head_only", False):
        return

    _enter_active_stream(fpath)
    try:
        with open(fpath, "rb") as f:
            f.seek(start)
            remain = length
            while remain > 0:
                chunk = f.read(min(CHUNK, remain))
                if not chunk:
                    break
                try:
                    handler.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
                remain -= len(chunk)
    finally:
        _leave_active_stream(fpath)
        _record_perf("audio_stream", (time.monotonic() - t0) * 1000.0)


def _read_body_text(handler):
    # 先校验长度再读，避免直接按攻击者给的 Content-Length 分配内存。
    # 校验失败时不能继续读，交给 do_POST 回 413/400 并关连接。
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError):
        raise BadContentLength()
    if length < 0 or length > MAX_BODY_BYTES:
        raise BodyTooLarge()
    return handler.rfile.read(length).decode("utf-8")


def read_body(handler):
    return json.loads(_read_body_text(handler))


def read_form(handler):
    # 支付宝的异步通知是表单编码（application/x-www-form-urlencoded），不是 JSON
    raw = _read_body_text(handler)
    parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items()}


def send_text(handler, text, code=200):
    body = text.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def get_token(handler):
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    cookie_hdr = handler.headers.get("Cookie", "")
    if cookie_hdr:
        try:
            c = http.cookies.SimpleCookie()
            c.load(cookie_hdr)
            if "yexi_token" in c:
                return (c["yexi_token"].value or "").strip()
        except Exception:
            pass
    return ""


def current_user(handler):
    # 从 Authorization: Bearer <token> 或 HttpOnly Cookie 识别登录用户，未登录返回 None（游客）
    tok = get_token(handler)
    if not tok:
        return None
    return auth_db.user_from_token(tok)


# 游客模式边界：这类操作会写公共内容或用到身份，游客一律拦下。
# 返回 user（已登录）或 None（已回 401，调用方直接 return）。
# 只挡写操作，不影响听声/打分/本地存档这些核心体验。
def require_login(handler, what):
    user = current_user(handler)
    if not user:
        self_send_need_login(handler, what)
        return None
    return user


def self_send_need_login(handler, what):
    handler.send_json(
        {"error": "登录后才能" + what + "，游客可以先听听看", "need_login": True}, 401
    )


def get_user_memory(user, handler=None):
    # 登录用户从数据库读记忆；游客按客户端 ID 读隔离的本地 JSON
    store = _recipe_store(user, handler)
    ep = store.read("ear_profile.json")
    ear_profile = ep if isinstance(ep, dict) and ep.get("archetype_id") else None
    pref = store.read("preferences.json")
    good = store.read("good_recipes.json")
    bad = store.read("bad_cases.json")
    return {
        "preferences": pref.get("counts", {}) if isinstance(pref, dict) else {},
        "good_count": len(good.get("recipes", [])) if isinstance(good, dict) else 0,
        "bad_count": len(bad.get("cases", [])) if isinstance(bad, dict) else 0,
        "ear_profile": ear_profile,
    }


def _good_recipes_store(user, handler=None):
    """AI 配声收藏存在 good_recipes.json；登录用户走数据库，游客按客户端 ID 隔离。"""
    if user:
        return memory.DbStore(user["id"])
    cid = _client_id(handler)
    return memory.FileStore(namespace=cid) if cid else memory.FileStore()


def _normalize_good_items(items):
    """把 [[path, weight], ...] 或 [{path, weight...}] 统一成前端要的对象格式。"""
    out = []
    for it in items or []:
        if isinstance(it, (list, tuple)) and len(it) >= 2:
            name = os.path.basename(str(it[0]))
            weight = it[1]
            out.append(
                {
                    "path": name,
                    "weight": round(float(weight), 3),
                    "pan": 0,
                    "mode": "loop",
                    "density": 0.4,
                }
            )
        elif isinstance(it, dict) and it.get("path"):
            out.append(
                {
                    "path": os.path.basename(str(it["path"])),
                    "weight": round(float(it.get("weight", 0.5)), 3),
                    "pan": float(it.get("pan", 0)),
                    "mode": it.get("mode", "loop"),
                    "density": float(it.get("density", 0.4)),
                }
            )
    return out


def _list_good_recipes(user, limit=20, handler=None):
    """把 AI 配声里收藏过的配方列出来，供"我的"页展示。
    每条带一个稳定 key（内容哈希），用于删除。"""
    store = _good_recipes_store(user, handler)
    obj = store.read("good_recipes.json")
    recipes = obj.get("recipes", []) if isinstance(obj, dict) else []
    if not isinstance(recipes, list):
        return []
    out = []
    for idx, r in enumerate(recipes[-limit:]):
        if not isinstance(r, dict):
            continue
        items = _normalize_good_items(r.get("items"))
        if not items:
            continue
        say = str(r.get("say") or "").strip()
        key_src = (
            say + "|" + ",".join(i["path"] + ":" + str(i["weight"]) for i in items)
        )
        key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:12]
        out.append(
            {
                "key": key,
                "title": say[:36] or "AI 配的一段夜色",
                "say": say,
                "scene": r.get("scene") or "",
                "items": items,
            }
        )
    # 最近收藏的排前面
    out.reverse()
    return out


def _extract_track_names(items):
    names = []
    if not isinstance(items, list):
        return names
    for it in items:
        if isinstance(it, (list, tuple)) and len(it) >= 2:
            p, w = it[0], it[1]
            try:
                if float(w) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            bn = os.path.basename(str(p or "").strip())
            if bn:
                names.append(bn)
        elif isinstance(it, dict):
            p = it.get("path") or it.get("rel") or ""
            try:
                if float(it.get("weight", 1.0)) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            bn = os.path.basename(str(p).strip())
            if bn:
                names.append(bn)
    return names


def _get_user_agent_context(user, handler=None):
    # 为多轮 Agent 提取耳朵档案、口味统计、满意配方与历史避雷（均带 .json 后缀）
    store = _recipe_store(user, handler)
    ep = store.read("ear_profile.json")
    pref = store.read("preferences.json")
    bad = store.read("bad_cases.json")
    good = store.read("good_recipes.json")

    ctx = {}
    if isinstance(ep, dict) and ep.get("archetype_id"):
        ctx["ear_profile"] = {
            "archetype_name": ep.get("archetype_name", ""),
            "tagline": ep.get("tagline", ""),
            "scores": ep.get("scores", {}),
            "intent": ep.get("intent", {}),
        }
    if (
        isinstance(pref, dict)
        and isinstance(pref.get("counts"), dict)
        and pref["counts"]
    ):
        ctx["preferences"] = pref["counts"]
    if isinstance(bad, dict) and isinstance(bad.get("cases"), list) and bad["cases"]:
        ctx["bad_feedbacks"] = [
            str(c.get("feedback") or "")
            for c in bad["cases"][-5:]
            if isinstance(c, dict) and c.get("feedback")
        ]
        avoid_tracks = []
        seen_avoid = set()
        for c in bad["cases"][-10:]:
            if not isinstance(c, dict):
                continue
            for fn in _extract_track_names(c.get("items")):
                if fn not in seen_avoid:
                    seen_avoid.add(fn)
                    avoid_tracks.append(fn)
        if avoid_tracks:
            ctx["avoid_tracks"] = avoid_tracks[:12]
    if (
        isinstance(good, dict)
        and isinstance(good.get("recipes"), list)
        and good["recipes"]
    ):
        good_list = []
        for r in good["recipes"][-3:]:
            if not isinstance(r, dict):
                continue
            good_list.append(
                {
                    "say": str(r.get("say") or "")[:60],
                    "scene": str(r.get("scene") or ""),
                    "tracks": _extract_track_names(r.get("items")),
                }
            )
        if good_list:
            ctx["good_recipes"] = good_list
    return ctx


def _clamp(val, lo, hi):
    return max(lo, min(hi, val))


def _normalize_track_spec(raw):
    # 兼容旧格式 (rel, weight) 与新格式字典 {"rel", "weight", "pan", "mode", "density"}
    if isinstance(raw, (list, tuple)):
        rel = str(raw[0])
        try:
            w = float(raw[1])
        except (TypeError, ValueError):
            w = 0.0
        return {
            "rel": rel,
            "weight": max(0.0, w),
            "pan": 0.0,
            "mode": "loop",
            "density": 0.4,
        }
    if isinstance(raw, dict):
        rel = str(raw.get("rel") or raw.get("path") or "")
        try:
            w = float(raw.get("weight", 0.0))
        except (TypeError, ValueError):
            w = 0.0
        try:
            pan = float(raw.get("pan", 0.0))
        except (TypeError, ValueError):
            pan = 0.0
        mode = "intermittent" if raw.get("mode") == "intermittent" else "loop"
        try:
            density = float(raw.get("density", 0.4))
        except (TypeError, ValueError):
            density = 0.4
        return {
            "rel": rel,
            "weight": max(0.0, w),
            "pan": _clamp(pan, -1.0, 1.0),
            "mode": mode,
            "density": _clamp(density, 0.1, 1.0),
        }
    return {"rel": "", "weight": 0.0, "pan": 0.0, "mode": "loop", "density": 0.4}


def _load_stereo_resampled(path, sr, max_seconds=None):
    import numpy as np

    data, file_sr = executor.read_audio(path, max_seconds=max_seconds)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    if file_sr != sr and len(data) > 0:
        old_len = len(data)
        new_len = max(1, int(old_len * sr / file_sr))
        x_old = np.linspace(0, old_len - 1, old_len)
        x_new = np.linspace(0, old_len - 1, new_len)
        left = np.interp(x_new, x_old, data[:, 0])
        right = np.interp(x_new, x_old, data[:, 1])
        data = np.stack([left, right], axis=1).astype("float32")
    return data


def _calc_active_rms_gain(seg, sr=44100):
    # 按 0.25s 分块测有效 RMS，忽略近静音块，对齐到柔和睡前基准 (-32 dBFS / 0.025) 并保护峰值不削波
    import numpy as np

    if len(seg) == 0:
        return 1.0
    block = max(1, int(sr * 0.25))
    usable = (len(seg) // block) * block
    if usable >= block:
        blocks = seg[:usable].reshape(-1, block, 2)
        rms_vals = np.sqrt(np.mean(blocks**2, axis=(1, 2)))
    else:
        rms_vals = np.array([float(np.sqrt(np.mean(seg**2)))], dtype="float32")
    active = rms_vals[rms_vals >= 0.0002]
    if len(active) == 0:
        active_rms = float(np.sqrt(np.mean(seg**2)))
    else:
        active_rms = float(np.median(active))
    if active_rms <= 1e-6:
        return 1.0
    gain = _clamp(0.025 / active_rms, 0.20, 20.0)
    peak = float(np.max(np.abs(seg)))
    if peak > 1e-6 and peak * gain > 0.85:
        gain = max(0.20, 0.85 / peak)
    return gain


def _render_intermittent_track(path, frames, sr, density):
    # 在总时长内生成确定性的自然偶发事件窗口（2.0s 淡入 + 2.5s 淡出，零音色篡改）
    import numpy as np

    need_sec = max(float(frames) / float(sr) + 15.0, 90.0)
    data = _load_stereo_resampled(path, sr, max_seconds=need_sec)
    out = np.zeros((frames, 2), dtype="float32")
    if len(data) == 0 or frames <= 0:
        return out

    bucket_len = max(1, int(sr * 2.0))
    n_buckets = max(1, len(data) // bucket_len)
    bucket_rms = []
    for idx in range(n_buckets):
        chunk = data[idx * bucket_len : (idx + 1) * bucket_len]
        bucket_rms.append(float(np.sqrt(np.mean(chunk**2))))
    med_rms = float(np.median(bucket_rms)) if bucket_rms else 0.0
    active_starts = [
        i * bucket_len
        for i, r in enumerate(bucket_rms)
        if r >= max(0.002, med_rms * 0.65)
    ]
    if not active_starts:
        active_starts = [0]

    d = _clamp(density, 0.1, 1.0)
    seed_src = f"{os.path.basename(path)}:{d:.2f}"
    seed = int(hashlib.md5(seed_src.encode("utf-8")).hexdigest()[:8], 16)
    rng = random.Random(seed)

    # 稀疏(0.1~0.2): 16~28s; 适中(0.5): 7~14s; 频繁(0.9~1.0): 2~6s
    if d <= 0.5:
        u = _clamp((0.5 - d) / 0.4, 0.0, 1.0)
        min_gap_s = 7.0 + u * 9.0
        max_gap_s = 14.0 + u * 14.0
    else:
        u = _clamp((d - 0.5) / 0.4, 0.0, 1.0)
        min_gap_s = 7.0 - u * 5.0
        max_gap_s = 14.0 - u * 8.0

    pos = int(sr * rng.uniform(0.5, 1.4))
    while pos < frames:
        win_frames = int(sr * rng.uniform(6.0, 10.0))
        if len(data) < win_frames:
            win_frames = len(data)
        actual_len = min(win_frames, frames - pos)
        if actual_len <= int(sr * 0.5):
            break

        src_start = rng.choice(active_starts)
        if src_start + actual_len <= len(data):
            seg = data[src_start : src_start + actual_len].copy()
        else:
            part1 = data[src_start:]
            need = actual_len - len(part1)
            part2 = data[:need]
            seg = np.concatenate([part1, part2], axis=0).copy()

        fi = min(int(sr * 2.0), actual_len // 3)
        fo = min(int(sr * 2.5), actual_len // 3)
        if fi > 0:
            t_in = np.linspace(0.0, np.pi, fi, dtype="float32")[:, None]
            seg[:fi] *= 0.5 * (1.0 - np.cos(t_in))
        if fo > 0:
            t_out = np.linspace(0.0, np.pi, fo, dtype="float32")[:, None]
            seg[-fo:] *= 0.5 * (1.0 + np.cos(t_out))

        out[pos : pos + actual_len] += seg
        gap_frames = int(sr * rng.uniform(min_gap_s, max_gap_s))
        pos += actual_len + gap_frames

    cal_gain = _calc_active_rms_gain(data, sr)
    return out * cal_gain


def render_core(items, seconds, apply_fades=True, seamless_loop=False):
    # 按配比、恒定响度对齐与声像拼一段成品，零音质处理
    with _audio_work_slot():
        import numpy as np

        t0 = time.monotonic()
        sr = 44100
        frames = max(1, int(round(sr * float(seconds))))
        xfade = min(int(sr * 1.5), frames // 6) if seamless_loop else 0
        render_frames = frames + xfade
        mix = np.zeros((render_frames, 2), dtype="float32")
        active_count = sum(
            1
            for raw in items
            if _normalize_track_spec(raw)["rel"] and _normalize_track_spec(raw)["weight"] > 0
        )
        for raw in items:
            spec = _normalize_track_spec(raw)
            rel = spec["rel"]
            w = spec["weight"]
            if not rel or w <= 0:
                continue
            path = os.path.join(BASE, rel)
            if not os.path.exists(path):
                continue
            if spec["mode"] == "intermittent" and active_count > 1:
                seg = _render_intermittent_track(path, render_frames, sr, spec["density"])
            else:
                seg = executor.load_loop(path, render_frames, sr)
                cal_gain = _calc_active_rms_gain(seg, sr)
                seg = seg * cal_gain

            pan = spec["pan"]
            if abs(pan) > 1e-4:
                theta = (pan + 1.0) * np.pi / 4.0
                left_gain = float(np.cos(theta) * np.sqrt(2.0))
                right_gain = float(np.sin(theta) * np.sqrt(2.0))
                seg = seg.copy()
                seg[:, 0] *= left_gain
                seg[:, 1] *= right_gain

            mix += seg * w

        # 用多渲染出来的 xfade 尾段与头段做等功率余弦闭合，去掉首尾归零淡入淡出，使 <audio loop> 彻底无缝
        if seamless_loop and xfade > 64 and len(mix) >= frames + xfade:
            theta = np.linspace(0.0, np.pi * 0.5, xfade, dtype="float32")[:, None]
            tail = mix[frames:frames + xfade].copy()
            head = mix[:xfade].copy()
            mix = mix[:frames].copy()
            mix[:xfade] = head * np.sin(theta) + tail * np.cos(theta)
        else:
            mix = mix[:frames]

        mix_rms = float(np.sqrt(np.mean(mix**2))) if len(mix) > 0 else 0.0
        if mix_rms > 1e-6:
            mix_gain = _clamp(0.025 / mix_rms, 0.25, 4.0)
            mix_peak = float(np.max(np.abs(mix)))
            if mix_peak > 1e-6 and mix_peak * mix_gain > 0.85:
                mix_gain = max(0.20, 0.85 / mix_peak)
            mix = mix * mix_gain

        peak = float(np.max(np.abs(mix))) if len(mix) > 0 else 0.0
        if peak > 0.95:
            mix = mix * (0.95 / peak)
        if apply_fades and not seamless_loop:
            fi = min(int(sr * 0.5), frames // 2)
            if fi > 0:
                mix[:fi] *= np.linspace(0, 1, fi, dtype="float32")[:, None]
                mix[-fi:] *= np.linspace(1, 0, fi, dtype="float32")[:, None]
        _record_perf("audio_render", (time.monotonic() - t0) * 1000.0)
        return mix, sr


def render(items, seconds):
    return render_core(items, seconds, apply_fades=False, seamless_loop=True)


def _normalize_timeline_segments(raw_segments):
    """把已保存的 segments 规范化为带白名单 rel 路径、时长秒数与转场设置的时间线列表。"""
    norm = []
    for seg in (raw_segments or [])[:8]:
        if not isinstance(seg, dict):
            continue
        raw_trs = seg.get("tracks")
        if raw_trs is None:
            raw_trs = seg.get("items", [])
        mapped = map_client_tracks(raw_trs)
        if not mapped:
            continue
        try:
            mins = max(1, min(30, int(round(float(seg.get("minutes", 3))))))
        except (TypeError, ValueError):
            mins = 3
        trans = str(seg.get("transition") or "crossfade").strip()
        if trans not in ("crossfade", "dip", "cut"):
            trans = "crossfade"
        try:
            fade_sec = round(max(0.5, min(12.0, float(seg.get("fadeSec", 4)))), 1)
        except (TypeError, ValueError):
            fade_sec = 4.0
        norm.append(
            {
                "name": str(seg.get("name") or "夜息段落").strip()[:24] or "夜息段落",
                "minutes": mins,
                "duration_sec": float(mins * 60),
                "transition": trans,
                "fade_sec": fade_sec,
                "tracks": mapped,
            }
        )
    return norm


def _tracks_contain_premium(tracks):
    for t in tracks or []:
        rel = t.get("rel") if isinstance(t, dict) else ""
        if not rel and isinstance(t, dict):
            rel = find_relpath(t.get("path", ""))
        if not rel or sound_catalog.tier_of(rel) != "free":
            return True
    return False


def _segments_contain_premium(segments):
    for seg in segments or []:
        if _tracks_contain_premium(seg.get("tracks") or []):
            return True
    return False


def render_timeline_excerpt(raw_segments, start_sec=0.0, seconds=20, sr=44100):
    """按拼接作品的真实时间线与转场设置渲染指定区间 [start_sec, start_sec + seconds)。"""
    with _audio_work_slot():
        import numpy as np

        t0 = time.monotonic()
        segs = _normalize_timeline_segments(raw_segments)
        out_frames = max(1, int(round(sr * max(1.0, float(seconds)))))
        if not segs:
            return np.zeros((out_frames, 2), dtype="float32"), sr

        if len(segs) == 1:
            return render_core(segs[0]["tracks"], seconds, apply_fades=True)

        total_sec = sum(s["duration_sec"] for s in segs)
        if total_sec <= 0:
            return np.zeros((out_frames, 2), dtype="float32"), sr

        win_start = float(start_sec) % total_sec
        win_dur = max(1.0, float(seconds))
        win_end = win_start + win_dur

        # 展开循环时间线到覆盖 [win_start, win_end] 以及邻近转场边界
        max_half_fade = 6.5
        spans = []
        cycle = 0
        cursor = 0.0
        while cursor < win_end + max_half_fade and cycle < 20:
            for idx, seg in enumerate(segs):
                dur = seg["duration_sec"]
                s0 = cursor
                s1 = cursor + dur
                spans.append((s0, s1, seg, idx))
                cursor = s1
                if cursor >= win_end + max_half_fade:
                    break
            cycle += 1

        # 对相邻 span 计算交界半宽（由后一段的 transition/fade_sec 决定）
        boundaries = []
        for k in range(len(spans) - 1):
            prev_s0, prev_s1, prev_seg, _ = spans[k]
            next_s0, next_s1, next_seg, _ = spans[k + 1]
            trans = next_seg["transition"]
            raw_fade = 0.15 if trans == "cut" else next_seg["fade_sec"]
            fade_sec = min(raw_fade, prev_seg["duration_sec"] * 0.45, next_seg["duration_sec"] * 0.45)
            boundaries.append((prev_s1, trans, max(0.05, fade_sec)))

        out = np.zeros((out_frames, 2), dtype="float32")
        for k, (s0, s1, seg, _) in enumerate(spans):
            in_half = boundaries[k - 1][2] * 0.5 if k > 0 else 0.0
            out_half = boundaries[k][2] * 0.5 if k < len(boundaries) else 0.0
            eff_start = s0 - in_half
            eff_end = s1 + out_half
            ov_start = max(win_start, eff_start)
            ov_end = min(win_end, eff_end)
            if ov_end <= ov_start + 1e-4:
                continue

            slice_dur = ov_end - ov_start
            seg_audio, _ = render_core(seg["tracks"], slice_dur, apply_fades=False)
            n = len(seg_audio)
            dst0 = max(0, int(round((ov_start - win_start) * sr)))
            n = min(n, out_frames - dst0)
            if n <= 0:
                continue
            seg_audio = seg_audio[:n].copy()

            # 入场包络（受前一个边界影响）
            if k > 0:
                b_t, b_trans, b_fade = boundaries[k - 1]
                fade_s = b_t - b_fade * 0.5
                fade_e = b_t + b_fade * 0.5
                if ov_start < fade_e and ov_end > fade_s:
                    t_grid = ov_start + np.arange(n, dtype="float32") / float(sr)
                    if b_trans == "dip":
                        # dip：前半段旧声淡出，后半段新声从 b_t 开始淡入
                        u = np.clip((t_grid - b_t) / max(0.05, b_fade * 0.5), 0.0, 1.0)
                        env = np.sin(u * (np.pi * 0.5))
                    else:
                        u = np.clip((t_grid - fade_s) / max(0.05, b_fade), 0.0, 1.0)
                        env = np.sin(u * (np.pi * 0.5))
                    seg_audio *= env[:, None]

            # 出场包络（受后一个边界影响）
            if k < len(boundaries):
                b_t, b_trans, b_fade = boundaries[k]
                fade_s = b_t - b_fade * 0.5
                fade_e = b_t + b_fade * 0.5
                if ov_start < fade_e and ov_end > fade_s:
                    t_grid = ov_start + np.arange(n, dtype="float32") / float(sr)
                    if b_trans == "dip":
                        u = np.clip((t_grid - fade_s) / max(0.05, b_fade * 0.5), 0.0, 1.0)
                        env = np.cos(u * (np.pi * 0.5))
                    else:
                        u = np.clip((t_grid - fade_s) / max(0.05, b_fade), 0.0, 1.0)
                        env = np.cos(u * (np.pi * 0.5))
                    seg_audio *= env[:, None]

            out[dst0 : dst0 + n] += seg_audio

        peak = float(np.max(np.abs(out))) if len(out) > 0 else 0.0
        if peak > 0.95:
            out = out * (0.95 / peak)
        fi = min(int(sr * 0.25), out_frames // 4)
        if fi > 0:
            out[:fi] *= np.linspace(0, 1, fi, dtype="float32")[:, None]
            out[-fi:] *= np.linspace(1, 0, fi, dtype="float32")[:, None]
        _record_perf("audio_render", (time.monotonic() - t0) * 1000.0)
        return out, sr


def find_relpath(name):
    # 给一个文件名，在已验收素材目录（sound_catalog / product_assets / scene_assets）找到它的相对路径（防路径穿越）
    clean = os.path.basename(str(name or "").strip())
    if not clean or clean != str(name or "").strip():
        return ""
    meta = sound_catalog.BY_FILENAME.get(clean)
    if meta:
        return meta["rel_path"]
    for scene in executor.LIBRARY:
        for rel, w in executor.LIBRARY[scene]:
            if os.path.basename(rel) == clean:
                return rel
    if clean.lower().endswith(".mp3"):
        for folder in ("product_assets", "scene_assets"):
            candidate = os.path.join(BASE, folder, clean)
            if os.path.isfile(candidate):
                return folder + "/" + clean
    return ""


# ---- 稳定播放：按配方内容落盘，URL 不随别的试听改变，供跨页面/场景卡使用 ----
PLAY_DIR = os.path.join(OUT_DIR, "play")
PUBLISHED_AUDIO_DIR = os.path.join(OUT_DIR, "published")
PLAY_SECONDS = 60  # 场景卡/播放页用 60 秒循环基底，前端 loop 播放
PLAY_CACHE_MAX_FILES = 200
PLAY_CACHE_MAX_BYTES = 250 * 1024 * 1024
PLAY_CACHE_MAX_AGE = 7 * 86400

# ---- 网页轻量循环缓存：大素材自动裁剪到 60s 轻量 MP3 供 DIY 公网秒开，不碰原母带 ----
WEB_ASSET_DIR = os.path.join(OUT_DIR, "web_assets")
WEB_ASSET_THRESHOLD = 1400 * 1024
WEB_ASSET_SECONDS = 60
PREVIEW_ASSET_SECONDS = 15.0
WEB_ASSET_CACHE_MAX_FILES = 80
WEB_ASSET_CACHE_MAX_BYTES = 120 * 1024 * 1024
WEB_ASSET_CACHE_MAX_AGE = 30 * 86400

# 并发控制：重音频解码/混音/编码使用按 key 的 single-flight 锁 + 可重入有界并发槽，避免阻塞普通接口或嵌套死锁
_KEY_LOCKS_GUARD = threading.Lock()
_PLAY_KEY_LOCKS = {}
_WEB_ASSET_KEY_LOCKS = {}
_PREVIEW_ASSET_KEY_LOCKS = {}
AUDIO_WORK_SEMAPHORE = threading.BoundedSemaphore(max(2, min(4, os.cpu_count() or 2)))
_AUDIO_WORK_TLS = threading.local()

# 商用导出支持 1~30 分钟（60~1800s），采用「≤300s 无缝母带 + 分块循环流式写出 WAV」避免 OOM 与临时盘爆满。
# 仅锁「渲染+写临时文件」阶段串行执行；流式发回客户端期间不占锁。
COMMERCIAL_MIN_SECONDS = 60
COMMERCIAL_MAX_SECONDS = 1800
COMMERCIAL_LOOP_BASE_SECONDS = 300
_EXPORT_RENDER_SEMAPHORE = threading.BoundedSemaphore(1)
EXPORT_ACQUIRE_TIMEOUT = 3.0


def _pick_seamless_base_seconds(target_seconds):
    """为目标导出时长挑选可整除的无缝循环母带秒数（≤300s），保证 1~30 分钟任意整分钟无接缝重复。"""
    target = max(1, int(round(float(target_seconds))))
    if target <= COMMERCIAL_LOOP_BASE_SECONDS:
        return target
    for k in range(2, 31):
        if target % k == 0 and (target // k) <= COMMERCIAL_LOOP_BASE_SECONDS:
            return target // k
    return COMMERCIAL_LOOP_BASE_SECONDS


def _parse_pcm_wav_layout(path):
    """解析 PCM WAV 块布局，返回 (channels, sr, bits_per_sample, block_align, data_offset, data_bytes)；非标准 PCM 返回 None。"""
    try:
        file_size = os.path.getsize(path)
        if file_size < 44:
            return None
        with open(path, "rb") as fp:
            header = fp.read(12)
            if len(header) != 12 or header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
                return None
            audio_format = None
            channels = sr = bits_per_sample = block_align = 0
            data_offset = data_bytes = None
            pos = 12
            while pos + 8 <= file_size:
                fp.seek(pos)
                chunk_hdr = fp.read(8)
                if len(chunk_hdr) != 8:
                    break
                chunk_id, chunk_size = struct.unpack("<4sI", chunk_hdr)
                payload_pos = pos + 8
                if chunk_id == b"fmt " and chunk_size >= 16 and payload_pos + 16 <= file_size:
                    fmt_raw = fp.read(16)
                    audio_format, channels, sr, _byte_rate, block_align, bits_per_sample = struct.unpack(
                        "<HHIIHH", fmt_raw
                    )
                elif chunk_id == b"data":
                    data_offset = payload_pos
                    data_bytes = min(chunk_size, max(0, file_size - payload_pos))
                    break
                pos = payload_pos + chunk_size + (chunk_size & 1)
            if (
                audio_format != 1
                or channels <= 0
                or sr <= 0
                or bits_per_sample <= 0
                or block_align <= 0
                or data_offset is None
                or not data_bytes
                or data_bytes % block_align != 0
            ):
                return None
            return (channels, sr, bits_per_sample, block_align, data_offset, data_bytes)
    except (OSError, struct.error):
        return None


def _build_pcm_wav_header(channels, sr, bits_per_sample, data_bytes):
    """构造标准 44 字节 RIFF/WAVE PCM 头。"""
    block_align = channels * (bits_per_sample // 8)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sr,
        sr * block_align,
        block_align,
        bits_per_sample,
        b"data",
        data_bytes,
    )


@contextlib.contextmanager
def _audio_work_slot():
    """可重入的音频重负载并发槽，防止嵌套调用（如 play_excerpt_file -> play_file -> render）死锁。"""
    depth = getattr(_AUDIO_WORK_TLS, "depth", 0)
    if depth > 0:
        _AUDIO_WORK_TLS.depth = depth + 1
        try:
            yield
        finally:
            _AUDIO_WORK_TLS.depth = depth
        return
    AUDIO_WORK_SEMAPHORE.acquire()
    _AUDIO_WORK_TLS.depth = 1
    try:
        yield
    finally:
        _AUDIO_WORK_TLS.depth = 0
        AUDIO_WORK_SEMAPHORE.release()


def _render_wav_to_tempfile(items, seconds):
    """串行渲染 WAV（长时长自动取可整除无缝母带 ≤300s）到临时文件并释放内存；繁忙超时返回 None。"""
    acquired = _EXPORT_RENDER_SEMAPHORE.acquire(timeout=EXPORT_ACQUIRE_TIMEOUT)
    if not acquired:
        return None
    tmp_path = None
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        render_sec = _pick_seamless_base_seconds(seconds)
        mix, sr = render(items, render_sec)
        fd, tmp_path = tempfile.mkstemp(dir=OUT_DIR, prefix=".export_", suffix=".wav")
        with os.fdopen(fd, "wb") as wav_fp:
            executor.write_wav(wav_fp, mix, sr)
        del mix
        return tmp_path
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    finally:
        _EXPORT_RENDER_SEMAPHORE.release()


def _stream_temp_wav_and_delete(handler, tmp_path, filename, cert_id, target_seconds=None):
    """分块流式发送临时 WAV 文件（支持把无缝母带按目标时长零拷贝循环扩展），结束后删除临时文件。"""
    try:
        layout = _parse_pcm_wav_layout(tmp_path) if target_seconds is not None else None
        if layout is not None:
            channels, sr, bits_per_sample, block_align, data_offset, base_data_bytes = layout
            target_data_bytes = int(round(sr * float(target_seconds))) * block_align
            if target_data_bytes > base_data_bytes:
                total = 44 + target_data_bytes
                handler.send_response(200)
                handler.send_header("Content-Type", "audio/wav")
                handler.send_cors_headers()
                handler.send_header("Access-Control-Expose-Headers", "X-Yexi-Cert-Id")
                handler.send_header("X-Yexi-Cert-Id", cert_id)
                handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                handler.send_header("Content-Length", str(total))
                handler.end_headers()
                with open(tmp_path, "rb") as src:
                    try:
                        handler.wfile.write(
                            _build_pcm_wav_header(channels, sr, bits_per_sample, target_data_bytes)
                        )
                        remaining = target_data_bytes
                        chunk_size = 256 * 1024
                        while remaining > 0:
                            src.seek(data_offset)
                            to_copy_cycle = min(remaining, base_data_bytes)
                            while to_copy_cycle > 0:
                                buf = src.read(min(chunk_size, to_copy_cycle))
                                if not buf:
                                    return
                                handler.wfile.write(buf)
                                n = len(buf)
                                to_copy_cycle -= n
                                remaining -= n
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                return

        total = os.path.getsize(tmp_path)
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/wav")
        handler.send_cors_headers()
        handler.send_header("Access-Control-Expose-Headers", "X-Yexi-Cert-Id")
        handler.send_header("X-Yexi-Cert-Id", cert_id)
        handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        handler.send_header("Content-Length", str(total))
        handler.end_headers()
        with open(tmp_path, "rb") as src:
            try:
                shutil.copyfileobj(src, handler.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _get_key_lock(lock_map, key):
    with _KEY_LOCKS_GUARD:
        lk = lock_map.get(key)
        if lk is None:
            lk = threading.Lock()
            lock_map[key] = lk
            if len(lock_map) > 512:
                # 清理空闲锁，防止长期运行字典膨胀
                for old_k in list(lock_map.keys())[:128]:
                    if not lock_map[old_k].locked():
                        lock_map.pop(old_k, None)
        return lk


def _prune_dir_cache(directory, max_files=200, max_bytes=250 * 1024 * 1024, max_age_sec=7 * 86400):
    """统一目录缓存清理：跳过正在传输的文件，先删孤儿临时文件与过期文件，再按 LRU(mtime) 控容量。"""
    if not os.path.isdir(directory):
        return {"removed": 0, "kept": 0, "bytes": 0}
    now = time.time()
    removed = 0
    entries = []
    total_size = 0
    try:
        for fn in os.listdir(directory):
            fp = os.path.join(directory, fn)
            if not os.path.isfile(fp):
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if fn.startswith(".") or fn.endswith(".tmp"):
                if now - st.st_mtime > 600:
                    try:
                        os.remove(fp)
                        removed += 1
                    except OSError:
                        pass
                continue
            if not fn.lower().endswith((".mp3", ".wav")):
                continue
            if max_age_sec > 0 and (now - st.st_mtime) > max_age_sec and not _is_active_stream(fp):
                try:
                    os.remove(fp)
                    removed += 1
                    continue
                except OSError:
                    pass
            entries.append((st.st_mtime, st.st_size, fp))
            total_size += st.st_size

        if len(entries) > max_files or total_size > max_bytes:
            entries.sort(key=lambda x: x[0])
            count = len(entries)
            for _, sz, fp in entries:
                if count <= max_files and total_size <= max_bytes:
                    break
                if _is_active_stream(fp):
                    continue
                try:
                    os.remove(fp)
                    count -= 1
                    total_size -= sz
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return {"removed": removed, "kept": max(0, len(entries) - removed), "bytes": total_size}


def _prune_play_cache(max_files=PLAY_CACHE_MAX_FILES, max_bytes=PLAY_CACHE_MAX_BYTES, max_age_sec=PLAY_CACHE_MAX_AGE):
    return _prune_dir_cache(PLAY_DIR, max_files=max_files, max_bytes=max_bytes, max_age_sec=max_age_sec)


def _prune_web_asset_cache(max_files=WEB_ASSET_CACHE_MAX_FILES, max_bytes=WEB_ASSET_CACHE_MAX_BYTES, max_age_sec=WEB_ASSET_CACHE_MAX_AGE):
    return _prune_dir_cache(WEB_ASSET_DIR, max_files=max_files, max_bytes=max_bytes, max_age_sec=max_age_sec)


def _touch_cache_file(fpath):
    try:
        os.utime(fpath, None)
    except OSError:
        pass


def _web_asset_cache_path(rel, st):
    digest = hashlib.md5(
        f"w1|{rel}|{int(st.st_mtime)}|{st.st_size}".encode("utf-8")
    ).hexdigest()[:16]
    return os.path.join(WEB_ASSET_DIR, digest + ".mp3")


def _get_web_asset_path(rel, orig_path):
    try:
        st = os.stat(orig_path)
    except OSError:
        return orig_path
    if st.st_size <= WEB_ASSET_THRESHOLD:
        return orig_path
    cached = _web_asset_cache_path(rel, st)
    if os.path.isfile(cached) and os.path.getsize(cached) > 0:
        _touch_cache_file(cached)
        return cached
    key_lock = _get_key_lock(_WEB_ASSET_KEY_LOCKS, cached)
    with key_lock:
        if os.path.isfile(cached) and os.path.getsize(cached) > 0:
            _touch_cache_file(cached)
            return cached
        os.makedirs(WEB_ASSET_DIR, exist_ok=True)
        tmp = os.path.join(WEB_ASSET_DIR, f".{os.path.basename(cached)}.{secrets.token_hex(4)}.tmp")
        try:
            with _audio_work_slot():
                import numpy as np

                # 只解码前 60 秒，避免冷缓存时把 10 分钟完整母带读进内存
                data, sr = executor.read_audio(orig_path, max_seconds=WEB_ASSET_SECONDS)
                max_frames = int(sr * WEB_ASSET_SECONDS)
                seg = data[:max_frames].copy() if len(data) > max_frames else data.copy()
                fi = min(int(sr * 0.15), len(seg) // 4)
                if fi > 0:
                    seg[:fi] *= np.linspace(0.0, 1.0, fi, dtype="float32")[:, None]
                    seg[-fi:] *= np.linspace(1.0, 0.0, fi, dtype="float32")[:, None]
                fmt = executor.write_mp3(tmp, seg, sr)
            if fmt == "mp3" and os.path.isfile(tmp) and os.path.getsize(tmp) < int(st.st_size * 0.85):
                os.replace(tmp, cached)
                _prune_web_asset_cache()
                return cached
        except Exception:
            pass
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return orig_path


def _preview_asset_cache_path(rel, st, ext=".mp3"):
    digest = hashlib.md5(
        f"p15|{rel}|{int(st.st_mtime)}|{st.st_size}".encode("utf-8")
    ).hexdigest()[:16]
    return os.path.join(WEB_ASSET_DIR, f"p15_{digest}{ext}")


def _get_preview_asset_path(rel, orig_path, max_seconds=PREVIEW_ASSET_SECONDS):
    """生成并缓存 <= max_seconds 秒的柔和淡入淡出试听片段（fail-closed：失败返回 None，绝不泄露完整母带）。"""
    try:
        st = os.stat(orig_path)
    except OSError:
        return None
    if st.st_size <= 0:
        return None

    cached_mp3 = _preview_asset_cache_path(rel, st, ".mp3")
    cached_wav = _preview_asset_cache_path(rel, st, ".wav")
    for cand in (cached_mp3, cached_wav):
        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
            _touch_cache_file(cand)
            return cand

    key_lock = _get_key_lock(_PREVIEW_ASSET_KEY_LOCKS, cached_mp3)
    with key_lock:
        for cand in (cached_mp3, cached_wav):
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                _touch_cache_file(cand)
                return cand
        os.makedirs(WEB_ASSET_DIR, exist_ok=True)
        tmp = os.path.join(
            WEB_ASSET_DIR,
            f".p15_{os.path.basename(cached_mp3)}.{secrets.token_hex(4)}.tmp",
        )
        try:
            with _audio_work_slot():
                import numpy as np

                data, sr = executor.read_audio(orig_path, max_seconds=max_seconds)
                if data is None or sr is None or int(sr) <= 0 or len(data) <= 0:
                    return None
                sr = int(sr)
                max_frames = max(1, int(round(sr * float(max_seconds))))
                seg = np.asarray(data[:max_frames], dtype="float32").copy()
                n = len(seg)
                if n <= 0:
                    return None
                fi = min(int(sr * 0.15), n // 4)
                fo = min(int(sr * 1.2), max(1, n // 4))
                if seg.ndim == 2:
                    if fi > 0:
                        seg[:fi] *= np.linspace(0.0, 1.0, fi, dtype="float32")[:, None]
                    if fo > 0:
                        seg[-fo:] *= np.linspace(1.0, 0.0, fo, dtype="float32")[:, None]
                else:
                    if fi > 0:
                        seg[:fi] *= np.linspace(0.0, 1.0, fi, dtype="float32")
                    if fo > 0:
                        seg[-fo:] *= np.linspace(1.0, 0.0, fo, dtype="float32")
                fmt = executor.write_mp3(tmp, seg, sr)
            if fmt == "mp3" and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, cached_mp3)
                _prune_web_asset_cache()
                return cached_mp3
            if fmt == "wav" and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, cached_wav)
                _prune_web_asset_cache()
                return cached_wav
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return None


def _find_cached_play(stem):
    for ext in (".mp3", ".wav"):
        cand_name = stem + ext
        cand_path = os.path.join(PLAY_DIR, cand_name)
        if os.path.isfile(cand_path) and os.path.getsize(cand_path) > 0:
            _touch_cache_file(cand_path)
            return cand_name, cand_path
    return None


def _items_cache_key(items, seconds):
    parts = []
    for raw in items:
        spec = _normalize_track_spec(raw)
        base = os.path.basename(spec["rel"])
        if (
            spec["mode"] == "loop"
            and abs(spec["pan"]) < 1e-4
            and abs(spec["density"] - 0.4) < 1e-4
        ):
            parts.append("%s:%.3f" % (base, spec["weight"]))
        else:
            parts.append(
                "%s:%.3f:%.2f:%s:%.2f"
                % (base, spec["weight"], spec["pan"], spec["mode"], spec["density"])
            )
    key = f"v4|{int(seconds)}|" + "|".join(parts)
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:16]


def play_file(items, seconds=PLAY_SECONDS, prefix="pub_"):
    # 配方按内容取哈希做文件名：同样的配比复用同一个文件（优先输出 MP3，体积小 90%）
    os.makedirs(PLAY_DIR, exist_ok=True)
    digest = _items_cache_key(items, seconds)
    stem = f"{prefix}{digest}"

    cached = _find_cached_play(stem)
    if cached:
        return cached

    key_lock = _get_key_lock(_PLAY_KEY_LOCKS, stem)
    with key_lock:
        cached = _find_cached_play(stem)
        if cached:
            return cached
        with _audio_work_slot():
            mix, sr = render(items, seconds)
            tmp_path = os.path.join(PLAY_DIR, f".{stem}.{secrets.token_hex(4)}.tmp")
            try:
                fmt = executor.write_mp3(tmp_path, mix, sr)
                name = f"{stem}.{fmt}"
                path = os.path.join(PLAY_DIR, name)
                os.replace(tmp_path, path)
                _prune_play_cache()
                return name, path
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise


def _segments_cache_key(segments, start_sec, seconds):
    norm = _normalize_timeline_segments(segments)
    payload = [
        {
            "m": s["minutes"],
            "t": s["transition"],
            "f": s["fade_sec"],
            "tr": [
                [os.path.basename(x["rel"]), round(x["weight"], 3), round(x["pan"], 2), x["mode"], round(x["density"], 2)]
                for x in s["tracks"]
            ],
        }
        for s in norm
    ]
    raw = f"seg1|{round(float(start_sec), 2)}|{int(seconds)}|" + json.dumps(payload, separators=(",", ":"))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def play_segments_file(segments, start_sec=0.0, seconds=PLAY_SECONDS, prefix="pub_"):
    os.makedirs(PLAY_DIR, exist_ok=True)
    digest = _segments_cache_key(segments, start_sec, seconds)
    stem = f"{prefix}{digest}"
    cached = _find_cached_play(stem)
    if cached:
        return cached

    key_lock = _get_key_lock(_PLAY_KEY_LOCKS, stem)
    with key_lock:
        cached = _find_cached_play(stem)
        if cached:
            return cached
        with _audio_work_slot():
            mix, sr = render_timeline_excerpt(segments, start_sec=start_sec, seconds=seconds)
            tmp_path = os.path.join(PLAY_DIR, f".{stem}.{secrets.token_hex(4)}.tmp")
            try:
                fmt = executor.write_mp3(tmp_path, mix, sr)
                name = f"{stem}.{fmt}"
                path = os.path.join(PLAY_DIR, name)
                os.replace(tmp_path, path)
                _prune_play_cache()
                return name, path
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise


def extract_excerpt_from_base(items, seconds=20, start_sec=0.0, prefix="pub_"):
    """先生成或复用 60 秒循环底层，再从中截取对应片段，确保广场试听与循环底层听感一致。"""
    import numpy as np

    dur = max(1, min(PLAY_SECONDS, int(seconds)))
    base_name, base_path = play_file(items, PLAY_SECONDS, prefix=prefix)
    start_s = max(0.0, float(start_sec)) % float(PLAY_SECONDS)
    if start_s + dur > PLAY_SECONDS:
        start_s = max(0.0, float(PLAY_SECONDS - dur))

    data, sr = executor.read_audio(base_path, max_seconds=start_s + dur + 0.25)
    start_f = max(0, min(len(data), int(round(start_s * sr))))
    want_f = max(1, int(round(dur * sr)))
    seg = data[start_f : start_f + want_f].copy()
    if len(seg) < want_f:
        seg = np.pad(seg, ((0, want_f - len(seg)), (0, 0)), mode="constant")
    fi = min(int(sr * 0.15), len(seg) // 4)
    if fi > 0:
        seg[:fi] *= np.linspace(0.0, 1.0, fi, dtype="float32")[:, None]
        seg[-fi:] *= np.linspace(1.0, 0.0, fi, dtype="float32")[:, None]
    return seg, sr


def play_excerpt_file(items, seconds=20, start_sec=0.0, prefix="pub_"):
    os.makedirs(PLAY_DIR, exist_ok=True)
    digest = hashlib.md5(
        f"ex1|{round(float(start_sec), 2)}|{int(seconds)}|{_items_cache_key(items, PLAY_SECONDS)}".encode("utf-8")
    ).hexdigest()[:16]
    stem = f"{prefix}{digest}"
    cached = _find_cached_play(stem)
    if cached:
        return cached
    key_lock = _get_key_lock(_PLAY_KEY_LOCKS, stem)
    with key_lock:
        cached = _find_cached_play(stem)
        if cached:
            return cached
        with _audio_work_slot():
            mix, sr = extract_excerpt_from_base(items, seconds=seconds, start_sec=start_sec, prefix=prefix)
            tmp_path = os.path.join(PLAY_DIR, f".{stem}.{secrets.token_hex(4)}.tmp")
            try:
                fmt = executor.write_mp3(tmp_path, mix, sr)
                name = f"{stem}.{fmt}"
                path = os.path.join(PLAY_DIR, name)
                os.replace(tmp_path, path)
                _prune_play_cache()
                return name, path
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise


def map_client_items(raw_items):
    # 把前端传入的 [{path, weight}] 映射回白名单相对路径
    if not isinstance(raw_items, list):
        return []
    mapped = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        rel = find_relpath(os.path.basename(str(it.get("path", ""))))
        try:
            w = float(it.get("weight", 0))
        except (TypeError, ValueError):
            w = 0.0
        if rel and w > 0:
            mapped.append((rel, w))
    return mapped


def _contains_local_track(raw_items, raw_segments=None):
    """检测请求体中是否夹带仅限本机收听的 local_* 音频标识（纵深防御）。"""
    if isinstance(raw_items, list):
        for it in raw_items:
            if isinstance(it, dict):
                base = os.path.basename(str(it.get("path", "") or "")).lower()
                if base.startswith("local_"):
                    return True
    if isinstance(raw_segments, list):
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            seg_tracks = seg.get("tracks")
            if seg_tracks is None:
                seg_tracks = seg.get("items")
            if _contains_local_track(seg_tracks):
                return True
    return False


_LOCAL_TRACK_FORBIDDEN_MSG = "包含本机私密声音，仅限本机收听，不能上传、分享或服务端导出"


def map_client_tracks(raw_items, allowed=None):
    # 把前端传入的声轨列表（含 weight / pan / mode / density）映射并校验到白名单
    # allowed 不是 None 时，越权的素材直接丢掉（免费用户拿不到付费层）
    if not isinstance(raw_items, list):
        return []
    mapped = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        rel = find_relpath(os.path.basename(str(it.get("path", ""))))
        if not rel:
            continue
        if allowed is not None and rel not in allowed:
            continue
        spec = _normalize_track_spec(
            {
                "rel": rel,
                "weight": it.get("weight", 0),
                "pan": it.get("pan", 0.0),
                "mode": it.get("mode", "loop"),
                "density": it.get("density", 0.4),
            }
        )
        if spec["weight"] > 0:
            mapped.append(spec)
    return mapped


def _clean_segments(raw_segments):
    """校验时间线拼接的段落列表（最多 8 段，含转场方式/时长与白名单声轨）。"""
    clean_segments = []
    if not isinstance(raw_segments, list):
        return clean_segments
    for seg in raw_segments[:8]:
        if not isinstance(seg, dict):
            continue
        seg_raw_tracks = seg.get("tracks")
        if seg_raw_tracks is None:
            seg_raw_tracks = seg.get("items", [])
        seg_tracks = map_client_tracks(seg_raw_tracks)
        if not seg_tracks:
            continue
        seg_trans = str(seg.get("transition") or "crossfade").strip()
        if seg_trans not in ("crossfade", "dip", "cut"):
            seg_trans = "crossfade"
        try:
            seg_mins = max(1, min(30, int(round(float(seg.get("minutes", 3))))))
        except (TypeError, ValueError):
            seg_mins = 3
        try:
            seg_fade = round(max(0.5, min(12.0, float(seg.get("fadeSec", 4)))), 1)
        except (TypeError, ValueError):
            seg_fade = 4.0
        seg_name = str(seg.get("name") or "夜息段落").strip()[:24] or "夜息段落"
        clean_segments.append(
            {
                "id": str(seg.get("id") or "").strip()[:32] or secrets.token_hex(4),
                "name": seg_name,
                "minutes": seg_mins,
                "transition": seg_trans,
                "fadeSec": seg_fade,
                "tracks": [
                    {
                        "path": os.path.basename(t["rel"]),
                        "weight": round(t["weight"], 3),
                        "pan": round(t["pan"], 3),
                        "mode": t["mode"],
                        "density": round(t["density"], 3),
                    }
                    for t in seg_tracks
                ],
            }
        )
    return clean_segments


def _client_id(handler):
    if not handler:
        return ""
    cid = (handler.headers.get("X-Yexi-Client") or "").strip()
    if cid and re.match(r"^[A-Za-z0-9_-]{4,40}$", cid):
        return cid
    return ""


def _recipe_store(user, handler=None):
    if user:
        return memory.DbStore(user["id"])
    cid = _client_id(handler)
    return memory.FileStore(namespace=cid) if cid else memory.FileStore()


ALLOWED_EVAL_TAGS = ("steady", "warm", "crisp", "deep", "borrow")


def _read_community_votes():
    data = memory.FileStore().read("community_votes.json")
    if isinstance(data, dict) and isinstance(data.get("votes"), dict):
        return data["votes"]
    return {}


def _write_community_votes(votes):
    memory.FileStore().write("community_votes.json", {"votes": votes})


def _read_community_posts():
    data = memory.FileStore().read("community_posts.json")
    if isinstance(data, dict) and isinstance(data.get("posts"), list):
        return [p for p in data["posts"] if isinstance(p, dict)]
    return []


def _write_community_posts(posts):
    memory.FileStore().write("community_posts.json", {"posts": posts[:100]})


def _public_post(post):
    out = dict(post)
    out.pop("delete_token", None)
    out.pop("user_id", None)
    return out


_BUILTIN_RECIPES = {
    "r1": {
        "title": "窗边夜雨",
        "author": "夜息",
        "items": [
            {
                "path": "母带_城市夜雨_CC0.mp3",
                "weight": 0.6,
                "pan": 0.0,
                "mode": "loop",
                "density": 0.4,
            },
            {
                "path": "柔和雨.hq.mp3",
                "weight": 0.4,
                "pan": -0.2,
                "mode": "loop",
                "density": 0.4,
            },
        ],
    },
    "r2": {
        "title": "柔雨微风",
        "author": "夜息",
        "items": [
            {
                "path": "柔和雨.hq.mp3",
                "weight": 0.7,
                "pan": -0.2,
                "mode": "loop",
                "density": 0.4,
            },
            {
                "path": "夜风.hq.mp3",
                "weight": 0.3,
                "pan": 0.25,
                "mode": "loop",
                "density": 0.4,
            },
        ],
    },
    "r3": {
        "title": "远海放空",
        "author": "夜息",
        "items": [
            {
                "path": "海浪_远海.hq.mp3",
                "weight": 0.7,
                "pan": 0.0,
                "mode": "loop",
                "density": 0.4,
            },
            {
                "path": "夜风.hq.mp3",
                "weight": 0.3,
                "pan": -0.22,
                "mode": "loop",
                "density": 0.4,
            },
        ],
    },
    "r4": {
        "title": "夏夜虫鸣",
        "author": "夜息",
        "items": [
            {
                "path": "虫鸣.hq.mp3",
                "weight": 0.5,
                "pan": -0.4,
                "mode": "intermittent",
                "density": 0.55,
            },
            {
                "path": "夜风.hq.mp3",
                "weight": 0.5,
                "pan": 0.35,
                "mode": "loop",
                "density": 0.4,
            },
        ],
    },
    "r5": {
        "title": "山涧溪流",
        "author": "夜息",
        "items": [
            {
                "path": "溪流.hq.mp3",
                "weight": 0.8,
                "pan": -0.16,
                "mode": "loop",
                "density": 0.4,
            },
            {
                "path": "雨中低鸣.hq.mp3",
                "weight": 0.2,
                "pan": 0.16,
                "mode": "loop",
                "density": 0.4,
            },
        ],
    },
    "r6": {
        "title": "雨夜远雷",
        "author": "夜息",
        "items": [
            {
                "path": "母带_城市夜雨_CC0.mp3",
                "weight": 0.7,
                "pan": 0.0,
                "mode": "loop",
                "density": 0.4,
            },
            {
                "path": "远雷.hq.mp3",
                "weight": 0.35,
                "pan": 0.48,
                "mode": "intermittent",
                "density": 0.3,
            },
        ],
    },
}


def _builtin_recipe_items(rid):
    entry = _BUILTIN_RECIPES.get(str(rid or "").strip())
    return entry["items"] if entry else None


def _track_label(path_key):
    base = os.path.basename(str(path_key or ""))
    meta = sound_catalog.BY_FILENAME.get(base)
    if meta and meta.get("name"):
        return meta["name"]
    return os.path.splitext(base)[0]


def _voter_key(handler, user):
    if user and user.get("id"):
        return "u:" + str(user["id"])
    raw = (handler.headers.get("X-Yexi-Client", "") or "").strip()
    if raw and re.match(r"^[A-Za-z0-9_-]{1,40}$", raw):
        return "c:" + raw
    return None


# 免费用户每天能生成几次。付费体验包额外叠加次数；时长/商用包不限次。
FREE_DAILY_GENERATE = 2
FREE_DAILY_IP_LIMIT = int(os.environ.get("YEXI_FREE_IP_LIMIT", str(FREE_DAILY_GENERATE)))
INITIAL_LINEAGE_EDITS = 3
REFILL_LINEAGE_EDITS = 2
_NOWPAY_LOCK = threading.Lock()
_NOWPAY_INFLIGHT = {}
_NOWPAY_COMM_INFLIGHT = {}

NOWPAY_FULL_PRODUCTS = (
    "sleep_week", "sleep_month", "sleep_year", "sleep_lifetime",
    "pro_month", "pro_year", "day3", "month", "commercial",
)
NOWPAY_COMMERCIAL_UNLIMITED_PRODUCTS = ("pro_month", "pro_year", "commercial")
NOWPAY_COMMERCIAL_QUOTA_PRODUCTS = ("pro_once", "pro_pack10")


def _nowpay_products_info():
    """给前端看即刻收商品是否可用 + 真实价格（从支付宝 charge.query 读）。
    价格以支付宝后台为准，改完后台前端自动跟上，不用改代码。
    charge.query 失败时降级到 pay.py 里的本地价格，不让页面空白。"""
    products = nowpay.products_config()
    if not products:
        return {"enabled": False, "products": []}
    out = []
    for name, info in products.items():
        price_text = ""
        try:
            q = nowpay.charge_query(name)
            if str(q.get("capability_status", "")) == "ENABLED":
                # 档位列表里取第一个的价格；字段名按官方文档 charging_options
                opts = q.get("charging_options") or []
                if isinstance(opts, list) and opts:
                    # 实测线上返回：{"price": "0.99", "quota_amount": 3, ...}
                    # price 是「元」的字符串，不是分！直接用，不要再除以 100。
                    def _price_of(o):
                        v = (o or {}).get("price")
                        if v is None or v == "":
                            return ""
                        return "%.2f" % float(v)

                    target_sku = str((info or {}).get("sku_id") or "").strip()
                    matched_opt = None
                    if target_sku:
                        for o in opts:
                            if str((o or {}).get("sku_id") or "").strip() == target_sku:
                                matched_opt = o
                                break
                    price_text = _price_of(matched_opt or opts[0])
                    # 记下完整档位，将来多档位直接用
                    price_map = []
                    for o in opts:
                        p = _price_of(o)
                        if p:
                            price_map.append({
                                "sku_id": (o or {}).get("sku_id", ""),
                                "price": p,
                                "price_cents": int(round(float(p) * 100)),
                                "quota_amount": (o or {}).get("quota_amount", 0),
                            })
                    out.append({
                        "id": name,
                        "product_id": (info or {}).get("out_product_id", ""),
                        "sku_id": (info or {}).get("sku_id", ""),
                        "price": price_text,
                        "options": price_map,
                    })
                    continue
        except Exception as e:
            print("[nowpay] 查商品价格失败：" + str(e)[:100], flush=True)
        out.append(
            {
                "id": name,
                "product_id": (info or {}).get("out_product_id", ""),
                "sku_id": (info or {}).get("sku_id", ""),
                "price": price_text,
                "options": [],
            }
        )
    return {"enabled": True, "products": out}


def _nowpay_quota(buyer_id):
    """查即刻收的次数余额。没配商品或没启用就返回不可用，不报错给用户。"""
    if not nowpay.ENABLED:
        return {"available": False, "remaining": 0}
    try:
        r = nowpay.quota_query(buyer_id, "trial3")
    except Exception as e:
        print("[nowpay] 查余额失败：" + str(e), flush=True)
        return {"available": False, "remaining": 0, "error": str(e)}
    if str(r.get("code", "")) != "10000":
        return {"available": False, "remaining": 0}
    return {
        "available": True,
        "total": int(r.get("total", 0) or 0),
        "used": int(r.get("used", 0) or 0),
        "remaining": int(r.get("remaining", 0) or 0),
    }


def _nowpay_consult_any(buyer_id, product_keys, details=None):
    """按产品列表查询即刻收权益（purchase_consult），按 out_product_id 去重减少远程调用。"""
    if not nowpay.ENABLED or not buyer_id:
        return False
    products = nowpay.products_config()
    if not products:
        return False
    seen_pids = set()
    for pk in product_keys:
        info = products.get(pk)
        if not info:
            continue
        out_pid = str(info.get("out_product_id") or "").strip()
        if not out_pid or out_pid in seen_pids:
            continue
        seen_pids.add(out_pid)
        try:
            r = nowpay.purchase_consult(buyer_id, pk)
            if str((r or {}).get("decision", "")).upper() == "ALLOW":
                if details is not None:
                    details["plan"] = pk
                return True
        except Exception as e:
            print("[nowpay] 查权益失败(" + pk + ")：" + str(e)[:120], flush=True)
    return False


def _nowpay_commercial_quota(buyer_id):
    """汇总即刻收商用按次导出包（pro_once / pro_pack10）余额，按 out_product_id 去重。"""
    if not nowpay.ENABLED or not buyer_id:
        return {"available": False, "remaining": 0, "product_key": ""}
    products = nowpay.products_config()
    if not products:
        return {"available": False, "remaining": 0, "product_key": ""}
    seen_pids = set()
    any_ok = False
    total_rem = 0
    first_pk = ""
    for pk in NOWPAY_COMMERCIAL_QUOTA_PRODUCTS:
        info = products.get(pk)
        if not info:
            continue
        out_pid = str(info.get("out_product_id") or "").strip()
        if not out_pid or out_pid in seen_pids:
            continue
        seen_pids.add(out_pid)
        try:
            r = nowpay.quota_query(buyer_id, pk)
            if str((r or {}).get("code", "")) == "10000":
                any_ok = True
                rem = max(0, int(r.get("remaining", 0) or 0))
                total_rem += rem
                if rem > 0 and not first_pk:
                    first_pk = pk
        except Exception as e:
            print("[nowpay] 查商用次数余额失败(" + pk + ")：" + str(e)[:120], flush=True)
    return {"available": any_ok, "remaining": total_rem, "product_key": first_pk}


def _free_quota_keys(handler, user=None):
    """收集当前请求的免费额度维度键与每日上限（账号 + 设备ID + 来源IP）。"""
    keys = []
    limits = {}
    if user and user.get("id"):
        uk = "u:" + str(user["id"])
        keys.append(uk)
        limits[uk] = FREE_DAILY_GENERATE
    cid = _client_id(handler)
    if cid:
        ck = "c:" + cid
        keys.append(ck)
        limits[ck] = FREE_DAILY_GENERATE
    ip = rate_limit.client_ip(handler)
    if ip and ip != "unknown":
        ik = "ip:" + ip
        keys.append(ik)
        limits[ik] = FREE_DAILY_IP_LIMIT
    if not keys:
        keys = ["ip:unknown"]
        limits["ip:unknown"] = FREE_DAILY_GENERATE
    return keys, limits


def _get_quota_status(handler, user=None):
    """统一读取当前用户/游客的真实可生成次数与全库解锁状态（单一真相源）。"""
    if user is None:
        user = current_user(handler)
    ent = auth_db.list_entitlements(user["id"]) if user else {}
    unlimited = bool(ent.get("full") and ent["full"].get("active"))
    local_lib = ent.get("full_library") or {}
    local_lib_active = bool(local_lib.get("active"))
    gen_q = ent.get("gen_quota") or {}
    local_paid = int(gen_q.get("quota") or 0) if gen_q.get("active") else 0

    membership = {}
    np_raw = 0
    np_avail = 0
    np_window_active = False
    np_expire_at = 0
    buyer = str(user["id"]) if user else ""
    if buyer and nowpay.ENABLED and nowpay.products_config():
        if "trial3" in nowpay.products_config():
            info = _nowpay_quota(buyer)
            if info.get("available"):
                np_raw = max(0, int(info.get("remaining", 0) or 0))
            if np_raw > 0:
                pay_window.mark_and_check(buyer)
            np_window_active = pay_window.is_active(buyer)
            np_expire_at = pay_window.expire_at_of(buyer) if np_window_active else 0
            with _NOWPAY_LOCK:
                np_avail = max(0, np_raw - _NOWPAY_INFLIGHT.get(buyer, 0))
        if not unlimited and _nowpay_consult_any(buyer, NOWPAY_FULL_PRODUCTS, membership):
            unlimited = True

    paid_left = local_paid + np_avail
    unlocked = bool(unlimited or local_lib_active or np_window_active)

    exp_candidates = []
    if unlimited:
        exp_candidates.append(float((ent.get("full") or {}).get("expire_at") or 0))
    if local_lib_active:
        exp_candidates.append(float(local_lib.get("expire_at") or 0))
    if np_window_active and np_expire_at:
        exp_candidates.append(float(np_expire_at))
    if any(x == 0 for x in exp_candidates):
        catalog_expire_at = 0
    elif exp_candidates:
        catalog_expire_at = max(exp_candidates)
    else:
        catalog_expire_at = 0

    keys, limits = _free_quota_keys(handler, user)
    free_snap = auth_db.peek_free_quota(keys, limits)
    free_left = int(free_snap.get("left", 0))
    free_used = max(0, FREE_DAILY_GENERATE - free_left)
    total_left = -1 if unlimited else (free_left + paid_left)

    mode = "unlimited" if unlimited else ("paid" if paid_left > 0 else "free")
    return {
        "logged_in": user is not None,
        "free_used": free_used,
        "free_limit": FREE_DAILY_GENERATE,
        "free_left": free_left,
        "paid_left": paid_left,
        "local_paid_left": local_paid,
        "nowpay_left": np_avail,
        "total_left": total_left,
        "unlimited": unlimited,
        "unlocked": unlocked,
        "catalog_expire_at": catalog_expire_at,
        "catalog_lifetime": membership.get("plan") == "sleep_lifetime",
        "mode": mode,
        # 兼容字段
        "used": free_used,
        "limit": FREE_DAILY_GENERATE,
        "left": total_left,
    }


def _reserve_generation_quota(handler):
    """按严格顺序原子预占 1 次生成机会：无限包 → 今日免费 → 本地付费 → 即刻收付费。"""
    user = current_user(handler)
    status = _get_quota_status(handler, user=user)
    if status["unlimited"]:
        return True, {
            "source": "unlimited",
            "unlocked": True,
            "settled": False,
        }, status

    # 1. 先扣今日免费额度（账号+设备+IP 同步扣）
    keys, limits = _free_quota_keys(handler, user)
    ok_free, _ = auth_db.reserve_free_quota(keys, limits)
    if ok_free:
        new_status = _get_quota_status(handler, user=user)
        return True, {
            "source": "free",
            "free_keys": keys,
            "unlocked": new_status["unlocked"],
            "settled": False,
        }, new_status

    # 2. 再扣本地已购计次权益（gen_quota）
    if user and auth_db.consume_entitlement(user["id"], "gen_quota", 1):
        new_status = _get_quota_status(handler, user=user)
        return True, {
            "source": "local_paid",
            "user_id": user["id"],
            "unlocked": new_status["unlocked"],
            "settled": False,
        }, new_status

    # 3. 再扣即刻收支付宝托管次数（即使 3 天全库体验期已过，剩余次数依然可用免费素材库）
    if user and nowpay.ENABLED and nowpay.products_config():
        buyer = str(user["id"])
        with _NOWPAY_LOCK:
            info = _nowpay_quota(buyer)
            raw_rem = int(info.get("remaining", 0) or 0) if info.get("available") else 0
            inflight = _NOWPAY_INFLIGHT.get(buyer, 0)
            if raw_rem - inflight >= 1:
                _NOWPAY_INFLIGHT[buyer] = inflight + 1
                reserved_np = True
            else:
                reserved_np = False
        if reserved_np:
            np_win = pay_window.mark_and_check(buyer)
            new_status = _get_quota_status(handler, user=user)
            return True, {
                "source": "nowpay",
                "buyer": buyer,
                "req_no": nowpay.new_consume_request_no(),
                "unlocked": bool(np_win or new_status["unlocked"]),
                "settled": False,
            }, new_status

    return False, None, status


def _refund_generation_quota(resv):
    """幂等退还预占次数（追问/拦截/渲染报错/未提交退出时调用）。"""
    if not resv or resv.get("settled"):
        return
    resv["settled"] = True
    src = resv.get("source")
    if src == "free":
        auth_db.refund_free_quota(resv.get("free_keys") or [])
    elif src == "lineage_edit":
        auth_db.refund_lineage_edit(resv.get("lineage_id"), 1)
    elif src == "local_paid":
        auth_db.refund_entitlement(resv.get("user_id"), "gen_quota", 1)
    elif src == "nowpay":
        buyer = resv.get("buyer")
        if buyer:
            with _NOWPAY_LOCK:
                cur = _NOWPAY_INFLIGHT.get(buyer, 0)
                if cur <= 1:
                    _NOWPAY_INFLIGHT.pop(buyer, None)
                else:
                    _NOWPAY_INFLIGHT[buyer] = cur - 1


def _commit_generation_quota(resv):
    """确认消费本次预占；NowPay 模式下实际调用 quota_verify 并在异常时按原单号复查。"""
    if not resv:
        return False, "quota"
    if resv.get("settled"):
        return True, ""
    resv["settled"] = True
    src = resv.get("source")
    if src in ("unlimited", "free", "local_paid", "lineage_edit"):
        return True, ""
    if src == "nowpay":
        buyer = resv.get("buyer", "")
        req_no = resv.get("req_no", "")
        try:
            r = nowpay.quota_verify(buyer, "trial3", 1, "生成一次助眠音频", out_request_no=req_no)
            if str((r or {}).get("code", "")) == "10000":
                return True, ""
            print("[nowpay] 核销拒绝：" + str((r or {}).get("sub_msg") or (r or {}).get("msg") or (r or {}).get("code")), flush=True)
            return False, "quota"
        except Exception as e:
            print("[nowpay] 核销异常，尝试同单号复查：" + str(e)[:120], flush=True)
            try:
                rr = nowpay.quota_refresh(buyer, "trial3", req_no)
                status_val = str(
                    (rr or {}).get("consume_status")
                    or (rr or {}).get("verify_status")
                    or (rr or {}).get("status")
                    or ""
                ).upper()
                if str((rr or {}).get("code", "")) == "10000" and any(
                    tok in status_val for tok in ("SUCCESS", "VERIFIED", "CONSUMED", "DONE")
                ):
                    return True, ""
            except Exception as e2:
                print("[nowpay] 复查也失败：" + str(e2)[:120], flush=True)
            return False, "transient"
        finally:
            with _NOWPAY_LOCK:
                cur = _NOWPAY_INFLIGHT.get(buyer, 0)
                if cur <= 1:
                    _NOWPAY_INFLIGHT.pop(buyer, None)
                else:
                    _NOWPAY_INFLIGHT[buyer] = cur - 1
    return True, ""


def _quota_exhausted(emit_fn, quota):
    emit_fn(
        {
            "ok": False,
            "action": "quota",
            "error": "免费和已购生成次数都用完了",
            "reply": "今天的免费次数和已购次数都用完了。明天还有 2 次免费，或者补充体验次数包继续。",
            "need_pay": True,
            "product_id": "trial3",
            "quota": quota,
            "products": pay.public_products(),
        },
        402,
    )


def _downgrade_tracks(tracks, intent, allowed):
    # 免费用户：配方里只要混进了付费素材，就整条退到该场景的免费默认组合。
    # 这样不会出现「三层被删成一层」的奇怪声音。
    if not tracks:
        return tracks
    if all(t["rel"] in allowed for t in tracks):
        return tracks
    picked = executor.pick(intent, allowed)
    if not picked:
        return tracks
    total = sum(w for _, w in picked) or 1.0
    out = []
    for rel, w in picked:
        out.append(_normalize_track_spec({"rel": rel, "weight": w / total}))
    return out


def _format_public_post(
    post,
    viewer_user,
    voter_votes,
    fork_counts,
    vote_counts,
    force_unlock=False,
    profiles=None,
):
    pid = post["id"]
    is_mine = bool(
        viewer_user and post.get("user_id") and viewer_user["id"] == post.get("user_id")
    )
    starred_by_me = (pid, "borrow") in voter_votes
    policy = post.get("remix_policy") or "star_to_fork"
    if policy not in auth_db.VALID_REMIX_POLICIES:
        policy = "star_to_fork"
    unlocked = bool(
        force_unlock
        or is_mine
        or policy == "open"
        or (policy == "star_to_fork" and starred_by_me)
    )
    items_raw = post.get("items") or []
    lead_path = os.path.basename(items_raw[0].get("path", "")) if items_raw else ""
    lead_meta = sound_catalog.BY_FILENAME.get(lead_path) if lead_path else None
    raw_counts = vote_counts.get(pid) or {}
    counts = {
        k: max(0, int(raw_counts.get(k, 0) or 0)) for k in auth_db.ALLOWED_VOTE_TAGS
    }

    # 作者头像：有 user_id 且能查到 profile 就用预设头像，否则前端退回首字
    author_profile = None
    if profiles and post.get("user_id") in profiles:
        ap = profiles[post.get("user_id")]
        author_profile = {
            "display_name": ap.get("display_name") or "",
            "avatar_glyph": int(ap.get("avatar_glyph") or 0),
            "avatar_tone": int(ap.get("avatar_tone") or 0),
        }

    segs = post.get("segments") if isinstance(post.get("segments"), list) else []
    out = {
        "id": pid,
        "title": post.get("title") or "我的夜息声景",
        "author": post.get("author") or "深夜旅人",
        "author_profile": author_profile,
        "group": post.get("group") or "自然",
        "story": post.get("story") or "",
        "remix_of": post.get("remix_of"),
        "remix_policy": policy,
        "parent_post_id": post.get("parent_post_id") or "",
        "root_post_id": post.get("root_post_id") or "",
        # 「改了什么」里带着每层的名字和新旧比例，没解锁就不给
        "diff_summary": (post.get("diff_summary") or []) if unlocked else [],
        "version": int(post.get("version") or 1),
        "created_at": post.get("created_at") or 0,
        "fork_count": int(fork_counts.get(pid, 0)),
        "counts": counts,
        "is_mine": is_mine,
        "starred_by_me": starred_by_me,
        "unlocked": unlocked,
        "track_count": len(items_raw),
        "segment_count": len(segs),
        # 配比没解锁时，连"打底的是哪段素材"也不给，只给封面图和主色（够渲染卡片）
        "lead_path": lead_path if unlocked else "",
        "cover_img": (lead_meta or {}).get("img") or "",
        "cover_accent": (lead_meta or {}).get("accent") or "",
        "items": items_raw if unlocked else [],
        "segments": segs if unlocked else [],
        "items_locked": not unlocked,
    }
    return out


def _ensure_community_db():
    auth_db.init_db()
    auth_db.migrate_legacy_community(_read_community_posts(), _read_community_votes())


_ensure_community_db()


def _infer_post_group(tracks):
    if not tracks:
        return "自然"
    lead = max(tracks, key=lambda t: t.get("weight", 0))
    name = os.path.basename(lead.get("rel", ""))
    meta = sound_catalog.BY_FILENAME.get(name)
    if meta:
        grp = meta.get("group", "自然")
        if grp in ("雨声", "海浪", "炉火", "ASMR", "自然"):
            return grp
        return "自然"
    return "雨声" if "雨" in name else "自然"


# 按用户/客户端隔离的会话与临时音频缓存，防止并发串台
_STATE_LOCK = threading.Lock()
_SESSIONS = {}
_AUDIO_CACHE = {}

# ===== 后台生成任务（页面跳转后生成继续跑，回来按 taskId 取结果）=====
# 服务器只有 1.6GB 内存，单次生成峰值约 500MB，同时最多跑 2 个才安全。
TASK_MAX_CONCURRENT = 2
TASK_MAX_PENDING = 10  # 运行中 + 排队中上限，防止突发请求无限堆积线程
TASK_TTL = 3600  # 任务结果保留 1 小时
_task_lock = threading.Lock()
_tasks = {}                  # taskId -> {state, result, error, ts, owner}
_task_slots = threading.BoundedSemaphore(TASK_MAX_CONCURRENT)


def _new_task(owner):
    with _task_lock:
        # 顺手清理过期任务，防止字典无限涨
        now = time.time()
        for k in list(_tasks.keys()):
            if now - _tasks[k].get("ts", 0) > TASK_TTL:
                _tasks.pop(k, None)
        active = sum(
            1 for t in _tasks.values() if t.get("state") in ("queued", "running")
        )
        if active >= TASK_MAX_PENDING:
            return None
        tid = secrets.token_hex(12)
        _tasks[tid] = {"state": "queued", "result": None, "error": "", "ts": now, "owner": owner}
    return tid


def _set_task(tid, **kw):
    with _task_lock:
        if tid in _tasks:
            _tasks[tid].update(kw)
            _tasks[tid]["ts"] = time.time()


def _get_task(tid):
    with _task_lock:
        t = _tasks.get(tid)
        return dict(t) if t else None


class _CaptureHandler:
    """假 handler：只保留 agent_chat 逻辑需要的 headers / client_address，
    把 send_json 的输出捕获进任务结果，而不是写回已经关闭的连接。"""
    def __init__(self, real_handler):
        self.headers = real_handler.headers
        self.client_address = real_handler.client_address
        self.captured = []

    def send_json(self, obj, code=200, _alert=True, extra_headers=None):
        self.captured.append((obj, code))


def _run_task(tid, data, capture):
    """后台线程入口：复用与同步接口完全相同的生成逻辑。"""
    got_slot = False
    try:
        _task_slots.acquire()
        got_slot = True
        _set_task(tid, state="running")
        run_agent_chat(capture, data, capture.send_json)
        if capture.captured:
            obj, code = capture.captured[-1]
            if code >= 400 or obj.get("error") or obj.get("ok") is False:
                _set_task(tid, state="failed", result=obj, error=str(obj.get("error") or obj.get("message") or "生成失败"))
            else:
                _set_task(tid, state="done", result=obj)
        else:
            _set_task(tid, state="failed", error="生成没有返回结果")
    except Exception as ex:
        traceback.print_exc()
        alerts.record_server_error("/api/agent_chat_task", 500, str(ex)[:300])
        _set_task(tid, state="failed", error=str(ex)[:300])
    finally:
        if got_slot:
            _task_slots.release()


def _session_key(handler, user=None):
    if user:
        return f"u:{user['id']}"
    cid = _client_id(handler)
    if cid:
        return f"c:{cid}"
    return f"ip:{rate_limit.client_ip(handler)}"


def _get_session(handler, user=None):
    skey = _session_key(handler, user)
    with _STATE_LOCK:
        cur = _SESSIONS.get(skey)
        if not cur:
            return {"intent": None, "items": [], "say": "", "last_audio_id": "", "preview_audio_id": ""}
        return dict(cur)


def _set_session(handler, user=None, **kwargs):
    skey = _session_key(handler, user)
    with _STATE_LOCK:
        cur = _SESSIONS.setdefault(
            skey,
            {"intent": None, "items": [], "say": "", "last_audio_id": "", "preview_audio_id": ""},
        )
        cur.update(kwargs)
        cur["ts"] = time.time()
        if len(_SESSIONS) > 500:
            oldest = sorted(_SESSIONS.items(), key=lambda kv: kv[1].get("ts", 0))[:100]
            for k, _ in oldest:
                _SESSIONS.pop(k, None)


TEMP_AUDIO_TTL = 1200
TEMP_AUDIO_MAX_BYTES = 60 * 1024 * 1024
TEMP_AUDIO_MAX_ITEMS = 20


def _prune_temp_audio_locked(now=None):
    if now is None:
        now = time.time()
    for k in list(_AUDIO_CACHE.keys()):
        if now - _AUDIO_CACHE[k][2] > TEMP_AUDIO_TTL:
            _AUDIO_CACHE.pop(k, None)
    total_bytes = sum(entry[4] for entry in _AUDIO_CACHE.values())
    if len(_AUDIO_CACHE) > TEMP_AUDIO_MAX_ITEMS or total_bytes > TEMP_AUDIO_MAX_BYTES:
        ordered = sorted(_AUDIO_CACHE.items(), key=lambda kv: kv[1][2])
        for k, entry in ordered:
            if len(_AUDIO_CACHE) <= TEMP_AUDIO_MAX_ITEMS and total_bytes <= TEMP_AUDIO_MAX_BYTES:
                break
            _AUDIO_CACHE.pop(k, None)
            total_bytes -= entry[4]


def _put_temp_audio(mix, sr, owner_key=""):
    aid = secrets.token_hex(8)
    nbytes = int(getattr(mix, "nbytes", 0) or 0)
    now = time.time()
    with _STATE_LOCK:
        _AUDIO_CACHE[aid] = (mix, sr, now, str(owner_key or ""), nbytes)
        _prune_temp_audio_locked(now)
    return aid


def _get_temp_audio(aid, owner_key=None):
    """返回 (status, mix, sr)，status 为 'ok' / 'missing' / 'forbidden'。"""
    if not aid:
        return "missing", None, 0
    now = time.time()
    with _STATE_LOCK:
        entry = _AUDIO_CACHE.get(aid)
        if not entry:
            return "missing", None, 0
        if now - entry[2] > TEMP_AUDIO_TTL:
            _AUDIO_CACHE.pop(aid, None)
            return "missing", None, 0
        entry_owner = entry[3]
        if entry_owner and owner_key is not None and entry_owner != str(owner_key):
            return "forbidden", None, 0
        return "ok", entry[0], entry[1]


# CORS 白名单：只有这些来源能跨域调 API。
# 正常访问走同源（前端和 API 同一个 server.py），根本不需要 CORS 头。
# 只放行本地开发的 8080 端口；线上若换域名，在这里加一条即可。
CORS_ALLOWED_ORIGINS = {
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}




def run_agent_chat(handler, data, emit):
    say = str(data.get("say") or "").strip()[:300]
    if not say:
        emit({"error": "说说你此刻想要什么声音吧"}, 400)
        return

    # 边界门禁：只让声音需求进模型，越界问题直接给固定引导，不花模型调用
    has_context = (
        bool(data.get("current_tracks"))
        or bool(data.get("history"))
        or bool(data.get("initial_prompt"))
        or bool(data.get("base_recipe"))
    )
    allowed, guard_reason = input_guard.check(say, has_context=has_context)
    if not allowed:
        print("[guard] 拦截 " + guard_reason + "：" + say[:40], flush=True)
        reply, suggestions = input_guard.refusal(guard_reason)
        emit(
            {
                "ok": False,
                "action": "blocked",
                "reply": reply,
                "suggestions": suggestions,
            }
        )
        return

    # 1 次生成送 3 次 AI 修改；3 次用完后继续改，每 1 次生成机会算 2 次修改。
    req_user = current_user(handler)
    req_cid = _client_id(handler)
    req_ip = rate_limit.client_ip(handler)
    req_lineage_id = str(data.get("lineage_id") or "").strip()[:60]
    has_current = bool(data.get("current_tracks"))

    # 在预占配额前完成底稿权限与边界复核，确保 400/403/404 绝不误扣配额、不调模型
    voter_votes = (
        auth_db.get_voter_votes(_voter_key(handler, req_user))
        if data.get("base_recipe")
        else set()
    )
    base_res = audio_remix.resolve_base_recipe(
        data.get("base_recipe"),
        data.get("current_tracks"),
        data.get("segments"),
        viewer_user=req_user,
        voter_votes=voter_votes,
        builtin_recipes=_BUILTIN_RECIPES,
        map_tracks_fn=map_client_tracks,
        contains_local_fn=_contains_local_track,
        is_first_turn=not bool(req_lineage_id),
    )
    if not base_res["ok"]:
        emit(
            {
                "ok": False,
                "action": "remix_denied",
                "error": base_res["error"],
            },
            base_res["status"],
        )
        return

    billing_mode = "new"
    active_lineage_id = ""
    free_edits_left = 0
    resv = None

    if req_lineage_id and has_current:
        edit_state, edits_after = auth_db.reserve_lineage_edit(
            req_lineage_id,
            req_user["id"] if req_user else None,
            req_cid,
            req_ip,
        )
        if edit_state == "ok":
            q_now = _get_quota_status(handler, user=req_user)
            resv = {
                "source": "lineage_edit",
                "lineage_id": req_lineage_id,
                "unlocked": q_now["unlocked"],
                "settled": False,
            }
            billing_mode = "free_edit"
            active_lineage_id = req_lineage_id
            free_edits_left = edits_after
        elif edit_state == "empty":
            ok_resv, resv, quota_snap = _reserve_generation_quota(handler)
            if not ok_resv:
                _quota_exhausted(emit, quota_snap)
                return
            billing_mode = "refill_edit"
            active_lineage_id = req_lineage_id
        else:
            # 伪造/过期/非本人 lineage_id：按全新生成扣 1 次机会
            ok_resv, resv, quota_snap = _reserve_generation_quota(handler)
            if not ok_resv:
                _quota_exhausted(emit, quota_snap)
                return
            billing_mode = "new"
    else:
        ok_resv, resv, quota_snap = _reserve_generation_quota(handler)
        if not ok_resv:
            _quota_exhausted(emit, quota_snap)
            return
        billing_mode = "new"

    try:
        full_access = bool(resv.get("unlocked"))
        free_rels = None if full_access else sound_catalog.relpaths_for(False)

        try:
            seconds = max(5, min(60, int(data.get("seconds", 30) or 30)))
        except (TypeError, ValueError):
            seconds = 30

        clean_current = (
            base_res["tracks"]
            if base_res.get("tracks")
            else map_client_tracks(data.get("current_tracks") or [])
        )
        current_for_brain = audio_remix.serialize_tracks_for_brain(clean_current)

        raw_hist = data.get("history")
        clean_hist = []
        if isinstance(raw_hist, list):
            for h in raw_hist[-6:]:
                if isinstance(h, dict) and h.get("role") in ("user", "assistant"):
                    txt = str(h.get("content") or "").strip()[:300]
                    if txt:
                        clean_hist.append({"role": h["role"], "content": txt})

        initial_prompt = str(data.get("initial_prompt") or "").strip()[:300]
        try:
            qa_round = max(0, min(5, int(data.get("qa_round", 0) or 0)))
        except (TypeError, ValueError):
            qa_round = 0
        force_compose = bool(data.get("force_compose", False))

        ctx = _get_user_agent_context(req_user, handler)
        used_profile = ""
        if isinstance(ctx.get("ear_profile"), dict):
            used_profile = str(ctx["ear_profile"].get("archetype_name") or "")

        design, source = understanding_brain.design_soundscape(
            say,
            current_tracks=current_for_brain,
            history=clean_hist,
            user_context=ctx,
            qa_round=qa_round,
            force_compose=force_compose or bool(base_res.get("has_base")),
            initial_prompt=initial_prompt,
            base_recipe=base_res.get("prompt_context"),
        )

        ai_powered = source in ("Qwen3.8-Flash", "本地模型")

        if design.get("action") == "ask":
            _refund_generation_quota(resv)
            ask_quota = _get_quota_status(handler, user=req_user)
            emit(
                {
                    "ok": True,
                    "action": "ask",
                    "source": source,
                    "ai_powered": ai_powered,
                    "reply": design.get("reply", ""),
                    "question": design.get("question", ""),
                    "options": design.get("options", []),
                    "collected": design.get("collected", {}),
                    "intent": design.get("intent", {}),
                    "reasoning": design.get("reasoning", []),
                    "tracks": [],
                    "used_profile": used_profile,
                    "quota": ask_quota,
                }
            )
            return

        role_notes = {}
        for raw_t in design.get("tracks") or []:
            if isinstance(raw_t, dict) and raw_t.get("path"):
                role_notes[os.path.basename(str(raw_t["path"]))] = str(
                    raw_t.get("role_note") or ""
                )

        mapped_tracks = map_client_tracks(design.get("tracks") or [])
        if not mapped_tracks:
            fallback_rel = find_relpath("母带_城市夜雨_CC0.mp3")
            if fallback_rel:
                mapped_tracks = [
                    _normalize_track_spec({"rel": fallback_rel, "weight": 0.72})
                ]
        catalog_downgraded = False
        reply_text = design["reply"]
        if free_rels is not None:
            # 免费用户：把配方里越权的付费素材换掉，并给出明确替代说明。
            free_set = set(free_rels)
            if any(t["rel"] not in free_set for t in mapped_tracks):
                catalog_downgraded = True
                mapped_tracks = _downgrade_tracks(
                    mapped_tracks, design.get("intent") or {}, free_rels
                )
                actual_names = " + ".join(_track_label(t["rel"]) for t in mapped_tracks)
                reply_text = (
                    f"原配方案包含全库限定素材，本次先用免费素材（{actual_names}）为你替代；"
                    "解锁全库后 AI 可直接调用全部 41 段素材。"
                )

        mix, sr = render(mapped_tracks, seconds)
        ok_commit, commit_err = _commit_generation_quota(resv)
        if not ok_commit:
            if commit_err == "transient":
                emit(
                    {
                        "ok": False,
                        "error": "支付核销确认超时，未扣除次数，请稍后重试",
                    },
                    503,
                )
            else:
                _quota_exhausted(emit, _get_quota_status(handler, user=req_user))
            return

        if billing_mode == "new":
            active_lineage_id = auth_db.create_audio_lineage(
                req_user["id"] if req_user else None,
                req_cid,
                req_ip,
                INITIAL_LINEAGE_EDITS,
            )
            free_edits_left = INITIAL_LINEAGE_EDITS
        elif billing_mode == "refill_edit":
            free_edits_left = auth_db.refill_lineage_edits(
                active_lineage_id, REFILL_LINEAGE_EDITS - 1
            )

        aid = _put_temp_audio(mix, sr, owner_key=_session_key(handler, req_user))
        quota_info = _get_quota_status(handler, user=req_user)

        _set_session(
            handler,
            req_user,
            intent=design["intent"],
            items=[(t["rel"], t["weight"]) for t in mapped_tracks],
            say=design.get("final_prompt") or say,
            last_audio_id=aid,
        )

        resp_tracks = []
        for t in mapped_tracks:
            base = os.path.basename(t["rel"])
            resp_tracks.append(
                {
                    "path": base,
                    "weight": round(t["weight"], 2),
                    "pan": round(t["pan"], 2),
                    "mode": t["mode"],
                    "density": round(t["density"], 2),
                    "role_note": role_notes.get(base, ""),
                }
            )

        emit(
            {
                "ok": True,
                "action": "compose",
                "source": source,
                "ai_powered": ai_powered,
                "title": design["title"],
                "reply": reply_text,
                "final_prompt": design.get("final_prompt", ""),
                "collected": design.get("collected", {}),
                "intent": design["intent"],
                "reasoning": design["reasoning"],
                "tracks": resp_tracks,
                "followups": design["followups"],
                "used_profile": used_profile,
                "audio": "/api/audio?id=" + aid,
                "full_access": full_access,
                "catalog_downgraded": catalog_downgraded,
                "quota": quota_info,
                "consumed_from": resv.get("source", ""),
                "billing_mode": billing_mode,
                "lineage_id": active_lineage_id,
                "free_edits_left": free_edits_left,
                "remix_of": base_res.get("remix_of"),
            }
        )
    finally:
        if not resv.get("settled"):
            _refund_generation_quota(resv)


class Handler(BaseHTTPRequestHandler):
    # 单连接读写超时：防止弱网半开连接或扫描器永久占用工作线程
    timeout = 30

    def send_response(self, code, message=None):
        """覆盖基类：所有响应统一带安全头，一处改完全局生效。
        注意：send_response 之后、end_headers 之前是加头的正确时机。"""
        self._response_started = True
        super().send_response(code, message)
        # 阻止浏览器猜测文件类型（把 JSON 当 JS 执行这类攻击）
        self.send_header("X-Content-Type-Options", "nosniff")
        # 只允许同源 iframe（m.html 手机入口就是 iframe 套真实页面）；外部站点嵌套仍被拦
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        # 跳转时不把完整 URL 带给外部站点
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        # 限制资源加载来源。项目页面全靠内联 script/style，所以允许 unsafe-inline；
        # 外链资源为 0，其余一律只允许本站，这是当前形态能设的最严策略。
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "script-src-attr 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "connect-src 'self'; "
            "frame-ancestors 'self'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )
        # HSTS 只在 HTTPS 下加——HTTP 上加了会被忽略，备案/证书到位后自动生效
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            self.send_header(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )

    def send_cors_headers(self):
        """按白名单回 CORS 头。不在白名单就不回——浏览器会自动拦跨域请求。"""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            # 同源请求不带 Origin，不需要 CORS 头，正常放行
            return
        if origin in CORS_ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-Yexi-Client, X-Admin-Token",
            )
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")

    def send_json(self, obj, code=200, _alert=True, extra_headers=None):
        if code >= 500 and _alert:
            err_detail = ""
            if isinstance(obj, dict):
                err_detail = str(obj.get("error") or obj.get("message") or "")
            alerts.record_server_error(getattr(self, "path", ""), code, err_detail[:200])
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_cors_headers()
        if extra_headers:
            for hdr_name, hdr_val in extra_headers:
                self.send_header(hdr_name, hdr_val)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if getattr(self, "_head_only", False):
            return  # HEAD 只回头，不写 JSON 正文
        self.wfile.write(body)

    def check_rate_limit(self, path):
        """全局限流：只管 /api/（含音频流 STREAM_PATHS），静态页面不限速。
        支付宝 notify 回调与健康检查放行——notify IP 不固定，限流会误伤真实付款。"""
        if not path.startswith("/api/"):
            return True
        if path in ("/api/pay/notify", "/api/health"):
            return True
        ok, cat, left = rate_limit.check(path, self)
        if not ok:
            self.send_json(
                {
                    "error": "操作太频繁了，稍等一会儿再试",
                    "need_slow_down": True,
                },
                429,
            )
            return False
        return True

    def send_audio(self, data, sr):
        # 防盗链：实时生成的音频也不给外站白嫖带宽（检查逻辑见 _hotlink_blocked）
        if _hotlink_blocked(self):
            self.send_json({"error": "forbidden"}, 403)
            return
        # 在线播放发 MP3：30 秒从 5.3MB 降到约 0.5MB，手机公网加载快一个数量级
        # 导出商用仍走 write_wav 保留无损，不受这里影响
        import io

        buf = io.BytesIO()
        fmt = executor.write_mp3(buf, data, sr)
        body = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg" if fmt == "mp3" else "audio/wav")
        self.send_cors_headers()
        self.send_header("Accept-Ranges", "none")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Vary", "Authorization, Cookie")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # 预检请求：只在白名单来源时回 CORS 头，其它来源浏览器自己会拦
        self.send_response(204)
        self.send_cors_headers()
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        print("[GET] " + path, flush=True)
        if not self.check_rate_limit(path):
            return
        t0 = time.monotonic()
        try:
            self._handle_get(path)
        except Exception as ex:
            if _is_client_gone(ex):
                return
            traceback.print_exc()
            alerts.record_server_error(path, 500, repr(ex))
            if not getattr(self, "_response_started", False):
                self.send_json({"error": "服务器内部错误"}, 500, _alert=False)
        finally:
            if path.startswith("/api/") and path not in ("/api/asset", "/api/play_audio", "/api/audio", "/api/preview_audio"):
                _record_perf("api", (time.monotonic() - t0) * 1000.0)

    def _handle_get(self, path):
        if path == "/api/health":
            db_ok = False
            try:
                conn = auth_db.connect()
                try:
                    row = conn.execute("SELECT 1").fetchone()
                    db_ok = bool(row and row[0] == 1)
                finally:
                    conn.close()
            except Exception as ex:
                print("[health] db check failed: " + str(ex), flush=True)
            catalog_count = len(sound_catalog.ALL_SOUNDS)
            catalog_ok = catalog_count > 0
            disk_free_pct = 0.0
            try:
                du = shutil.disk_usage(BASE)
                if du.total > 0:
                    disk_free_pct = round(du.free * 100.0 / du.total, 1)
            except Exception:
                pass
            healthy = db_ok and catalog_ok
            runtime_info = {"python": sys.version.split()[0]}
            try:
                import numpy as _np
                runtime_info["numpy"] = getattr(_np, "__version__", "")
            except Exception:
                pass
            if getattr(executor, "_sf", None) is not None:
                runtime_info["soundfile"] = getattr(executor._sf, "__version__", "")
            payload = {
                "ok": healthy,
                "db": db_ok,
                "catalog_count": catalog_count,
                "disk_free_pct": disk_free_pct,
                "uptime_s": int(time.time() - SERVER_STARTED_AT),
                "started_at": int(SERVER_STARTED_AT),
                "pay_mode": pay.PAY_MODE,
                "commit": SERVER_COMMIT_SHA,
                "runtime": runtime_info,
                "perf": _get_perf_stats(),
                "db_stats": auth_db.get_db_stats(),
                "cache": {
                    "temp_audio_items": len(_AUDIO_CACHE),
                    "active_streams": len(_ACTIVE_STREAMS),
                },
            }
            payload.update(alerts.stats())
            self.send_json(payload, 200 if healthy else 503)
            return

        if path == "/api/task/status":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tid = qs.get("id", [""])[0]
            if not tid:
                self.send_json({"error": "缺少任务 id"}, 400)
                return
            t = _get_task(tid)
            if not t:
                self.send_json({"error": "任务不存在或已过期"}, 404)
                return
            self.send_json({
                "ok": True,
                "taskId": tid,
                "state": t["state"],
                "result": t["result"],
                "error": t["error"],
            })
            return

        if path == "/api/pay/products":
            np_info = _nowpay_products_info()
            if nowpay.ENABLED and np_info["enabled"]:
                # 即刻收模式：只显示支付宝那边真实建好的商品，避免点了付不了
                all_products = pay.public_products()
                live = dict((p["id"], p) for p in np_info["products"])
                shown = []
                for p in all_products:
                    if p["id"] not in live:
                        continue
                    p = dict(p)  # 不改原字典
                    real_price = live[p["id"]].get("price") or ""
                    if real_price:
                        p["price"] = real_price
                        p["price_cents"] = int(round(float(real_price) * 100))
                    shown.append(p)
                self.send_json(
                    {
                        "products": shown,
                        "mode": "nowpay",
                        "configured": True,
                        "nowpay": np_info,
                    }
                )
                return
            # 本地/非即刻收模式：线上只卖 trial3，这里也只显示它，避免本地预览
            # 冒出 day3 ¥2.90 等旧档、和线上不一致（路演时容易困惑）。
            local_products = [
                p for p in pay.public_products() if p["id"] == "trial3"
            ]
            self.send_json(
                {
                    "products": local_products,
                    "mode": pay.PAY_MODE,
                    "configured": pay.configured(),
                    "nowpay": np_info,
                }
            )
        elif path == "/api/nowpay/return":
            # 即刻收购买页跳回：这里只做展示，按当前账号和订单号回查支付状态与权益
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self.send_response(302)
            self.send_header(
                "Location",
                "/pay_return.html?nowpay=1&order=" + urllib.parse.quote(qs.get("order", [""])[0])
                + ("&product=" + urllib.parse.quote(qs.get("product", [""])[0])),
            )
            self.end_headers()
        elif path in ("/api/nowpay/order", "/api/nowpay/trade-no"):
            user = current_user(self)
            if not user:
                self.send_json({"need_login": True}, 401)
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rec = nowpay.buyer_order(user["id"], qs.get("order", [""])[0])
            if not rec:
                self.send_json({"error": "订单不存在"}, 404)
                return
            try:
                if path.endswith("/trade-no"):
                    result = nowpay.purchase_query(rec)
                    data = {k: result.get(k, "") for k in ("purchase_status", "trade_no", "code", "msg")}
                else:
                    data = nowpay.order_status(rec)
            except Exception:
                self.send_json({"error": "暂时无法查单"}, 503, _alert=False)
                return
            self.send_json(data, extra_headers=[("Cache-Control", "private, no-store")])
        elif path == "/api/quota":
            # 统一查询当前生成额度（免费 + 付费）与全库解锁状态，游客与登录用户都能查
            status = _get_quota_status(self)
            resp = {"ok": True}
            resp.update(status)
            self.send_json(resp)
        elif path == "/api/nowpay/quota":
            # 查即刻收次数余额；未登录按游客标识查（即刻收用 external_buyer_id 认人）
            user = current_user(self)
            key = str(user["id"]) if user else (_voter_key(self, user) or "c:anon")
            info = _nowpay_quota(key)
            self.send_json(info)
        elif path == "/api/entitlement":
            user = current_user(self)
            if not user:
                self.send_json({"need_login": True, "entitlements": {}, "quota": _get_quota_status(self)}, 401)
                return
            ent = auth_db.list_entitlements(user["id"])
            commercial_available = True
            if nowpay.ENABLED and nowpay.products_config():
                buyer = str(user["id"])
                if not (ent.get("commercial") or {}).get("active") and _nowpay_consult_any(
                    buyer, NOWPAY_COMMERCIAL_UNLIMITED_PRODUCTS
                ):
                    ent["commercial"] = {"quota": 1, "expire_at": 0, "active": True}
                comm_np = _nowpay_commercial_quota(buyer)
                commercial_available = comm_np["available"]
                if comm_np["remaining"] > 0:
                    local_cq = ent.get("commercial_quota") or {}
                    local_cq_val = int(local_cq.get("quota") or 0) if local_cq.get("active") else 0
                    ent["commercial_quota"] = {
                        "quota": local_cq_val + int(comm_np["remaining"]),
                        "expire_at": 0,
                        "active": True,
                    }
            q_status = _get_quota_status(self, user=user)
            # 兼容前端旧结构：合并 full_library / gen_quota / 即刻收余额
            if q_status["unlocked"] and not (ent.get("full") or {}).get("active"):
                ent["full"] = {
                    "quota": int(q_status["paid_left"]),
                    "expire_at": q_status["catalog_expire_at"],
                    "active": True,
                }
            elif q_status["paid_left"] > 0 and "gen_quota" not in ent:
                ent["gen_quota"] = {
                    "quota": int(q_status["paid_left"]),
                    "expire_at": 0,
                    "active": True,
                }
            self.send_json({"entitlements": ent, "quota": q_status, "commercial_available": commercial_available}, extra_headers=[("Cache-Control", "private, no-store")])
        elif path == "/api/pay/return":
            # 同步跳回只用来展示结果，真实状态一律以库里为准
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            out_trade_no = qs.get("out_trade_no", [""])[0]
            order = auth_db.get_order(out_trade_no)
            paid = "1" if (order and order["status"] == "paid") else "0"
            self.send_response(302)
            self.send_header(
                "Location",
                "/pay_return.html?order="
                + urllib.parse.quote(out_trade_no)
                + "&paid="
                + paid,
            )
            self.end_headers()
        elif path == "/api/pay/query":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            out_trade_no = qs.get("order", [""])[0]
            user = current_user(self)
            order = auth_db.get_order(out_trade_no)
            if not order:
                self.send_json({"error": "订单不存在"}, 404)
                return
            if not user or user["id"] != order["user_id"]:
                self.send_json({"error": "无权查看这笔订单"}, 403)
                return
            # 通知可能还没到，主动问一次支付宝；问到了就顺手入账
            if order["status"] != "paid" and pay.PAY_MODE != "mock":
                try:
                    trade_status = pay.query(out_trade_no)
                except Exception as e:
                    trade_status = ""
                    print("[pay] 查单失败：" + str(e), flush=True)
                if trade_status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
                    pay.grant(out_trade_no, "")
                    order = auth_db.get_order(out_trade_no)
            self.send_json(
                {
                    "status": order["status"],
                    "order": order,
                    "entitlements": auth_db.list_entitlements(user["id"]),
                }
            )
        elif path == "/api/me":
            user = current_user(self)
            self.send_json(
                {
                    "logged_in": user is not None,
                    "username": user["username"] if user else "",
                    "profile": auth_db.get_profile(user["id"]) if user else None,
                    "security": auth_db.get_account_security(user["id"]) if user else None,
                }
            )

        elif path == "/api/profile":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            self.send_json(
                {
                    "ok": True,
                    "profile": auth_db.get_profile(user["id"]),
                    "security": auth_db.get_account_security(user["id"]),
                }
            )

        elif path == "/api/memory":
            self.send_json(get_user_memory(current_user(self), self))
        elif path == "/api/ear_profile":
            if not require_login(self, "开启听觉图鉴"):
                return
            prof = _recipe_store(current_user(self), self).read("ear_profile.json")
            valid = (
                prof if isinstance(prof, dict) and prof.get("archetype_id") else None
            )
            self.send_json({"ear_profile": valid})
        elif path == "/api/queue_state":
            user = current_user(self)
            if not user:
                self.send_json({"logged_in": False, "state": None})
                return
            st = memory.DbStore(user["id"]).read("queue_state.json")
            self.send_json(
                {"logged_in": True, "state": st if isinstance(st, dict) else {}}
            )
        elif path == "/api/catalog":
            q_status = _get_quota_status(self)
            self.send_json(
                {
                    "total": len(sound_catalog.ALL_SOUNDS),
                    "items": sound_catalog.ALL_SOUNDS,
                    "free_count": len(sound_catalog.FREE_RELPATHS),
                    "premium_count": sound_catalog.PREMIUM_COUNT,
                    "unlocked": q_status["unlocked"],
                }
            )
        elif path == "/api/community_votes":
            user = current_user(self)
            voter_key = _voter_key(self, user)
            voter_votes = auth_db.get_voter_votes(voter_key)
            self.send_json(
                {
                    "votes": auth_db.get_all_vote_counts(),
                    "my_votes": {f"{pid}:{tag}": True for pid, tag in voter_votes},
                }
            )
        elif path == "/api/community_posts":
            viewer = current_user(self)
            voter_key = _voter_key(self, viewer)
            voter_votes = auth_db.get_voter_votes(voter_key)
            fork_counts = auth_db.get_fork_counts_map()
            vote_counts = auth_db.get_all_vote_counts()
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                page_size = int(qs.get("limit", ["20"])[0])
            except (TypeError, ValueError):
                page_size = 20
            page_size = max(1, min(page_size, 50))
            cursor = str(qs.get("cursor", [""])[0]).strip()
            before_ts = before_id = None
            if cursor:
                cursor_parts = cursor.split("|", 1)
                if len(cursor_parts) == 2:
                    try:
                        before_ts = float(cursor_parts[0])
                        before_id = cursor_parts[1]
                    except (TypeError, ValueError):
                        before_ts = before_id = None
            # 多取一条，只用来判断还有没有下一页，不返回给前端。
            # 兼容：旧版 auth_db 的这个函数只收 1 个参数（没有分页），
            # 直接传 3 个会 TypeError 断连，整个广场就刷不出帖子。
            # 先看函数签名支持几个参数，再决定怎么调（别用 try/except，
            # 那样会把函数内部的 TypeError 也当成签名不匹配吞掉）。
            import inspect
            supports_cursor = "before_ts" in inspect.signature(
                auth_db.list_community_posts_raw
            ).parameters
            if supports_cursor:
                rows = auth_db.list_community_posts_raw(page_size + 1, before_ts, before_id)
            else:
                rows = auth_db.list_community_posts_raw(page_size + 1)
                if cursor:
                    # 旧版不支持游标分页，取回一批后在内存里过滤
                    rows = [
                        p for p in rows
                        if (float(p.get("created_at") or 0), str(p.get("id") or ""))
                        < (float(before_ts), str(before_id))
                    ]
            has_more = len(rows) > page_size
            posts = rows[:page_size]
            comment_counts = auth_db.get_comment_counts()
            profiles = auth_db.get_profiles_map([p.get("user_id") for p in posts])
            formatted = [
                _format_public_post(
                    p, viewer, voter_votes, fork_counts, vote_counts, profiles=profiles
                )
                for p in posts
            ]
            for fp in formatted:
                fp["comment_count"] = comment_counts.get(fp["id"], 0)
            next_cursor = None
            if has_more and posts:
                tail = posts[-1]
                # repr 保证浮点往返不丢精度：四舍五入会把边界那条重复返回
                next_cursor = "%s|%s" % (
                    repr(float(tail.get("created_at") or 0)),
                    tail.get("id") or "",
                )
            self.send_json(
                {
                    "posts": formatted,
                    "has_more": has_more,
                    "next_cursor": next_cursor,
                    "limit": page_size,
                }
            )
        elif path == "/api/community_post":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pid = str(qs.get("id", [""])[0]).strip()
            post = auth_db.get_community_post_raw(pid)
            if not post:
                self.send_json({"error": "配方不存在"}, 404)
                return
            viewer = current_user(self)
            voter_key = _voter_key(self, viewer)
            voter_votes = auth_db.get_voter_votes(voter_key)
            fork_counts = auth_db.get_fork_counts_map()
            vote_counts = auth_db.get_all_vote_counts()
            forks = auth_db.list_forks_of(pid)
            all_rows = [post] + forks
            profiles = auth_db.get_profiles_map([p.get("user_id") for p in all_rows])
            self.send_json(
                {
                    "ok": True,
                    "post": _format_public_post(
                        post,
                        viewer,
                        voter_votes,
                        fork_counts,
                        vote_counts,
                        profiles=profiles,
                    ),
                    "forks": [
                        _format_public_post(
                            f,
                            viewer,
                            voter_votes,
                            fork_counts,
                            vote_counts,
                            profiles=profiles,
                        )
                        for f in forks
                    ],
                }
            )
        elif path == "/api/comments":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pid = str(qs.get("post_id", [""])[0]).strip()
            try:
                cmt_size = int(qs.get("limit", ["20"])[0])
            except (TypeError, ValueError):
                cmt_size = 20
            cmt_size = max(1, min(cmt_size, 50))
            cmt_cursor = str(qs.get("cursor", [""])[0]).strip()
            cmt_before_ts = cmt_before_id = None
            if cmt_cursor:
                cmt_parts = cmt_cursor.split("|", 1)
                if len(cmt_parts) == 2:
                    try:
                        cmt_before_ts = float(cmt_parts[0])
                        cmt_before_id = cmt_parts[1]
                    except (TypeError, ValueError):
                        cmt_before_ts = cmt_before_id = None
            # 多取一条判断还有没有更早的留言；返回的是时间正序，多出来的那条在最前面
            cmt_rows = auth_db.list_comments(
                pid, cmt_size + 1, cmt_before_ts, cmt_before_id
            )
            cmt_has_more = len(cmt_rows) > cmt_size
            comments = cmt_rows[1:] if cmt_has_more else cmt_rows
            me = current_user(self)
            me_id = me["id"] if me else None
            for c in comments:
                c["is_mine"] = bool(me_id and c.get("user_id") == me_id)
            cmt_next = None
            if cmt_has_more and comments:
                oldest = comments[0]
                cmt_next = "%s|%s" % (
                    repr(float(oldest.get("created_at") or 0)),
                    oldest.get("id") or "",
                )
            self.send_json(
                {
                    "ok": True,
                    "comments": comments,
                    "has_more": cmt_has_more,
                    "next_cursor": cmt_next,
                    "total": auth_db.count_comments(pid),
                }
            )
        elif path == "/api/creator":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            author = str(qs.get("author", [""])[0]).strip()[:24]
            if not author:
                self.send_json({"error": "缺少作者名"}, 400)
                return
            self.send_json({"ok": True, "creator": auth_db.get_creator_summary(author)})
        elif path == "/api/me/hub":
            user = current_user(self)
            voter_key = _voter_key(self, user)
            voter_votes = auth_db.get_voter_votes(voter_key)
            hub = auth_db.get_user_hub_data(user["id"] if user else None, voter_key)
            fork_counts = hub["fork_counts"]
            vote_counts = hub["vote_counts"]

            hub_profiles = auth_db.get_profiles_map(
                [p.get("user_id") for p in hub["my_posts"]]
            )
            my_posts = [
                _format_public_post(
                    p,
                    user,
                    voter_votes,
                    fork_counts,
                    vote_counts,
                    force_unlock=True,
                    profiles=hub_profiles,
                )
                for p in hub["my_posts"]
            ]

            starred_posts = []
            starred_builtin_ids = []
            for pid in hub["starred_post_ids"]:
                if pid in _BUILTIN_RECIPES:
                    starred_builtin_ids.append(pid)
                    continue
                p = auth_db.get_community_post_raw(pid)
                if p:
                    starred_posts.append(
                        _format_public_post(
                            p, user, voter_votes, fork_counts, vote_counts
                        )
                    )

            store = _recipe_store(user, self)
            custom_obj = store.read("custom_recipes.json")
            custom_recipes = (
                custom_obj.get("recipes", []) if isinstance(custom_obj, dict) else []
            )
            if not isinstance(custom_recipes, list):
                custom_recipes = []
            ep = store.read("ear_profile.json")
            valid_ep = ep if isinstance(ep, dict) and ep.get("archetype_id") else None

            # AI 配声里点过「收藏配方」的，列出来放进"我的"页
            ai_recipes = _list_good_recipes(user, limit=20, handler=self)

            self.send_json(
                {
                    "logged_in": user is not None,
                    "username": user["username"] if user else "",
                    "stats": hub["stats"],
                    "my_posts": my_posts,
                    "starred_posts": starred_posts,
                    "starred_builtin_ids": starred_builtin_ids,
                    "custom_recipes": custom_recipes,
                    "ai_recipes": ai_recipes,
                    "ear_profile": valid_ep,
                    "profile": auth_db.get_profile(user["id"]) if user else None,
                    "security": auth_db.get_account_security(user["id"]) if user else None,
                    "memory": get_user_memory(user, self),
                }
            )
        elif path == "/api/recipes":
            store = _recipe_store(current_user(self), self)
            data_obj = store.read("custom_recipes.json")
            recipes = data_obj.get("recipes", []) if isinstance(data_obj, dict) else []
            if not isinstance(recipes, list):
                recipes = []
            self.send_json({"recipes": recipes})
        elif path == "/api/good_recipes":
            # agent 里点过「收藏配方」的满意配方，给 DIY 页「AI 帮你配」展示
            store = _recipe_store(current_user(self), self)
            data_obj = store.read("good_recipes.json")
            raw = data_obj.get("recipes", []) if isinstance(data_obj, dict) else []
            goods = []
            if isinstance(raw, list):
                for r in raw:
                    if not isinstance(r, dict):
                        continue
                    items = r.get("items", [])
                    if not isinstance(items, list):
                        items = []
                    # 老存档是 [路径, 权重] 数组，新存档是对象；统一成对象并丢掉权重为 0 的轨
                    clean_items = []
                    for it in items:
                        if isinstance(it, (list, tuple)) and len(it) >= 2:
                            p, w = it[0], it[1]
                        elif isinstance(it, dict):
                            p, w = (
                                it.get("path") or it.get("rel"),
                                it.get("weight", 1.0),
                            )
                        else:
                            continue
                        try:
                            weight = float(w)
                        except (TypeError, ValueError):
                            weight = 1.0
                        if weight <= 0:
                            continue
                        clean_items.append(
                            {
                                "path": os.path.basename(str(p or "").strip()),
                                "weight": round(weight, 3),
                            }
                        )
                    if not clean_items:
                        continue
                    goods.append(
                        {
                            "say": str(r.get("say") or ""),
                            "scene": r.get("scene") or "",
                            "items": clean_items,
                        }
                    )
            self.send_json({"recipes": goods})
        elif path == "/api/audio":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            aid = (qs.get("id", [""])[0] or "").strip()
            user = current_user(self)
            owner_key = _session_key(self, user)
            if not aid:
                aid = _get_session(self, user).get("last_audio_id", "")
            status, mix, sr = _get_temp_audio(aid, owner_key=owner_key)
            if status == "forbidden":
                self.send_json(
                    {"error": "无权访问该音频"},
                    403,
                    extra_headers=[("Cache-Control", "private, no-store")],
                )
                return
            if status != "ok":
                self.send_json({"error": "还没有音频"}, 404)
                return
            self.send_audio(mix, sr)
        elif path == "/api/preview_audio":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            aid = (qs.get("id", [""])[0] or "").strip()
            user = current_user(self)
            owner_key = _session_key(self, user)
            if not aid:
                aid = _get_session(self, user).get("preview_audio_id", "")
            status, mix, sr = _get_temp_audio(aid, owner_key=owner_key)
            if status == "forbidden":
                self.send_json(
                    {"error": "无权访问该试听音频"},
                    403,
                    extra_headers=[("Cache-Control", "private, no-store")],
                )
                return
            if status != "ok":
                self.send_json({"error": "还没有试听音频"}, 404)
                return
            self.send_audio(mix, sr)
        elif path == "/api/asset":
            # 供前端多轨实时混音器直接拉取 CC0 原声素材（只允许库内白名单文件，且校验免费/全库权限）
            if _hotlink_blocked(self):
                self.send_json({"error": "forbidden"}, 403)
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = qs.get("name", [""])[0]
            if not name or "/" in name or "\\" in name or ".." in name:
                self.send_json({"error": "无效素材名"}, 400)
                return
            if name.lower().startswith("local_"):
                self.send_json({"error": "本机私密声音仅限本机访问"}, 403)
                return
            rel = find_relpath(name)
            if not rel:
                self.send_json({"error": "素材不在白名单"}, 404)
                return
            fpath = os.path.join(BASE, rel)
            if not os.path.exists(fpath):
                self.send_json({"error": "素材文件缺失"}, 404)
                return
            preview_flag = (qs.get("preview", [""])[0] or "").strip()
            if preview_flag == "1":
                # 15 秒高能试听钩子：严格忽略 raw=1 防绕过，fail-closed 绝不泄露完整母带
                prev_path = _get_preview_asset_path(rel, fpath, max_seconds=PREVIEW_ASSET_SECONDS)
                if not prev_path:
                    self.send_json(
                        {"error": "试听片段暂不可用"},
                        503,
                        extra_headers=[("Cache-Control", "private, no-store")],
                    )
                    return
                p_ext = os.path.splitext(prev_path)[1].lower()
                p_ctype = (
                    "audio/wav"
                    if p_ext == ".wav"
                    else ("audio/ogg" if p_ext == ".ogg" else "audio/mpeg")
                )
                _stream_audio_file(
                    self,
                    prev_path,
                    p_ctype,
                    restricted=False,
                    extra_headers=[("X-Yexi-Preview", "15s")],
                )
                return
            is_premium = sound_catalog.tier_of(rel) != "free"
            if is_premium:
                q_status = _get_quota_status(self)
                if not q_status.get("unlocked"):
                    self.send_json(
                        {
                            "error": "该素材需解锁全库后使用",
                            "need_pay": True,
                            "product_id": "trial3",
                        },
                        403,
                        extra_headers=[
                            ("Cache-Control", "private, no-store"),
                            ("Vary", "Authorization, Cookie"),
                        ],
                    )
                    return
            raw_flag = (qs.get("raw", [""])[0] or "").strip()
            serve_path = fpath if raw_flag == "1" else _get_web_asset_path(rel, fpath)
            ext = os.path.splitext(serve_path)[1].lower()
            ctype = (
                "audio/wav"
                if ext == ".wav"
                else ("audio/ogg" if ext == ".ogg" else "audio/mpeg")
            )
            _stream_audio_file(self, serve_path, ctype, restricted=is_premium)
        elif path == "/api/play_audio":
            # 稳定播放文件：按名字取，支持 Range 请求（拖动/循环更稳）
            if _hotlink_blocked(self):
                self.send_json({"error": "forbidden"}, 403)
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = qs.get("name", [""])[0]
            if not name or "/" in name or "\\" in name or ".." in name:
                self.send_json({"error": "无效音频名"}, 400)
                return
            is_priv = name.startswith("priv_")
            is_post = name.startswith("post_")
            saved_m = re.match(r"^saved_(\d+)_", name)
            if saved_m:
                viewer = current_user(self)
                if not viewer or str(viewer["id"]) != saved_m.group(1):
                    self.send_json(
                        {"error": "该音频仅限本人播放"},
                        403,
                        extra_headers=[
                            ("Cache-Control", "private, no-store"),
                            ("Vary", "Authorization, Cookie"),
                        ],
                    )
                    return
            if is_priv:
                q_status = _get_quota_status(self)
                if not q_status.get("unlocked"):
                    self.send_json(
                        {
                            "error": "该音频包含全库专属素材，解锁全库后可听",
                            "need_pay": True,
                            "product_id": "trial3",
                        },
                        403,
                        extra_headers=[
                            ("Cache-Control", "private, no-store"),
                            ("Vary", "Authorization, Cookie"),
                        ],
                    )
                    return
            fpath = os.path.join(PLAY_DIR, name)
            if not os.path.exists(fpath):
                self.send_json({"error": "音频不存在"}, 404)
                return
            ext = os.path.splitext(name)[1].lower()
            ctype = (
                "audio/mpeg"
                if ext == ".mp3"
                else ("audio/ogg" if ext == ".ogg" else "audio/wav")
            )
            _stream_audio_file(self, fpath, ctype, restricted=(is_priv or is_post or bool(saved_m)))
        else:
            # 非 API 路径交给静态文件服务：前端页面、图片、js/css 都从这里出
            serve_static(self, path)

    def do_HEAD(self):
        """HEAD：只要响应头，不要内容。
        浏览器、微信、CDN、监控探活都会先发 HEAD 探文件在不在。
        之前没实现这个方法，所有 HEAD 一律 501，安装页"下载前先探一下"的
        检查因此永远失败，按钮点了不下载——所以这里补上。"""
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/"):
            self.send_response(405)
            self.send_header("Allow", "GET, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._head_only = True
        try:
            serve_static(self, path)
        finally:
            self._head_only = False

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        print("[POST] " + path, flush=True)
        if not self.check_rate_limit(path):
            return
        t0 = time.monotonic()
        try:
            self._handle_post(path)
        except BodyTooLarge:
            # body 还没读完。先把它读完（设上限防慢速攻击），否则客户端还在发数据时
            # 连接被掐断，它只会看到 ConnectionAborted，收不到 413。
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                length = 0
            if 0 < length <= 8 * MAX_BODY_BYTES:
                self.rfile.read(length)
            self.close_connection = True
            if not getattr(self, "_response_started", False):
                self.send_json({"error": "请求内容太大"}, 413, _alert=False)
        except BadContentLength:
            self.close_connection = True
            if not getattr(self, "_response_started", False):
                self.send_json({"error": "请求长度格式不对"}, 400, _alert=False)
        except Exception as ex:
            if _is_client_gone(ex):
                return
            traceback.print_exc()
            alerts.record_server_error(path, 500, repr(ex))
            if not getattr(self, "_response_started", False):
                self.send_json({"error": "服务器内部错误"}, 500, _alert=False)
        finally:
            if path.startswith("/api/"):
                _record_perf("api", (time.monotonic() - t0) * 1000.0)

    def _handle_post(self, path):
        if path == "/api/client_error":
            data = read_body(self)
            kind = str(data.get("kind") or "error").strip()[:32]
            page = str(data.get("page") or "").strip()[:120]
            message = str(data.get("message") or "").strip()[:300]
            source = str(data.get("source") or "").strip()[:200]
            line = data.get("line") or 0
            col = data.get("col") or 0
            stack = str(data.get("stack") or "").strip()[:500]
            if message:
                detail = f"{source}:{line}:{col}" + (f"\n{stack}" if stack else "")
                print(
                    f"[CLIENT_ERR] {page} | {kind} | {message} ({source}:{line}:{col})",
                    flush=True,
                )
                alerts.record_client_error(page, message, detail, kind=kind)
            self.send_json({"ok": True})
            return

        if path == "/api/pay/create":
            # 即刻收模式优先：商品和收银台都在支付宝托管
            if nowpay.ENABLED and nowpay.products_config():
                user = require_login(self, "购买")
                if not user:
                    return
                data = read_body(self)
                product_id = str(data.get("product_id") or "").strip()
                info = nowpay.products_config().get(product_id)
                if not info:
                    self.send_json({"error": "没有这个商品"}, 400)
                    return
                try:
                    r = nowpay.purchase_create(user["id"], product_id, info.get("sku_id", ""))
                except Exception as e:
                    print("[nowpay] 下单失败：" + str(e), flush=True)
                    self.send_json({"error": "下单失败，稍后再试"}, 500)
                    return
                if str(r.get("code", "")) != "10000":
                    self.send_json(
                        {"error": "下单失败：" + str(r.get("sub_msg") or r.get("msg") or "")},
                        400,
                    )
                    return
                # 支付宝二维码图片服务器有防盗链，且多人并发写同一 _pay_qr.png 会串码。
                # 服务端直接拉取图片字节转内联 data URL；拉取失败或缺失时用 purchase_url 本地生成二维码。
                qr_local = ""
                qr_url = str(r.get("purchase_qr_code") or "").strip()
                purchase_url = str(r.get("purchase_url") or "").strip()
                if qr_url:
                    try:
                        import base64
                        with urllib.request.urlopen(qr_url, timeout=8) as qresp:
                            raw_img = qresp.read(2 * 1024 * 1024 + 1)
                        if raw_img and len(raw_img) <= 2 * 1024 * 1024:
                            if raw_img[:8] == b"\x89PNG\r\n\x1a\n":
                                qr_local = "data:image/png;base64," + base64.b64encode(raw_img).decode("ascii")
                            elif raw_img[:2] == b"\xff\xd8":
                                qr_local = "data:image/jpeg;base64," + base64.b64encode(raw_img).decode("ascii")
                            else:
                                print("[nowpay] 二维码响应非图片格式，改用本地生成", flush=True)
                    except Exception as e:
                        print("[nowpay] 二维码拉取转码失败：" + str(e), flush=True)
                if not qr_local and purchase_url:
                    try:
                        import base64, io, qrcode
                        buf = io.BytesIO()
                        qrcode.make(purchase_url).save(buf, format="PNG")
                        qr_local = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                    except Exception:
                        pass
                self.send_json(
                    {
                        "ok": True,
                        "pay_url": purchase_url,
                        "order_id": r["order_id"],
                        "qr_code": qr_local or qr_url,
                        "mode": "nowpay",
                        "product": product_id,
                        "product_name": (pay.PRODUCTS.get(product_id) or {}).get("name", ""),
                        "expire_time": r.get("expire_time", ""),
                    }
                )
                return
            user = require_login(self, "购买")
            if not user:
                return
            data = read_body(self)
            product_id = str(data.get("product_id") or "").strip()
            try:
                result = pay.create(user["id"], product_id, channel="web")
            except Exception as e:
                print("[pay] 下单失败：" + str(e), flush=True)
                self.send_json(
                    {"error": str(e) if isinstance(e, RuntimeError) else "下单失败，稍后再试"},
                    500,
                )
                return
            if not result:
                self.send_json({"error": "没有这个商品"}, 400)
                return
            self.send_json(result)

        elif path == "/api/pay/notify":
            # 支付宝异步通知：不管成功失败，都必须回纯文本，否则它会一直重发
            form = read_form(self)
            out_trade_no = form.get("out_trade_no", "")
            print(
                "[pay] notify " + out_trade_no + " " + form.get("trade_status", ""),
                flush=True,
            )
            if not pay.verify_notify(form):
                print("[pay] 验签没通过，丢弃", flush=True)
                send_text(self, "fail", 400)
                return
            order = auth_db.get_order(out_trade_no)
            if not pay.check_notify(order, form):
                send_text(self, "fail", 400)
                return
            pay.grant(out_trade_no, form.get("trade_no", ""))
            send_text(self, "success")

        elif path == "/api/pay/mock_success":
            # 只给 mock 模式用：本地演示时点一下就当付过了。线上绝不能开放。
            if pay.PAY_MODE != "mock":
                self.send_json({"error": "模拟支付只在 mock 模式可用"}, 403)
                return
            user = require_login(self, "模拟支付")
            if not user:
                return
            data = read_body(self)
            out_trade_no = str(data.get("order") or "").strip()
            order = auth_db.get_order(out_trade_no)
            if not order or order["user_id"] != user["id"]:
                self.send_json({"error": "订单不存在"}, 404)
                return
            pay.grant(out_trade_no, "MOCK-" + out_trade_no)
            self.send_json(
                {
                    "ok": True,
                    "entitlements": auth_db.list_entitlements(user["id"]),
                }
            )

        elif path == "/api/register":
            data = read_body(self)
            ok, msg, code = auth_db.register_with_recovery(
                data.get("username", ""),
                data.get("password", ""),
                phone=data.get("phone", ""),
            )
            self.send_json(
                {"ok": ok, "message": msg, "recovery_code": code},
                200 if ok else 400,
            )

        elif path == "/api/reset_password":
            data = read_body(self)
            ok, msg, next_code = auth_db.reset_password_with_recovery(
                data.get("username", ""),
                data.get("recovery_code", ""),
                data.get("new_password", ""),
                phone=data.get("phone", ""),
            )
            self.send_json(
                {"ok": ok, "message": msg, "recovery_code": next_code},
                200 if ok else 400,
            )

        elif path == "/api/recovery_code/rotate":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            code = auth_db.rotate_recovery_code(user["id"])
            self.send_json({"ok": True, "recovery_code": code})

        elif path == "/api/phone/bind":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            data = read_body(self)
            ok, msg, masked = auth_db.bind_phone(
                user["id"], data.get("phone", ""), data.get("password", "")
            )
            self.send_json(
                {"ok": ok, "message": msg, "phone_masked": masked},
                200 if ok else 400,
            )

        elif path == "/api/login":
            data = read_body(self)
            user, msg = auth_db.login(
                data.get("username", ""), data.get("password", "")
            )
            if not user:
                self.send_json({"ok": False, "message": msg}, 401)
                return
            cid = _client_id(self)
            if cid:
                auth_db.merge_daily_quota(["c:" + cid], "u:" + str(user["id"]))
                auth_db.claim_guest_lineages(cid, user["id"])
            token = auth_db.create_session(user["id"])
            cookie_val = (
                f"yexi_token={token}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={auth_db.SESSION_SECONDS}"
            )
            self.send_json(
                {"ok": True, "token": token, "username": user["username"]},
                extra_headers=[("Set-Cookie", cookie_val)],
            )

        elif path == "/api/logout":
            auth_db.logout(get_token(self))
            self.send_json(
                {"ok": True},
                extra_headers=[
                    ("Set-Cookie", "yexi_token=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
                ],
            )

        elif path == "/api/profile/update":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            data = read_body(self)
            kwargs = {}
            if "display_name" in data:
                name = str(data.get("display_name") or "").strip()
                if len(name) > 16:
                    self.send_json({"error": "昵称最多 16 个字"}, 400)
                    return
                kwargs["display_name"] = name
            if "bio" in data:
                bio = str(data.get("bio") or "").strip()
                if len(bio) > 40:
                    self.send_json({"error": "简介最多 40 个字"}, 400)
                    return
                kwargs["bio"] = bio
            if "avatar_glyph" in data:
                try:
                    g = int(data.get("avatar_glyph"))
                except (TypeError, ValueError):
                    g = 0
                kwargs["avatar_glyph"] = max(0, min(auth_db.AVATAR_GLYPH_COUNT - 1, g))
            if "avatar_tone" in data:
                try:
                    t = int(data.get("avatar_tone"))
                except (TypeError, ValueError):
                    t = 0
                kwargs["avatar_tone"] = max(0, min(auth_db.AVATAR_TONE_COUNT - 1, t))
            prof, msg = auth_db.update_profile(user["id"], **kwargs)
            self.send_json({"ok": True, "message": msg, "profile": prof})

        elif path == "/api/migrate":
            # 注册/登录后：把游客本机档案并进账号（各取并集，不丢数据）
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            db_store = memory.DbStore(user["id"])
            cid = _client_id(self)
            if cid:
                auth_db.merge_daily_quota(["c:" + cid], "u:" + str(user["id"]))
                auth_db.claim_guest_lineages(cid, user["id"])
            file_store = memory.FileStore(namespace=cid) if cid else memory.FileStore()
            # 四类记忆分别合并
            for name, key in [
                ("preferences.json", "counts"),
                ("good_recipes.json", "recipes"),
                ("bad_cases.json", "cases"),
                ("custom_recipes.json", "recipes"),
            ]:
                local = file_store.read(name)
                remote = db_store.read(name)
                merged = dict(remote)
                if key == "counts":
                    counts = dict(merged.get("counts", {}))
                    for k, v in local.get("counts", {}).items():
                        counts[k] = counts.get(k, 0) + v
                    merged["counts"] = counts
                else:
                    items = list(merged.get(key, []))
                    existing_ids = {
                        it.get("id")
                        for it in items
                        if isinstance(it, dict) and it.get("id")
                    }
                    for it in local.get(key, []):
                        it_id = it.get("id") if isinstance(it, dict) else None
                        if it_id and it_id in existing_ids:
                            continue
                        if it not in items:
                            items.append(it)
                            if it_id:
                                existing_ids.add(it_id)
                    if name == "custom_recipes.json":
                        items = items[:50]
                    merged[key] = items
                db_store.write(name, merged)
            # 迁移后清空本机档案，避免下次重复累加
            file_store.write("preferences.json", {})
            file_store.write("good_recipes.json", {})
            file_store.write("bad_cases.json", {})
            file_store.write("custom_recipes.json", {})
            local_ep = file_store.read("ear_profile.json")
            remote_ep = db_store.read("ear_profile.json")
            if isinstance(local_ep, dict) and local_ep.get("archetype_id"):
                if not (isinstance(remote_ep, dict) and remote_ep.get("archetype_id")):
                    db_store.write("ear_profile.json", local_ep)
                file_store.write("ear_profile.json", {})
            self.send_json({"ok": True, "message": "档案已迁移到账号"})

        elif path == "/api/task/submit":
            data = read_body(self)
            say = str(data.get("say") or "").strip()[:300]
            if not say:
                self.send_json({"error": "说说你此刻想要什么声音吧"}, 400)
                return
            user = current_user(self)
            owner = "u:" + str(user["id"]) if user else "c:" + _client_id(self)
            tid = _new_task(owner)
            if not tid:
                self.send_json(
                    {"ok": False, "error": "当前生成人数较多，请稍候几秒再试", "busy": True},
                    503,
                    _alert=False,
                    extra_headers=[("Retry-After", "5")],
                )
                return
            capture = _CaptureHandler(self)
            th = threading.Thread(target=_run_task, args=(tid, data, capture), daemon=True)
            th.start()
            self.send_json({"ok": True, "taskId": tid, "state": "queued"})
            return

        elif path == "/api/agent_chat":
            # 同步接口保留：老前端/其它调用方照旧可用，逻辑与新任务共用同一份
            data = read_body(self)
            run_agent_chat(self, data, self.send_json)

        elif path == "/api/generate":
            data = read_body(self)
            say = str(data.get("say") or "").strip()[:300]
            seconds = int(data.get("seconds", 30))
            if not say:
                self.send_json({"error": "空需求"}, 400)
                return

            # 旧接口同样过门禁，避免绕过新入口
            allowed, guard_reason = input_guard.check(say)
            if not allowed:
                print("[guard] 拦截 " + guard_reason + "：" + say[:40], flush=True)
                reply, suggestions = input_guard.refusal(guard_reason)
                self.send_json(
                    {
                        "error": reply,
                        "action": "blocked",
                        "reply": reply,
                        "suggestions": suggestions,
                    },
                    400,
                )
                return

            ok_resv, resv, quota_snap = _reserve_generation_quota(self)
            if not ok_resv:
                _quota_exhausted(self.send_json, quota_snap)
                return

            try:
                free_rels = None if resv.get("unlocked") else sound_catalog.relpaths_for(False)
                intent, source = understanding_brain.understand(say)
                items = executor.pick(intent, free_rels)
                mix, sr = render(items, seconds)
                ok_commit, commit_err = _commit_generation_quota(resv)
                if not ok_commit:
                    if commit_err == "transient":
                        self.send_json({"ok": False, "error": "支付核销确认超时，未扣除次数，请稍后重试"}, 503)
                    else:
                        _quota_exhausted(self.send_json, _get_quota_status(self))
                    return

                aid = _put_temp_audio(mix, sr, owner_key=_session_key(self, current_user(self)))
                quota_info = _get_quota_status(self)
                _set_session(
                    self,
                    current_user(self),
                    intent=intent,
                    items=items,
                    say=say,
                    last_audio_id=aid,
                )

                self.send_json(
                    {
                        "source": source,
                        "ai_powered": source in ("Qwen3.8-Flash", "本地模型"),
                        "scene": intent["scene"],
                        "scene_detail": intent["scene_detail"],
                        "mood": intent["mood"],
                        "warmth": intent["warmth"],
                        "dynamics": intent["dynamics"],
                        "avoid": intent.get("avoid", []),
                        "items": [
                            {"path": os.path.basename(p), "weight": round(w, 2)}
                            for p, w in items
                            if w > 0
                        ],
                        "audio": "/api/audio?id=" + aid,
                        "quota": quota_info,
                        "consumed_from": resv.get("source", ""),
                    }
                )
            finally:
                if not resv.get("settled"):
                    _refund_generation_quota(resv)

        elif path == "/api/preview":
            # 社区配方试听：支持普通多轨或拼接段落（或 post_id），不调 Qwen
            data = read_body(self)
            try:
                seconds = max(1, min(PLAY_SECONDS, int(data.get("seconds", 20))))
            except (TypeError, ValueError):
                seconds = 20
            try:
                start_sec = max(0.0, float(data.get("start", 0.0) or 0.0))
            except (TypeError, ValueError):
                start_sec = 0.0

            post = None
            post_id = str(data.get("post_id") or "").strip()
            raw_segments = data.get("segments")
            raw_items = data.get("items", [])
            if _contains_local_track(raw_items, raw_segments):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            if post_id:
                post = auth_db.get_community_post_raw(post_id)
                if not post:
                    self.send_json({"error": "作品不存在"}, 404)
                    return
                if not raw_segments and post.get("segments"):
                    raw_segments = post.get("segments")
                if not raw_items:
                    raw_items = post.get("items", [])

            clean_segs = _clean_segments(raw_segments) if raw_segments else []
            items = map_client_tracks(raw_items) if not clean_segs else []
            if not clean_segs and not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return

            viewer = current_user(self)
            q_status = _get_quota_status(self, user=viewer)
            has_premium = (
                _segments_contain_premium(_normalize_timeline_segments(clean_segs))
                if clean_segs
                else _tracks_contain_premium(items)
            )
            if not post and has_premium and not q_status.get("unlocked"):
                self.send_json(
                    {
                        "error": "配方包含全库专属素材，解锁全库后可使用",
                        "need_pay": True,
                        "product_id": "trial3",
                    },
                    403,
                )
                return

            if post:
                is_mine = bool(viewer and post.get("user_id") and viewer["id"] == post.get("user_id"))
                if not q_status.get("unlocked") and not is_mine and has_premium:
                    seconds = min(seconds, 20)
                prefix = "post_" if has_premium else "pub_"
            else:
                prefix = "priv_" if has_premium else "pub_"

            if clean_segs:
                mix, sr = render_timeline_excerpt(clean_segs, start_sec=start_sec, seconds=seconds)
            elif seconds < PLAY_SECONDS:
                mix, sr = extract_excerpt_from_base(items, seconds=seconds, start_sec=start_sec, prefix=prefix)
            else:
                mix, sr = render(items, seconds)
            aid = _put_temp_audio(mix, sr, owner_key=_session_key(self, viewer))
            _set_session(self, viewer, preview_audio_id=aid)
            self.send_json({"ok": True, "audio": "/api/preview_audio?id=" + aid})

        elif path == "/api/play":
            # 场景卡/播放页/作品试听：支持多轨或拼接段落（或 post_id），直接出声
            data = read_body(self)
            try:
                seconds = max(1, min(PLAY_SECONDS, int(data.get("seconds", PLAY_SECONDS))))
            except (TypeError, ValueError):
                seconds = PLAY_SECONDS
            try:
                start_sec = max(0.0, float(data.get("start", 0.0) or 0.0))
            except (TypeError, ValueError):
                start_sec = 0.0

            post = None
            saved_recipe = None
            post_id = str(data.get("post_id") or "").strip()
            recipe_id = str(data.get("recipe_id") or "").strip()
            raw_segments = data.get("segments")
            raw_items = data.get("items", [])
            if _contains_local_track(raw_items, raw_segments):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            viewer = current_user(self)
            if post_id:
                post = auth_db.get_community_post_raw(post_id)
                if not post:
                    self.send_json({"error": "作品不存在"}, 404)
                    return
                if not raw_segments and post.get("segments"):
                    raw_segments = post.get("segments")
                if not raw_items:
                    raw_items = post.get("items", [])
            elif recipe_id and not raw_items and not raw_segments:
                if not viewer:
                    self.send_json({"error": "请先登录"}, 401)
                    return
                rec_obj = memory.DbStore(viewer["id"]).read("custom_recipes.json")
                rec_list = rec_obj.get("recipes", []) if isinstance(rec_obj, dict) else []
                for r in rec_list:
                    if isinstance(r, dict) and str(r.get("id") or "") == recipe_id:
                        saved_recipe = r
                        break
                if not saved_recipe:
                    self.send_json({"error": "没有找到该保存配方"}, 404)
                    return
                raw_segments = saved_recipe.get("segments")
                raw_items = saved_recipe.get("tracks") or saved_recipe.get("items") or []

            clean_segs = _clean_segments(raw_segments) if raw_segments else []
            items = map_client_tracks(raw_items) if not clean_segs else []
            if not clean_segs and not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return

            q_status = _get_quota_status(self, user=viewer)
            has_premium = (
                _segments_contain_premium(_normalize_timeline_segments(clean_segs))
                if clean_segs
                else _tracks_contain_premium(items)
            )
            if not post and not saved_recipe and has_premium and not q_status.get("unlocked"):
                self.send_json(
                    {
                        "error": "配方包含全库专属素材，解锁全库后可使用",
                        "need_pay": True,
                        "product_id": "trial3",
                    },
                    403,
                )
                return

            if post:
                is_mine = bool(viewer and post.get("user_id") and viewer["id"] == post.get("user_id"))
                if not q_status.get("unlocked") and not is_mine and (has_premium or post.get("remix_policy") != "open"):
                    seconds = min(seconds, 20)
                prefix = "post_" if has_premium else "pub_"
            elif saved_recipe:
                prefix = f"saved_{viewer['id']}_" if has_premium else "pub_"
            else:
                prefix = "priv_" if has_premium else "pub_"

            if clean_segs:
                name, _ = play_segments_file(clean_segs, start_sec=start_sec, seconds=seconds, prefix=prefix)
            elif seconds < PLAY_SECONDS:
                name, _ = play_excerpt_file(items, seconds=seconds, start_sec=start_sec, prefix=prefix)
            else:
                name, _ = play_file(items, seconds, prefix=prefix)

            shown = data.get("title") or (post.get("title") if post else (saved_recipe.get("title") if saved_recipe else "")) or "夜息"
            resp = {
                "ok": True,
                "name": name,
                "audio": "/api/play_audio?name=" + name,
                "title": shown,
            }
            if not post and items:
                resp["items"] = [
                    {
                        "path": os.path.basename(t["rel"]),
                        "weight": round(t["weight"], 2),
                        "pan": round(t["pan"], 2),
                        "mode": t["mode"],
                        "density": round(t["density"], 2),
                    }
                    for t in items
                    if t["weight"] > 0
                ]
            self.send_json(resp)

        elif path == "/api/recipes":
            data = read_body(self)
            raw_tracks = data.get("tracks")
            if raw_tracks is None:
                raw_tracks = data.get("items", [])
            if _contains_local_track(raw_tracks, data.get("segments")):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            clean_segments = _clean_segments(data.get("segments"))
            tracks = map_client_tracks(raw_tracks)
            if not tracks and clean_segments:
                clean_tracks = [dict(t) for t in clean_segments[0]["tracks"]]
            elif not tracks:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            else:
                clean_tracks = [
                    {
                        "path": os.path.basename(t["rel"]),
                        "weight": round(t["weight"], 3),
                        "pan": round(t["pan"], 3),
                        "mode": t["mode"],
                        "density": round(t["density"], 3),
                    }
                    for t in tracks
                ]
            has_premium = (
                _segments_contain_premium(_normalize_timeline_segments(clean_segments))
                if clean_segments
                else _tracks_contain_premium(tracks)
            )
            if has_premium and not _get_quota_status(self).get("unlocked"):
                self.send_json(
                    {
                        "error": "配方包含全库专属素材，解锁全库后可保存",
                        "need_pay": True,
                        "product_id": "trial3",
                    },
                    403,
                )
                return
            title = (
                str(data.get("title") or "我的夜息配方").strip()[:40] or "我的夜息配方"
            )
            rid = str(data.get("id") or "").strip()[:32]
            store = _recipe_store(current_user(self), self)
            data_obj = store.read("custom_recipes.json")
            recipes = (
                list(data_obj.get("recipes", []))
                if isinstance(data_obj, dict)
                and isinstance(data_obj.get("recipes"), list)
                else []
            )
            now = int(time.time())
            saved = None
            if rid:
                for idx, old in enumerate(recipes):
                    if isinstance(old, dict) and old.get("id") == rid:
                        saved = {
                            "id": rid,
                            "title": title,
                            "tracks": clean_tracks,
                            "created_at": old.get("created_at", now),
                            "updated_at": now,
                        }
                        if clean_segments:
                            saved["segments"] = clean_segments
                        recipes[idx] = saved
                        break
            if saved is None:
                rid = secrets.token_hex(6)
                saved = {
                    "id": rid,
                    "title": title,
                    "tracks": clean_tracks,
                    "created_at": now,
                    "updated_at": now,
                }
                if clean_segments:
                    saved["segments"] = clean_segments
                recipes.insert(0, saved)
            recipes = recipes[:50]
            store.write("custom_recipes.json", {"recipes": recipes})
            self.send_json({"ok": True, "recipe": saved, "recipes": recipes})

        elif path == "/api/recipes/delete":
            data = read_body(self)
            rid = str(data.get("id") or "").strip()
            store = _recipe_store(current_user(self), self)
            data_obj = store.read("custom_recipes.json")
            old_list = data_obj.get("recipes", []) if isinstance(data_obj, dict) else []
            recipes = [
                r for r in old_list if isinstance(r, dict) and r.get("id") != rid
            ]
            store.write("custom_recipes.json", {"recipes": recipes})
            self.send_json({"ok": True, "recipes": recipes})

        elif path == "/api/good_recipes/delete":
            data = read_body(self)
            want_key = str(data.get("key") or "").strip()
            store = _good_recipes_store(current_user(self), self)
            obj = store.read("good_recipes.json")
            old_list = obj.get("recipes", []) if isinstance(obj, dict) else []
            if not isinstance(old_list, list):
                old_list = []
            kept = []
            removed = False
            for r in old_list:
                if not removed and isinstance(r, dict):
                    items = _normalize_good_items(r.get("items"))
                    say = str(r.get("say") or "").strip()
                    key_src = (
                        say
                        + "|"
                        + ",".join(i["path"] + ":" + str(i["weight"]) for i in items)
                    )
                    k = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:12]
                    if k == want_key:
                        removed = True
                        continue
                kept.append(r)
            if not removed:
                self.send_json({"error": "没有找到这条收藏"}, 404)
                return
            store.write("good_recipes.json", {"recipes": kept})
            self.send_json({"ok": True})

        elif path == "/api/comment":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录后再留言"}, 401)
                return
            data = read_body(self)
            pid = str(data.get("post_id") or "").strip()
            body = str(data.get("body") or "").strip()
            if not pid or len(pid) > 32 or not re.match(r"^[A-Za-z0-9_-]+$", pid):
                self.send_json({"error": "无效配方编号"}, 400)
                return
            if not body:
                self.send_json({"error": "评论不能为空"}, 400)
                return
            if len(body) > 80:
                self.send_json({"error": "留言最多 80 个字"}, 400)
                return
            # 官方示例（r1-r6）不在 posts 表里，但允许真人给它留言
            saved = auth_db.add_comment(
                pid,
                user["id"],
                auth_db.display_name_of(user["id"], user["username"]),
                body,
                allow_builtin=(pid in _BUILTIN_RECIPES),
            )
            if saved is None:
                self.send_json({"error": "配方不存在"}, 404)
                return
            self.send_json({"ok": True, "comment": saved})
        elif path == "/api/comment/delete":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            data = read_body(self)
            cid = str(data.get("id") or "").strip()
            ok, code, msg = auth_db.delete_comment(cid, user["id"])
            if not ok:
                self.send_json({"error": msg}, code)
                return
            self.send_json({"ok": True})
        elif path == "/api/community_vote":
            if not require_login(self, "给广场的配方投票"):
                return
            data = read_body(self)
            recipe_id = str(data.get("recipe_id") or "").strip()
            tag = str(data.get("tag") or "").strip()
            if (
                not recipe_id
                or len(recipe_id) > 32
                or not re.match(r"^[A-Za-z0-9_-]+$", recipe_id)
            ):
                self.send_json({"error": "无效配方编号"}, 400)
                return
            if tag not in ALLOWED_EVAL_TAGS:
                self.send_json({"error": "无效评价标签"}, 400)
                return
            try:
                delta = int(data.get("delta", 1))
            except (TypeError, ValueError):
                delta = 1
            if delta not in (1, -1):
                delta = 1

            user = current_user(self)
            voter_key = _voter_key(self, user)
            counts, voted_on = auth_db.toggle_community_vote(
                recipe_id, tag, delta, voter_key=voter_key
            )
            resp = {
                "ok": True,
                "recipe_id": recipe_id,
                "tag": tag,
                "voted": voted_on,
                "counts": counts,
            }
            if tag == "borrow" and voted_on:
                post = auth_db.get_community_post_raw(recipe_id)
                if post:
                    is_mine = bool(user and post.get("user_id") == user["id"])
                    if post.get("remix_policy") in ("open", "star_to_fork") or is_mine:
                        resp["unlocked"] = True
                        resp["items"] = post.get("items") or []
                        if post.get("segments"):
                            resp["segments"] = post.get("segments")
            self.send_json(resp)

        elif path == "/api/community_posts":
            if not require_login(self, "把配方发到广场"):
                return
            data = read_body(self)
            raw_tracks = data.get("tracks")
            if raw_tracks is None:
                raw_tracks = data.get("items", [])
            if _contains_local_track(raw_tracks, data.get("segments")):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            clean_segments = _clean_segments(data.get("segments"))
            tracks = map_client_tracks(raw_tracks)
            if not tracks and clean_segments:
                seen_rel = set()
                for seg in clean_segments:
                    for st in seg.get("tracks", []):
                        rel = find_relpath(st.get("path", ""))
                        if rel and rel not in seen_rel:
                            seen_rel.add(rel)
                            tracks.append(_normalize_track_spec({**st, "rel": rel}))
            if not tracks:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return

            user = current_user(self)
            voter_key = _voter_key(self, user)
            voter_votes = auth_db.get_voter_votes(voter_key)

            # 配方默认不外传：没带策略就按「借走解锁」处理，不会是「随便给」
            remix_policy = str(data.get("remix_policy") or "star_to_fork").strip()
            if remix_policy not in auth_db.VALID_REMIX_POLICIES:
                self.send_json({"error": "无效的配方许可"}, 400)
                return

            # 登录用户优先用自定义昵称，其次登录名；游客用填的署名
            if user:
                author = auth_db.display_name_of(user["id"], user["username"])
            else:
                author = str(data.get("author_name") or "").strip()[:20] or "深夜旅人"
            title = (
                str(data.get("title") or "我的夜息声景").strip()[:36] or "我的夜息声景"
            )
            story = str(data.get("story") or "").strip()[:120]

            clean_tracks = [
                {
                    "path": os.path.basename(t["rel"]),
                    "weight": round(t["weight"], 3),
                    "pan": round(t["pan"], 3),
                    "mode": t["mode"],
                    "density": round(t["density"], 3),
                }
                for t in tracks
            ]

            remix_raw = data.get("remix_of")
            remix_of = None
            parent_post_id = ""
            root_post_id = ""
            diff_summary = []

            if isinstance(remix_raw, dict):
                parent_id = str(remix_raw.get("id") or "").strip()[:32]
                parent_items = None
                if parent_id:
                    parent = auth_db.get_community_post_raw(parent_id)
                    if parent:
                        is_parent_owner = bool(
                            user
                            and parent.get("user_id")
                            and user["id"] == parent.get("user_id")
                        )
                        if (
                            parent["remix_policy"] == "listen_only"
                            and not is_parent_owner
                        ):
                            self.send_json(
                                {
                                    "error": "原作者将此配方设为「仅限聆听」，暂不支持 Remix 改编"
                                },
                                403,
                            )
                            return
                        if (
                            parent["remix_policy"] == "star_to_fork"
                            and not is_parent_owner
                            and (parent["id"], "borrow") not in voter_votes
                        ):
                            self.send_json(
                                {"error": "请先点击「借我一晚」解锁该配方的微调权限"},
                                403,
                            )
                            return
                        parent_post_id = parent["id"]
                        root_post_id = parent["root_post_id"] or parent["id"]
                        remix_of = {
                            "id": parent["id"],
                            "title": parent["title"],
                            "author": parent["author"],
                        }
                        parent_items = parent["items"]
                    else:
                        builtin = _BUILTIN_RECIPES.get(parent_id)
                        if builtin:
                            parent_post_id = parent_id
                            root_post_id = parent_id
                            remix_of = {
                                "id": parent_id,
                                "title": builtin["title"],
                                "author": builtin["author"],
                            }
                            parent_items = builtin["items"]

                if parent_items is not None:
                    diff_summary = auth_db.compute_recipe_diff(
                        parent_items, clean_tracks, _track_label
                    )
                    if not diff_summary:
                        self.send_json(
                            {
                                "error": "和原配方几乎一样哦，微调一点声层或空间感再发布吧，或者直接点「借我一晚」收藏"
                            },
                            400,
                        )
                        return
                elif str(remix_raw.get("title") or "").strip():
                    remix_of = {
                        "id": parent_id,
                        "title": str(remix_raw.get("title") or "").strip()[:36],
                        "author": str(remix_raw.get("author") or "夜息").strip()[:24]
                        or "夜息",
                    }

            post_id = "u_" + secrets.token_hex(5)
            delete_token = secrets.token_hex(8)
            now = int(time.time())
            created = auth_db.create_community_post(
                {
                    "id": post_id,
                    "title": title,
                    "author": author,
                    "user_id": user["id"] if user else None,
                    "group": _infer_post_group(tracks),
                    "story": story,
                    "remix_of": remix_of,
                    "remix_policy": remix_policy,
                    "parent_post_id": parent_post_id,
                    "root_post_id": root_post_id,
                    "diff_summary": diff_summary,
                    "recipe_hash": auth_db.normalize_recipe_hash(clean_tracks),
                    "version": 1,
                    "items": clean_tracks,
                    "segments": clean_segments,
                    "created_at": now,
                    "updated_at": now,
                    "delete_token": delete_token,
                }
            )

            formatted = _format_public_post(
                created, user, voter_votes, {}, {}, force_unlock=True
            )
            self.send_json(
                {
                    "ok": True,
                    "post": formatted,
                    "delete_token": delete_token,
                }
            )

        elif path == "/api/community_posts/policy":
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            data = read_body(self)
            pid = str(data.get("id") or "").strip()
            policy = str(data.get("remix_policy") or "").strip()
            ok, msg = auth_db.update_community_post_policy(pid, user["id"], policy)
            if not ok:
                code = 404 if msg == "配方不存在" else (403 if "权限" in msg else 400)
                self.send_json({"error": msg}, code)
                return
            self.send_json({"ok": True, "remix_policy": policy, "message": msg})

        elif path == "/api/community_posts/delete":
            data = read_body(self)
            pid = str(data.get("id") or "").strip()
            dtok = str(data.get("delete_token") or "").strip()
            user = current_user(self)
            ok, code, msg = auth_db.delete_community_post(
                pid, user_id=user["id"] if user else None, delete_token=dtok
            )
            if not ok:
                self.send_json({"error": msg}, code)
                return
            self.send_json({"ok": True})

        elif path == "/api/export_commercial":
            user = require_login(self, "导出商用音频与授权凭证")
            if not user:
                return

            # 先校验参数，避免非法配方白扣次数
            data = read_body(self)
            raw_tracks = data.get("items")
            if raw_tracks is None:
                raw_tracks = data.get("tracks", [])
            if _contains_local_track(raw_tracks, data.get("segments")):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            items = map_client_tracks(raw_tracks)
            if not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            raw_sec = data.get("seconds")
            if raw_sec is None and "minutes" in data:
                raw_min = data.get("minutes")
                if isinstance(raw_min, bool):
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return
                try:
                    raw_sec = float(raw_min) * 60
                except (TypeError, ValueError):
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return
            if raw_sec is None:
                sec = COMMERCIAL_MIN_SECONDS
            else:
                if isinstance(raw_sec, bool):
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return
                try:
                    sec_f = float(raw_sec)
                except (TypeError, ValueError):
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return
                if not sec_f.is_integer():
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return
                sec = int(sec_f)
                if sec < COMMERCIAL_MIN_SECONDS or sec > COMMERCIAL_MAX_SECONDS:
                    self.send_json({"error": "商用导出时长仅支持 1~30 分钟（60~1800 秒）"}, 400)
                    return

            # 校验授权来源：本地包期/买断 -> 即刻收包期/买断 -> 本地按次包 -> 即刻收按次包
            buyer = str(user["id"])
            ent_all = auth_db.list_entitlements(user["id"])
            ent_comm = ent_all.get("commercial")
            auth_source = ""
            np_pk = ""
            np_req_no = ""
            if ent_comm and ent_comm.get("active"):
                auth_source = "unlimited"
            elif nowpay.ENABLED and nowpay.products_config() and _nowpay_consult_any(
                buyer, NOWPAY_COMMERCIAL_UNLIMITED_PRODUCTS
            ):
                auth_source = "unlimited"
            elif auth_db.consume_entitlement(user["id"], "commercial_quota", 1):
                auth_source = "local_quota"
            elif nowpay.ENABLED and nowpay.products_config():
                with _NOWPAY_LOCK:
                    comm_np = _nowpay_commercial_quota(buyer)
                    inflight = _NOWPAY_COMM_INFLIGHT.get(buyer, 0)
                    if comm_np["remaining"] - inflight >= 1 and comm_np["product_key"]:
                        _NOWPAY_COMM_INFLIGHT[buyer] = inflight + 1
                        auth_source = "nowpay_quota"
                        np_pk = comm_np["product_key"]
                        np_req_no = nowpay.new_consume_request_no()

            if not auth_source:
                self.send_json(
                    {
                        "error": "商用导出需要先购买商用授权或单次导出包",
                        "need_pay": True,
                        "product_id": "pro_once",
                        "products": pay.public_products(),
                    },
                    402,
                )
                return

            def _release_comm_reservation():
                if auth_source == "local_quota":
                    auth_db.refund_entitlement(user["id"], "commercial_quota", 1)
                elif auth_source == "nowpay_quota":
                    with _NOWPAY_LOCK:
                        cur = _NOWPAY_COMM_INFLIGHT.get(buyer, 0)
                        if cur <= 1:
                            _NOWPAY_COMM_INFLIGHT.pop(buyer, None)
                        else:
                            _NOWPAY_COMM_INFLIGHT[buyer] = cur - 1

            try:
                tmp_path = _render_wav_to_tempfile(items, sec)
            except Exception:
                _release_comm_reservation()
                raise

            if tmp_path is None:
                _release_comm_reservation()
                self.send_json(
                    {"error": "当前导出排队人数较多，请几秒后再试", "busy": True},
                    503,
                    _alert=False,
                    extra_headers=[("Retry-After", "5")],
                )
                return

            keep_tmp_for_stream = False
            try:
                if auth_source == "nowpay_quota":
                    verified = False
                    try:
                        r = nowpay.quota_verify(
                            buyer, np_pk, 1, "导出商用无损音频", out_request_no=np_req_no
                        )
                        verified = str((r or {}).get("code", "")) == "10000"
                        if not verified:
                            print(
                                "[nowpay] 商用核销拒绝："
                                + str((r or {}).get("sub_msg") or (r or {}).get("msg") or (r or {}).get("code")),
                                flush=True,
                            )
                    except Exception as e:
                        print("[nowpay] 商用核销异常，尝试复查：" + str(e)[:120], flush=True)
                        try:
                            rr = nowpay.quota_refresh(buyer, np_pk, np_req_no)
                            status_val = str(
                                (rr or {}).get("consume_status")
                                or (rr or {}).get("verify_status")
                                or (rr or {}).get("status")
                                or ""
                            ).upper()
                            verified = str((rr or {}).get("code", "")) == "10000" and any(
                                tok in status_val for tok in ("SUCCESS", "VERIFIED", "CONSUMED", "DONE")
                            )
                        except Exception as e2:
                            print("[nowpay] 商用复查也失败：" + str(e2)[:120], flush=True)
                    finally:
                        with _NOWPAY_LOCK:
                            cur = _NOWPAY_COMM_INFLIGHT.get(buyer, 0)
                            if cur <= 1:
                                _NOWPAY_COMM_INFLIGHT.pop(buyer, None)
                            else:
                                _NOWPAY_COMM_INFLIGHT[buyer] = cur - 1
                    if not verified:
                        self.send_json(
                            {
                                "error": "商用导出次数核销未通过，请稍后重试或重新购买",
                                "need_pay": True,
                                "product_id": "pro_once",
                                "products": pay.public_products(),
                            },
                            402,
                        )
                        return

                cert_id = (
                    "YX-CC0-" + time.strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()
                )
                keep_tmp_for_stream = True
                _stream_temp_wav_and_delete(
                    self, tmp_path, "yexi_commercial.wav", cert_id, target_seconds=sec
                )
            finally:
                if not keep_tmp_for_stream and tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

        elif path == "/api/download":
            # 整夜版导出：5 分钟可循环母带。解锁全库后才能带走。
            user = require_login(self, "导出整夜版")
            if not user:
                return
            data = read_body(self)
            raw_tracks = data.get("items")
            if raw_tracks is None:
                raw_tracks = data.get("tracks", [])
            if _contains_local_track(raw_tracks, data.get("segments")):
                self.send_json({"error": _LOCAL_TRACK_FORBIDDEN_MSG}, 400)
                return
            q_status = _get_quota_status(self, user=user)
            if not q_status["unlocked"]:
                self.send_json(
                    {
                        "error": "导出需要先解锁全库",
                        "need_pay": True,
                        "product_id": "trial3",
                        "products": pay.public_products(),
                    },
                    402,
                )
                return
            items = map_client_tracks(raw_tracks)
            if not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            tmp_path = _render_wav_to_tempfile(items, 300)
            if tmp_path is None:
                self.send_json(
                    {"error": "当前导出排队人数较多，请几秒后再试", "busy": True},
                    503,
                    _alert=False,
                    extra_headers=[("Retry-After", "5")],
                )
                return
            cert_id = (
                "YX-LOOP-"
                + time.strftime("%Y%m%d")
                + "-"
                + secrets.token_hex(3).upper()
            )
            _stream_temp_wav_and_delete(self, tmp_path, "yexi_loop.wav", cert_id)

        elif path == "/api/ear_profile":
            if not require_login(self, "保存听觉图鉴结果"):
                return
            data = read_body(self)
            arch_id = str(data.get("archetype_id") or "").strip()
            if not arch_id or not re.match(r"^[A-Za-z0-9_-]{1,32}$", arch_id):
                self.send_json({"error": "无效耳朵档案编号"}, 400)
                return
            tracks = map_client_tracks(data.get("tracks") or [])
            if not tracks:
                self.send_json({"error": "档案缺少可用声轨"}, 400)
                return

            raw_scores = (
                data.get("scores") if isinstance(data.get("scores"), dict) else {}
            )
            clean_scores = {}
            for sk in ("warmth", "crisp", "space", "nature", "immersion"):
                try:
                    sv = int(round(float(raw_scores.get(sk, 50))))
                except (TypeError, ValueError):
                    sv = 50
                clean_scores[sk] = max(0, min(100, sv))

            raw_intent = (
                data.get("intent") if isinstance(data.get("intent"), dict) else {}
            )
            clean_intent = {
                "scene": str(raw_intent.get("scene") or "rain")[:24],
                "mood": str(raw_intent.get("mood") or "sleep")[:24],
                "warmth": str(raw_intent.get("warmth") or "warm")[:24],
                "dynamics": str(raw_intent.get("dynamics") or "steady")[:24],
            }

            clean_tracks = [
                {
                    "path": os.path.basename(t["rel"]),
                    "weight": round(t["weight"], 3),
                    "pan": round(t["pan"], 3),
                    "mode": t["mode"],
                    "density": round(t["density"], 3),
                }
                for t in tracks
            ]

            profile = {
                "archetype_id": arch_id,
                "archetype_name": str(
                    data.get("archetype_name") or "夜息聆听者"
                ).strip()[:24],
                "tagline": str(data.get("tagline") or "").strip()[:80],
                "icon": str(data.get("icon") or "☾").strip()[:8],
                "scores": clean_scores,
                "intent": clean_intent,
                "tracks": clean_tracks,
                "prompt": str(data.get("prompt") or "").strip()[:100],
                "updated_at": int(time.time()),
            }

            store = _recipe_store(current_user(self), self)
            store.write("ear_profile.json", profile)
            memory.save_preferences(clean_intent, store)
            self.send_json({"ok": True, "ear_profile": profile})

        elif path == "/api/queue_state":
            user = current_user(self)
            if not user:
                self.send_json({"error": "游客队列仅保存在本地浏览器"}, 401)
                return
            data = read_body(self)
            raw_state = (
                data.get("state") if isinstance(data.get("state"), dict) else data
            )
            last_good = str(raw_state.get("last_good_id") or "").strip()[:48]
            active_ids = []
            for aid in (raw_state.get("active_ids") or [])[:12]:
                s = str(aid or "").strip()[:48]
                if s and s not in active_ids:
                    active_ids.append(s)
            scores = {}
            raw_scores = raw_state.get("scores")
            if isinstance(raw_scores, dict):
                for k, v in list(raw_scores.items())[:30]:
                    sk = str(k or "").strip()[:48]
                    if not sk:
                        continue
                    try:
                        scores[sk] = round(_clamp(float(v), -50.0, 200.0), 2)
                    except (TypeError, ValueError):
                        pass
            real_skips = {}
            raw_skips = raw_state.get("real_skips")
            if isinstance(raw_skips, dict):
                for k, v in list(raw_skips.items())[:30]:
                    sk = str(k or "").strip()[:48]
                    if not sk:
                        continue
                    try:
                        real_skips[sk] = max(0, min(50, int(v)))
                    except (TypeError, ValueError):
                        pass
            clean_state = {
                "last_good_id": last_good,
                "active_ids": active_ids,
                "scores": scores,
                "real_skips": real_skips,
                "updated_at": int(time.time()),
            }
            memory.DbStore(user["id"]).write("queue_state.json", clean_state)
            self.send_json({"ok": True, "state": clean_state})

        elif path == "/api/feedback":
            data = read_body(self)
            fb = data.get("feedback", "")
            seconds = int(data.get("seconds", 30))

            # 登录用户存自己的库，游客按客户端 ID 隔离；记忆和临时会话按人隔离
            user = current_user(self)
            sess = _get_session(self, user)
            items = sess.get("items") or []
            intent = sess.get("intent") or {}
            store = _recipe_store(user, self)

            say_text = sess.get("say") or str(data.get("say", ""))

            if fb in ("满意", "", "like"):
                mapped = map_client_items(data.get("items"))
                saved_items = mapped if mapped else items
                memory.save_preferences(intent, store)
                memory.save_good_recipe(
                    say_text, intent, [[p, round(w, 3)] for p, w in saved_items], store
                )
                self.send_json({"ok": True, "saved": "good"})
                return

            if not items:
                items = map_client_items(data.get("items"))
            if not items:
                self.send_json({"error": "还没有可调整的声轨"}, 400)
                return

            ok_resv, resv, quota_snap = _reserve_generation_quota(self)
            if not ok_resv:
                _quota_exhausted(self.send_json, quota_snap)
                return

            try:
                if not resv.get("unlocked"):
                    allowed_rels = set(sound_catalog.relpaths_for(False))
                    filtered_items = [(p, w) for p, w in items if p in allowed_rels]
                    if filtered_items:
                        items = filtered_items
                    else:
                        items = executor.pick(intent, list(allowed_rels))

                memory.save_bad_case(
                    say_text, fb, [[p, round(w, 3)] for p, w in items], store
                )
                new_items, notes = ft.apply_feedback(fb, items)
                mix, sr = render(new_items, seconds)
                ok_commit, commit_err = _commit_generation_quota(resv)
                if not ok_commit:
                    if commit_err == "transient":
                        self.send_json({"ok": False, "error": "支付核销确认超时，未扣除次数，请稍后重试"}, 503)
                    else:
                        _quota_exhausted(self.send_json, _get_quota_status(self, user=user))
                    return

                aid = _put_temp_audio(mix, sr, owner_key=_session_key(self, user))
                quota_info = _get_quota_status(self, user=user)
                _set_session(self, user, items=new_items, last_audio_id=aid)

                self.send_json(
                    {
                        "ok": True,
                        "notes": notes,
                        "items": [
                            {"path": os.path.basename(p), "weight": round(w, 2)}
                            for p, w in new_items
                            if w > 0
                        ],
                        "audio": "/api/audio?id=" + aid,
                        "quota": quota_info,
                        "consumed_from": resv.get("source", ""),
                    }
                )
            finally:
                if not resv.get("settled"):
                    _refund_generation_quota(resv)

        elif path == "/api/feedback_submit":
            # 意见箱：允许游客提交（不强制登录，约 30% 用户会因要登录而放弃）
            data = read_body(self)
            category = str(data.get("category") or "suggestion").strip()
            if category not in ("bug", "suggestion", "other"):
                category = "other"
            content = str(data.get("content") or "").strip()
            if not content:
                self.send_json({"error": "请写点你想说的"}, 400)
                return
            if len(content) > 1000:
                self.send_json({"error": "最多 1000 个字，长话短说～"}, 400)
                return
            contact = str(data.get("contact") or "").strip()
            if len(contact) > 120:
                contact = contact[:120]
            user = current_user(self)
            saved = auth_db.add_feedback(_voter_key(self, user), category, content, contact)
            self.send_json({"ok": True, "id": saved["id"]})

        elif path == "/api/feedback/list":
            if not _admin_ok(self):
                self.send_json({"error": "口令不对"}, 401)
                return
            status = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("status") or [None])[0]
            items = auth_db.list_feedback(limit=200, status=status)
            self.send_json({"ok": True, "items": items})

        elif path == "/api/feedback/status":
            if not _admin_ok(self):
                self.send_json({"error": "口令不对"}, 401)
                return
            data = read_body(self)
            fid = str(data.get("id") or "").strip()
            status = str(data.get("status") or "").strip()
            if status not in ("open", "done"):
                self.send_json({"error": "无效状态"}, 400)
                return
            if not auth_db.set_feedback_status(fid, status):
                self.send_json({"error": "没找到这条反馈"}, 404)
                return
            self.send_json({"ok": True})

        elif path == "/api/feedback/delete":
            if not _admin_ok(self):
                self.send_json({"error": "口令不对"}, 401)
                return
            data = read_body(self)
            fid = str(data.get("id") or "").strip()
            if not auth_db.delete_feedback(fid):
                self.send_json({"error": "没找到这条反馈"}, 404)
                return
            self.send_json({"ok": True})

        elif path == "/api/admin/bind_phone":
            if not _admin_ok(self):
                self.send_json({"error": "口令不对"}, 401)
                return
            data = read_body(self)
            ok, msg, masked = auth_db.admin_bind_phone(
                data.get("username", ""), data.get("phone", "")
            )
            self.send_json(
                {"ok": ok, "message": msg, "phone_masked": masked},
                200 if ok else 400,
            )

        else:
            self.send_json({"error": "not found"}, 404)

    def log_message(self, fmt, *args):
        # 安静一点，只打印关键行
        pass


def _start_cache_janitor():
    def _loop():
        while True:
            time.sleep(900)
            try:
                _prune_play_cache()
                _prune_web_asset_cache()
                with _STATE_LOCK:
                    _prune_temp_audio_locked()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="yexi-cache-janitor", daemon=True)
    t.start()


class YexiHTTPServer(ThreadingHTTPServer):
    """有界并发线程的 HTTP 服务：防突发流量与慢连接无限创建线程拖垮小内存 ECS。"""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    max_concurrent_requests = max(
        8, int(os.environ.get("YEXI_MAX_CONCURRENT_REQUESTS", "64") or 64)
    )

    def __init__(self, server_address, RequestHandlerClass, max_concurrent_requests=None):
        if max_concurrent_requests is not None:
            self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self._conn_sem = threading.BoundedSemaphore(self.max_concurrent_requests)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=False):
            body = json.dumps(
                {"ok": False, "error": "服务器当前比较繁忙，请稍后再试", "busy": True},
                ensure_ascii=False,
            ).encode("utf-8")
            resp = (
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"Retry-After: 3\r\n"
                b"Connection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            try:
                request.settimeout(0.2)
                request.sendall(resp)
                try:
                    request.shutdown(1)  # socket.SHUT_WR：让客户端完整读完 503，避免 Windows 立即发 RST
                except OSError:
                    pass
                try:
                    request.recv(4096)
                except OSError:
                    pass
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


if __name__ == "__main__":
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(PLAY_DIR, exist_ok=True)
    os.makedirs(WEB_ASSET_DIR, exist_ok=True)
    os.makedirs(PUBLISHED_AUDIO_DIR, exist_ok=True)
    _prune_play_cache()
    _prune_web_asset_cache()
    _start_cache_janitor()
    # 支付配置自检：缺 key 时喊出来，但不阻断听声服务
    pay.startup_check()
    lineage.cleanup()
    # 部署平台要求监听 0.0.0.0，本机开发这样也能访问
    print("夜息已启动：http://0.0.0.0:" + str(PORT), flush=True)
    server = YexiHTTPServer(("0.0.0.0", PORT), Handler)
    server.serve_forever()
