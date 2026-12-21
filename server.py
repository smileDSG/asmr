# 轻量后端 API + 静态页面：一个端口同时服务前后端
# key 只在这个文件所在的服务端读取，绝不发给浏览器
# 只用标准库 http.server，不装 Flask

import json
import hashlib
import mimetypes
import os
import random
import re
import secrets
import time
import urllib.parse

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import understanding_brain
import sound_catalog
import 素材执行层 as executor
import feedback_translate as ft
import memory_system as memory
import auth_db
import input_guard

# 部署平台通过 PORT 环境变量注入端口，本机开发默认 8000
PORT = int(os.environ.get("PORT", "8000"))
BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, "agent_output")
SITE_DIR = os.path.join(BASE, "product_site")


def serve_static(handler, path):
    # 只服务 product_site 里的文件；API 路径不在这里处理
    if path == "/" or path == "":
        path = "/home.html"
    rel = urllib.parse.unquote(path).lstrip("/")
    full = os.path.normpath(os.path.join(SITE_DIR, rel))
    # 防路径穿越：解析后必须仍在 SITE_DIR 里面
    if not full.startswith(os.path.abspath(SITE_DIR) + os.sep):
        handler.send_json({"error": "forbidden"}, 403)
        return
    if not os.path.isfile(full):
        handler.send_json({"error": "not found"}, 404)
        return
    with open(full, "rb") as f:
        body = f.read()
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    if ctype.startswith("text/") or "javascript" in ctype or "json" in ctype:
        ctype += "; charset=utf-8"
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    raw = handler.rfile.read(length).decode("utf-8")
    return json.loads(raw)


def current_user(handler):
    # 从 Authorization: Bearer <token> 识别登录用户，未登录返回 None（游客）
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    return auth_db.user_from_token(auth[7:].strip())


def get_token(handler):
    auth = handler.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else ""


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
    handler.send_json({
        "error": "登录后才能" + what + "，游客可以先听听看",
        "need_login": True
    }, 401)


def get_user_memory(user):
    # 登录用户从数据库读记忆；游客读本地 JSON
    store = _recipe_store(user)
    ep = store.read("ear_profile.json")
    ear_profile = ep if isinstance(ep, dict) and ep.get("archetype_id") else None
    if user:
        # 键名要和 memory_system 写入时一致，都带 .json，否则读出来永远是空
        return {
            "preferences": auth_db.load_memory(user["id"], "preferences.json").get("counts", {}),
            "good_count": len(auth_db.load_memory(user["id"], "good_recipes.json").get("recipes", [])),
            "bad_count": len(auth_db.load_memory(user["id"], "bad_cases.json").get("cases", [])),
            "ear_profile": ear_profile,
        }
    pref = memory.read_file("preferences.json")
    good = memory.read_file("good_recipes.json")
    bad = memory.read_file("bad_cases.json")
    return {
        "preferences": pref.get("counts", {}),
        "good_count": len(good.get("recipes", [])),
        "bad_count": len(bad.get("cases", [])),
        "ear_profile": ear_profile,
    }


def _good_recipes_store(user):
    """AI 配声收藏存在 good_recipes.json；登录用户走数据库，游客走本机。"""
    return memory.DbStore(user["id"]) if user else memory.FileStore()


def _normalize_good_items(items):
    """把 [[path, weight], ...] 或 [{path, weight...}] 统一成前端要的对象格式。"""
    out = []
    for it in (items or []):
        if isinstance(it, (list, tuple)) and len(it) >= 2:
            name = os.path.basename(str(it[0]))
            weight = it[1]
            out.append({
                "path": name,
                "weight": round(float(weight), 3),
                "pan": 0,
                "mode": "loop",
                "density": 0.4,
            })
        elif isinstance(it, dict) and it.get("path"):
            out.append({
                "path": os.path.basename(str(it["path"])),
                "weight": round(float(it.get("weight", 0.5)), 3),
                "pan": float(it.get("pan", 0)),
                "mode": it.get("mode", "loop"),
                "density": float(it.get("density", 0.4)),
            })
    return out


def _list_good_recipes(user, limit=20):
    """把 AI 配声里收藏过的配方列出来，供"我的"页展示。
    每条带一个稳定 key（内容哈希），用于删除。"""
    store = _good_recipes_store(user)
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
        key_src = say + "|" + ",".join(i["path"] + ":" + str(i["weight"]) for i in items)
        key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:12]
        out.append({
            "key": key,
            "title": say[:36] or "AI 配的一段夜色",
            "say": say,
            "scene": r.get("scene") or "",
            "items": items,
        })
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


def _get_user_agent_context(user):
    # 为多轮 Agent 提取耳朵档案、口味统计、满意配方与历史避雷（均带 .json 后缀）
    store = _recipe_store(user)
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
    if isinstance(pref, dict) and isinstance(pref.get("counts"), dict) and pref["counts"]:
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
    if isinstance(good, dict) and isinstance(good.get("recipes"), list) and good["recipes"]:
        good_list = []
        for r in good["recipes"][-3:]:
            if not isinstance(r, dict):
                continue
            good_list.append({
                "say": str(r.get("say") or "")[:60],
                "scene": str(r.get("scene") or ""),
                "tracks": _extract_track_names(r.get("items")),
            })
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


def _load_stereo_resampled(path, sr):
    import numpy as np
    data, file_sr = executor.read_audio(path)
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
        rms_vals = np.sqrt(np.mean(blocks ** 2, axis=(1, 2)))
    else:
        rms_vals = np.array([float(np.sqrt(np.mean(seg ** 2)))], dtype="float32")
    active = rms_vals[rms_vals >= 0.0002]
    if len(active) == 0:
        active_rms = float(np.sqrt(np.mean(seg ** 2)))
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
    data = _load_stereo_resampled(path, sr)
    out = np.zeros((frames, 2), dtype="float32")
    if len(data) == 0 or frames <= 0:
        return out

    bucket_len = max(1, int(sr * 2.0))
    n_buckets = max(1, len(data) // bucket_len)
    bucket_rms = []
    for idx in range(n_buckets):
        chunk = data[idx * bucket_len:(idx + 1) * bucket_len]
        bucket_rms.append(float(np.sqrt(np.mean(chunk ** 2))))
    med_rms = float(np.median(bucket_rms)) if bucket_rms else 0.0
    active_starts = [i * bucket_len for i, r in enumerate(bucket_rms) if r >= max(0.002, med_rms * 0.65)]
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
            seg = data[src_start:src_start + actual_len].copy()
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

        out[pos:pos + actual_len] += seg
        gap_frames = int(sr * rng.uniform(min_gap_s, max_gap_s))
        pos += actual_len + gap_frames

    cal_gain = _calc_active_rms_gain(data, sr)
    return out * cal_gain


def render(items, seconds):
    # 按配比、恒定响度对齐与声像拼一段真正首尾无缝闭合的成品，零音质处理
    import numpy as np
    sr = 44100
    frames = int(sr * seconds)
    xfade = min(int(sr * 1.5), frames // 6)
    render_frames = frames + xfade
    mix = np.zeros((render_frames, 2), dtype="float32")
    active_count = sum(1 for raw in items if _normalize_track_spec(raw)["rel"] and _normalize_track_spec(raw)["weight"] > 0)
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
    if xfade > 64 and len(mix) >= frames + xfade:
        theta = np.linspace(0.0, np.pi * 0.5, xfade, dtype="float32")[:, None]
        tail = mix[frames:frames + xfade].copy()
        head = mix[:xfade].copy()
        mix = mix[:frames].copy()
        mix[:xfade] = head * np.sin(theta) + tail * np.cos(theta)
    else:
        mix = mix[:frames]

    mix_rms = float(np.sqrt(np.mean(mix ** 2))) if len(mix) > 0 else 0.0
    if mix_rms > 1e-6:
        mix_gain = _clamp(0.025 / mix_rms, 0.25, 4.0)
        mix_peak = float(np.max(np.abs(mix)))
        if mix_peak > 1e-6 and mix_peak * mix_gain > 0.85:
            mix_gain = max(0.20, 0.85 / mix_peak)
        mix = mix * mix_gain

    peak = float(np.max(np.abs(mix))) if len(mix) > 0 else 0.0
    if peak > 0.95:
        mix = mix * (0.95 / peak)
    return mix, sr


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
PLAY_SECONDS = 60   # 场景卡/播放页用 60 秒循环基底，前端 loop 播放
MAX_PLAY_CACHE_FILES = 50   # 最多保留最近使用的 50 个 WAV 缓存（约 500MB），防云服务器爆盘


def _prune_play_cache():
    try:
        files = []
        for fn in os.listdir(PLAY_DIR):
            if not fn.endswith(".wav"):
                continue
            fp = os.path.join(PLAY_DIR, fn)
            if os.path.isfile(fp):
                files.append((os.path.getmtime(fp), fp))
        if len(files) <= MAX_PLAY_CACHE_FILES:
            return
        files.sort(key=lambda x: x[0])
        for _, fp in files[:len(files) - MAX_PLAY_CACHE_FILES]:
            try:
                os.remove(fp)
            except OSError:
                pass
    except OSError:
        pass


def play_file(items, seconds=PLAY_SECONDS):
    # 配方按内容与时长取哈希做文件名：同样的配比复用同一个文件，多人并发不串音
    os.makedirs(PLAY_DIR, exist_ok=True)
    parts = []
    for raw in items:
        spec = _normalize_track_spec(raw)
        base = os.path.basename(spec["rel"])
        if spec["mode"] == "loop" and abs(spec["pan"]) < 1e-4 and abs(spec["density"] - 0.4) < 1e-4:
            parts.append("%s:%.3f" % (base, spec["weight"]))
        else:
            parts.append("%s:%.3f:%.2f:%s:%.2f" % (
                base, spec["weight"], spec["pan"], spec["mode"], spec["density"]
            ))
    key = "v3|%d|" % int(seconds) + "|".join(parts)
    name = hashlib.md5(key.encode("utf-8")).hexdigest()[:16] + ".wav"
    path = os.path.join(PLAY_DIR, name)
    if os.path.exists(path):
        try:
            os.utime(path, None)
        except OSError:
            pass
    else:
        mix, sr = render(items, seconds)
        executor.write_wav(path, mix, sr)
        _prune_play_cache()
    return name, path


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


def map_client_tracks(raw_items):
    # 把前端传入的声轨列表（含 weight / pan / mode / density）映射并校验到白名单
    if not isinstance(raw_items, list):
        return []
    mapped = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        rel = find_relpath(os.path.basename(str(it.get("path", ""))))
        if not rel:
            continue
        spec = _normalize_track_spec({
            "rel": rel,
            "weight": it.get("weight", 0),
            "pan": it.get("pan", 0.0),
            "mode": it.get("mode", "loop"),
            "density": it.get("density", 0.4),
        })
        if spec["weight"] > 0:
            mapped.append(spec)
    return mapped


def _recipe_store(user):
    return memory.DbStore(user["id"]) if user else memory.FileStore()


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
            {"path": "母带_城市夜雨_CC0.mp3", "weight": 0.6, "pan": 0.0, "mode": "loop", "density": 0.4},
            {"path": "柔和雨.hq.mp3", "weight": 0.4, "pan": -0.2, "mode": "loop", "density": 0.4},
        ],
    },
    "r2": {
        "title": "雨打树叶",
        "author": "夜息",
        "items": [
            {"path": "备选_大雨打树叶_CC0.mp3", "weight": 0.7, "pan": -0.25, "mode": "loop", "density": 0.4},
            {"path": "母带_城市夜雨_CC0.mp3", "weight": 0.3, "pan": 0.1, "mode": "loop", "density": 0.4},
        ],
    },
    "r3": {
        "title": "远海放空",
        "author": "夜息",
        "items": [
            {"path": "海浪_远海.hq.mp3", "weight": 0.7, "pan": 0.0, "mode": "loop", "density": 0.4},
            {"path": "海浪_黑海.hq.mp3", "weight": 0.3, "pan": -0.22, "mode": "loop", "density": 0.4},
        ],
    },
    "r4": {
        "title": "夏夜虫鸣",
        "author": "夜息",
        "items": [
            {"path": "虫鸣.hq.mp3", "weight": 0.5, "pan": -0.4, "mode": "intermittent", "density": 0.55},
            {"path": "夜风.hq.mp3", "weight": 0.5, "pan": 0.35, "mode": "loop", "density": 0.4},
        ],
    },
    "r5": {
        "title": "山涧溪流",
        "author": "夜息",
        "items": [
            {"path": "溪流.hq.mp3", "weight": 0.8, "pan": -0.16, "mode": "loop", "density": 0.4},
            {"path": "雨中低鸣.hq.mp3", "weight": 0.2, "pan": 0.16, "mode": "loop", "density": 0.4},
        ],
    },
    "r6": {
        "title": "雨夜远雷",
        "author": "夜息",
        "items": [
            {"path": "母带_城市夜雨_CC0.mp3", "weight": 0.7, "pan": 0.0, "mode": "loop", "density": 0.4},
            {"path": "远雷.hq.mp3", "weight": 0.35, "pan": 0.48, "mode": "intermittent", "density": 0.3},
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


def _format_public_post(post, viewer_user, voter_votes, fork_counts, vote_counts, force_unlock=False):
    pid = post["id"]
    is_mine = bool(viewer_user and post.get("user_id") and viewer_user["id"] == post.get("user_id"))
    starred_by_me = (pid, "borrow") in voter_votes
    policy = post.get("remix_policy") or "star_to_fork"
    if policy not in auth_db.VALID_REMIX_POLICIES:
        policy = "star_to_fork"
    unlocked = bool(force_unlock or is_mine or policy == "open" or (policy == "star_to_fork" and starred_by_me))
    items_raw = post.get("items") or []
    lead_path = os.path.basename(items_raw[0].get("path", "")) if items_raw else ""
    lead_meta = sound_catalog.BY_FILENAME.get(lead_path) if lead_path else None
    raw_counts = vote_counts.get(pid) or {}
    counts = {k: max(0, int(raw_counts.get(k, 0) or 0)) for k in auth_db.ALLOWED_VOTE_TAGS}

    out = {
        "id": pid,
        "title": post.get("title") or "我的夜息声景",
        "author": post.get("author") or "深夜旅人",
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
        # 配比没解锁时，连"打底的是哪段素材"也不给，只给封面图和主色（够渲染卡片）
        "lead_path": lead_path if unlocked else "",
        "cover_img": (lead_meta or {}).get("img") or "",
        "cover_accent": (lead_meta or {}).get("accent") or "",
        "items": items_raw if unlocked else [],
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


# 按登录用户或客户端 ID 隔离会话状态，避免多人并发串音与串记忆（最多保留 500 份）
SESSIONS = {}


def _get_session(handler, user=None):
    if user is None:
        user = current_user(handler)
    if user and user.get("id"):
        key = "u:" + str(user["id"])
    else:
        cid = (handler.headers.get("X-Yexi-Client", "") or "").strip()
        if cid and re.match(r"^[A-Za-z0-9_-]{1,40}$", cid):
            key = "c:" + cid
        else:
            ip = handler.client_address[0] if handler.client_address else "local"
            key = "ip:" + str(ip)
    st = SESSIONS.get(key)
    if st is None:
        if len(SESSIONS) >= 500:
            oldest_k = min(SESSIONS, key=lambda k: SESSIONS[k].get("ts", 0))
            SESSIONS.pop(oldest_k, None)
        st = {"intent": None, "items": [], "say": "", "last_audio_name": "", "preview_audio_name": "", "ts": time.time()}
        SESSIONS[key] = st
    else:
        st["ts"] = time.time()
    return st


class Handler(BaseHTTPRequestHandler):
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Yexi-Client")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_audio(self, data, sr):
        import io
        buf = io.BytesIO()
        executor.write_wav(buf, data, sr)
        body = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Yexi-Client")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        print("[GET] " + path, flush=True)
        if path == "/api/me":
            user = current_user(self)
            self.send_json({"logged_in": user is not None,
                            "username": user["username"] if user else ""})

        elif path == "/api/memory":
            self.send_json(get_user_memory(current_user(self)))
        elif path == "/api/ear_profile":
            if not require_login(self, "开启听觉图鉴"):
                return
            prof = _recipe_store(current_user(self)).read("ear_profile.json")
            valid = prof if isinstance(prof, dict) and prof.get("archetype_id") else None
            self.send_json({"ear_profile": valid})
        elif path == "/api/queue_state":
            user = current_user(self)
            if not user:
                self.send_json({"logged_in": False, "state": None})
                return
            st = memory.DbStore(user["id"]).read("queue_state.json")
            self.send_json({"logged_in": True, "state": st if isinstance(st, dict) else {}})
        elif path == "/api/catalog":
            self.send_json({"total": len(sound_catalog.ALL_SOUNDS), "items": sound_catalog.ALL_SOUNDS})
        elif path == "/api/community_votes":
            user = current_user(self)
            voter_key = _voter_key(self, user)
            voter_votes = auth_db.get_voter_votes(voter_key)
            self.send_json({
                "votes": auth_db.get_all_vote_counts(),
                "my_votes": {f"{pid}:{tag}": True for pid, tag in voter_votes},
            })
        elif path == "/api/community_posts":
            viewer = current_user(self)
            voter_key = _voter_key(self, viewer)
            voter_votes = auth_db.get_voter_votes(voter_key)
            fork_counts = auth_db.get_fork_counts_map()
            vote_counts = auth_db.get_all_vote_counts()
            posts = auth_db.list_community_posts_raw(100)
            comment_counts = auth_db.get_comment_counts()
            formatted = [
                _format_public_post(p, viewer, voter_votes, fork_counts, vote_counts)
                for p in posts
            ]
            for fp in formatted:
                fp["comment_count"] = comment_counts.get(fp["id"], 0)
            self.send_json({"posts": formatted})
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
            self.send_json({
                "ok": True,
                "post": _format_public_post(post, viewer, voter_votes, fork_counts, vote_counts),
                "forks": [
                    _format_public_post(f, viewer, voter_votes, fork_counts, vote_counts)
                    for f in forks
                ],
            })
        elif path == "/api/comments":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pid = str(qs.get("post_id", [""])[0]).strip()
            comments = auth_db.list_comments(pid)
            self.send_json({"ok": True, "comments": comments})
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

            my_posts = [
                _format_public_post(p, user, voter_votes, fork_counts, vote_counts, force_unlock=True)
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
                        _format_public_post(p, user, voter_votes, fork_counts, vote_counts)
                    )

            store = _recipe_store(user)
            custom_obj = store.read("custom_recipes.json")
            custom_recipes = custom_obj.get("recipes", []) if isinstance(custom_obj, dict) else []
            if not isinstance(custom_recipes, list):
                custom_recipes = []
            ep = store.read("ear_profile.json")
            valid_ep = ep if isinstance(ep, dict) and ep.get("archetype_id") else None

            # AI 配声里点过「收藏配方」的，列出来放进"我的"页
            ai_recipes = _list_good_recipes(user, limit=20)

            self.send_json({
                "logged_in": user is not None,
                "username": user["username"] if user else "",
                "stats": hub["stats"],
                "my_posts": my_posts,
                "starred_posts": starred_posts,
                "starred_builtin_ids": starred_builtin_ids,
                "custom_recipes": custom_recipes,
                "ai_recipes": ai_recipes,
                "ear_profile": valid_ep,
                "memory": get_user_memory(user),
            })
        elif path == "/api/recipes":
            store = _recipe_store(current_user(self))
            data_obj = store.read("custom_recipes.json")
            recipes = data_obj.get("recipes", []) if isinstance(data_obj, dict) else []
            if not isinstance(recipes, list):
                recipes = []
            self.send_json({"recipes": recipes})
        elif path == "/api/good_recipes":
            # agent 里点过「收藏配方」的满意配方，给 DIY 页「AI 帮你配」展示
            store = _recipe_store(current_user(self))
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
                            p, w = it.get("path") or it.get("rel"), it.get("weight", 1.0)
                        else:
                            continue
                        try:
                            weight = float(w)
                        except (TypeError, ValueError):
                            weight = 1.0
                        if weight <= 0:
                            continue
                        clean_items.append({
                            "path": os.path.basename(str(p or "").strip()),
                            "weight": round(weight, 3),
                        })
                    if not clean_items:
                        continue
                    goods.append({
                        "say": str(r.get("say") or ""),
                        "scene": r.get("scene") or "",
                        "items": clean_items,
                    })
            self.send_json({"recipes": goods})
        elif path == "/api/audio":
            st = _get_session(self)
            aname = st.get("last_audio_name") or ""
            fpath = os.path.join(PLAY_DIR, aname) if aname else ""
            if fpath and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_json({"error": "还没有音频"}, 404)
        elif path == "/api/preview_audio":
            st = _get_session(self)
            pname = st.get("preview_audio_name") or ""
            fpath = os.path.join(PLAY_DIR, pname) if pname else ""
            if fpath and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_json({"error": "还没有试听音频"}, 404)
        elif path == "/api/asset":
            # 供前端多轨实时混音器直接拉取 CC0 原声素材（只允许库内白名单文件）
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = qs.get("name", [""])[0]
            if not name or "/" in name or "\\" in name or ".." in name:
                self.send_json({"error": "无效素材名"}, 400)
                return
            rel = find_relpath(name)
            if not rel:
                self.send_json({"error": "素材不在白名单"}, 404)
                return
            fpath = os.path.join(BASE, rel)
            if not os.path.exists(fpath):
                self.send_json({"error": "素材文件缺失"}, 404)
                return
            with open(fpath, "rb") as f:
                body = f.read()
            total = len(body)
            ext = os.path.splitext(rel)[1].lower()
            ctype = "audio/wav" if ext == ".wav" else ("audio/ogg" if ext == ".ogg" else "audio/mpeg")
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes=") and "," not in rng:
                spec = rng[6:].strip()
                parts = spec.split("-", 1)
                if len(parts) == 2:
                    try:
                        if parts[0] == "":
                            suffix = int(parts[1])
                            start = max(0, total - suffix)
                            end = total - 1
                        else:
                            start = int(parts[0])
                            end = int(parts[1]) if parts[1] != "" else total - 1
                        end = min(end, total - 1)
                        if 0 <= start <= end < total:
                            chunk = body[start:end + 1]
                            self.send_response(206)
                            self.send_header("Content-Type", ctype)
                            self.send_header("Access-Control-Allow-Origin", "*")
                            self.send_header("Accept-Ranges", "bytes")
                            self.send_header("Cache-Control", "public, max-age=86400")
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(len(chunk)))
                            self.end_headers()
                            self.wfile.write(chunk)
                            return
                        else:
                            self.send_response(416)
                            self.send_header("Access-Control-Allow-Origin", "*")
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.end_headers()
                            return
                    except ValueError:
                        pass
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/play_audio":
            # 稳定播放文件：按名字取，真正支持 Range 请求（拖动/循环不重载卡顿）
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = qs.get("name", [""])[0]
            if not name or "/" in name or "\\" in name or ".." in name:
                self.send_json({"error": "无效音频名"}, 400)
                return
            fpath = os.path.join(PLAY_DIR, name)
            if not os.path.exists(fpath):
                self.send_json({"error": "音频不存在"}, 404)
                return
            with open(fpath, "rb") as f:
                body = f.read()
            total = len(body)
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes=") and "," not in rng:
                spec = rng[6:].strip()
                parts = spec.split("-", 1)
                if len(parts) == 2:
                    try:
                        if parts[0] == "":
                            suffix = int(parts[1])
                            start = max(0, total - suffix)
                            end = total - 1
                        else:
                            start = int(parts[0])
                            end = int(parts[1]) if parts[1] != "" else total - 1
                        end = min(end, total - 1)
                        if 0 <= start <= end < total:
                            chunk = body[start:end + 1]
                            self.send_response(206)
                            self.send_header("Content-Type", "audio/wav")
                            self.send_header("Access-Control-Allow-Origin", "*")
                            self.send_header("Accept-Ranges", "bytes")
                            self.send_header("Cache-Control", "public, max-age=86400")
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(len(chunk)))
                            self.end_headers()
                            self.wfile.write(chunk)
                            return
                        else:
                            self.send_response(416)
                            self.send_header("Access-Control-Allow-Origin", "*")
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.end_headers()
                            return
                    except ValueError:
                        pass
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(body)
        else:
            # 非 API 路径交给静态文件服务：前端页面、图片、js/css 都从这里出
            serve_static(self, path)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        print("[POST] " + path, flush=True)

        if path == "/api/register":
            data = read_body(self)
            ok, msg, code = auth_db.register_with_recovery(data.get("username", ""), data.get("password", ""))
            self.send_json({"ok": ok, "message": msg, "recovery_code": code}, 200 if ok else 400)

        elif path == "/api/reset_password":
            data = read_body(self)
            ok, msg, next_code = auth_db.reset_password_with_recovery(
                data.get("username", ""),
                data.get("recovery_code", ""),
                data.get("new_password", ""),
            )
            self.send_json({"ok": ok, "message": msg, "recovery_code": next_code}, 200 if ok else 400)

        elif path == "/api/recovery_code/rotate":
            user = require_login(self, "生成账号恢复码")
            if not user:
                return
            code = auth_db.rotate_recovery_code(user["id"])
            self.send_json({"ok": True, "recovery_code": code})

        elif path == "/api/login":
            data = read_body(self)
            user, msg = auth_db.login(data.get("username", ""), data.get("password", ""))
            if not user:
                self.send_json({"ok": False, "message": msg}, 401)
                return
            token = auth_db.create_session(user["id"])
            self.send_json({"ok": True, "token": token, "username": user["username"]})

        elif path == "/api/logout":
            auth_db.logout(get_token(self))
            self.send_json({"ok": True})

        elif path == "/api/migrate":
            # 注册/登录后：把游客本机档案并进账号（各取并集，不丢数据）
            user = current_user(self)
            if not user:
                self.send_json({"error": "请先登录"}, 401)
                return
            db_store = memory.DbStore(user["id"])
            file_store = memory.FileStore()
            # 四类记忆分别合并
            for name, key in [("preferences.json", "counts"),
                              ("good_recipes.json", "recipes"),
                              ("bad_cases.json", "cases"),
                              ("custom_recipes.json", "recipes")]:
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
                    existing_ids = {it.get("id") for it in items if isinstance(it, dict) and it.get("id")}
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

        elif path == "/api/agent_chat":
            data = read_body(self)
            say = str(data.get("say") or "").strip()[:300]
            if not say:
                self.send_json({"error": "说说你此刻想要什么声音吧"}, 400)
                return

            # 边界门禁：只让声音需求进模型，越界问题直接给固定引导，不花模型调用
            has_context = bool(data.get("current_tracks")) or bool(data.get("history")) or bool(data.get("initial_prompt"))
            allowed, guard_reason = input_guard.check(say, has_context=has_context)
            if not allowed:
                print("[guard] 拦截 " + guard_reason + "：" + say[:40], flush=True)
                reply, suggestions = input_guard.refusal(guard_reason)
                self.send_json({
                    "ok": False,
                    "action": "blocked",
                    "reply": reply,
                    "suggestions": suggestions,
                })
                return

            try:
                seconds = max(5, min(60, int(data.get("seconds", 30) or 30)))
            except (TypeError, ValueError):
                seconds = 30

            clean_current = map_client_tracks(data.get("current_tracks") or [])
            current_for_brain = [{
                "path": os.path.basename(t["rel"]),
                "weight": round(t["weight"], 2),
                "pan": round(t["pan"], 2),
                "mode": t["mode"],
                "density": round(t["density"], 2),
            } for t in clean_current]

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

            ctx = _get_user_agent_context(current_user(self))
            used_profile = ""
            if isinstance(ctx.get("ear_profile"), dict):
                used_profile = str(ctx["ear_profile"].get("archetype_name") or "")

            design, source = understanding_brain.design_soundscape(
                say,
                current_tracks=current_for_brain,
                history=clean_hist,
                user_context=ctx,
                qa_round=qa_round,
                force_compose=force_compose,
                initial_prompt=initial_prompt,
            )

            ai_powered = source in ("Qwen3.8-Flash", "本地模型")

            if design.get("action") == "ask":
                self.send_json({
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
                })
                return

            role_notes = {}
            for raw_t in design.get("tracks") or []:
                if isinstance(raw_t, dict) and raw_t.get("path"):
                    role_notes[os.path.basename(str(raw_t["path"]))] = str(raw_t.get("role_note") or "")

            mapped_tracks = map_client_tracks(design.get("tracks") or [])
            if not mapped_tracks:
                fallback_rel = find_relpath("母带_城市夜雨_CC0.mp3")
                if fallback_rel:
                    mapped_tracks = [_normalize_track_spec({"rel": fallback_rel, "weight": 0.72})]

            aname, _ = play_file(mapped_tracks, seconds)
            st = _get_session(self)
            st["last_audio_name"] = aname
            st["intent"] = design["intent"]
            st["items"] = [(t["rel"], t["weight"]) for t in mapped_tracks]
            st["say"] = design.get("final_prompt") or say

            resp_tracks = []
            for t in mapped_tracks:
                base = os.path.basename(t["rel"])
                resp_tracks.append({
                    "path": base,
                    "weight": round(t["weight"], 2),
                    "pan": round(t["pan"], 2),
                    "mode": t["mode"],
                    "density": round(t["density"], 2),
                    "role_note": role_notes.get(base, ""),
                })

            self.send_json({
                "ok": True,
                "action": "compose",
                "source": source,
                "ai_powered": ai_powered,
                "title": design["title"],
                "reply": design["reply"],
                "final_prompt": design.get("final_prompt", ""),
                "collected": design.get("collected", {}),
                "intent": design["intent"],
                "reasoning": design["reasoning"],
                "tracks": resp_tracks,
                "followups": design["followups"],
                "used_profile": used_profile,
                "audio": "/api/play_audio?name=" + aname,
            })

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
                self.send_json({
                    "error": reply,
                    "action": "blocked",
                    "reply": reply,
                    "suggestions": suggestions,
                }, 400)
                return

            intent, source = understanding_brain.understand(say)
            items = executor.pick(intent)
            aname, _ = play_file(items, seconds)
            st = _get_session(self)
            st["intent"] = intent
            st["items"] = items
            st["say"] = say
            st["last_audio_name"] = aname

            self.send_json({
                "source": source,
                "ai_powered": source in ("Qwen3.8-Flash", "本地模型"),
                "scene": intent["scene"],
                "scene_detail": intent["scene_detail"],
                "mood": intent["mood"],
                "warmth": intent["warmth"],
                "dynamics": intent["dynamics"],
                "avoid": intent.get("avoid", []),
                "items": [{"path": os.path.basename(p), "weight": round(w, 2)}
                          for p, w in items if w > 0],
                "audio": "/api/play_audio?name=" + aname
            })

        elif path == "/api/preview":
            # 社区配方试听：直接走按内容哈希的独立音频文件，多人并发彻底不串音
            data = read_body(self)
            seconds = max(5, min(60, int(data.get("seconds", 20) or 20)))
            raw_items = data.get("items", [])
            if not raw_items and data.get("post_id"):
                post = auth_db.get_community_post_raw(str(data.get("post_id")).strip())
                if post:
                    raw_items = post.get("items", [])
            items = map_client_tracks(raw_items)
            if not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            pname, _ = play_file(items, seconds)
            st = _get_session(self)
            st["preview_audio_name"] = pname
            self.send_json({"ok": True, "audio": "/api/play_audio?name=" + pname})

        elif path == "/api/play":
            # 场景卡/播放页：按预设配方（或 post_id）直接出声，不调 Qwen、不依赖 key
            data = read_body(self)
            seconds = int(data.get("seconds", PLAY_SECONDS))
            raw_items = data.get("items", [])
            post = None
            if not raw_items and data.get("post_id"):
                post = auth_db.get_community_post_raw(str(data.get("post_id")).strip())
                if post:
                    raw_items = post.get("items", [])
            items = map_client_tracks(raw_items)
            if not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            name, _ = play_file(items, seconds)
            shown = data.get("title") or (post.get("title") if post else "") or "夜息"
            resp = {
                "ok": True,
                "name": name,
                "audio": "/api/play_audio?name=" + name,
                "title": shown,
            }
            if not post:
                resp["items"] = [{
                    "path": os.path.basename(t["rel"]),
                    "weight": round(t["weight"], 2),
                    "pan": round(t["pan"], 2),
                    "mode": t["mode"],
                    "density": round(t["density"], 2),
                } for t in items if t["weight"] > 0]
            self.send_json(resp)

        elif path == "/api/recipes":
            data = read_body(self)
            raw_tracks = data.get("tracks")
            if raw_tracks is None:
                raw_tracks = data.get("items", [])
            tracks = map_client_tracks(raw_tracks)
            if not tracks:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            title = str(data.get("title") or "我的夜息配方").strip()[:40] or "我的夜息配方"
            rid = str(data.get("id") or "").strip()[:32]
            store = _recipe_store(current_user(self))
            data_obj = store.read("custom_recipes.json")
            recipes = list(data_obj.get("recipes", [])) if isinstance(data_obj, dict) and isinstance(data_obj.get("recipes"), list) else []
            clean_tracks = [{
                "path": os.path.basename(t["rel"]),
                "weight": round(t["weight"], 3),
                "pan": round(t["pan"], 3),
                "mode": t["mode"],
                "density": round(t["density"], 3),
            } for t in tracks]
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
                recipes.insert(0, saved)
            recipes = recipes[:50]
            store.write("custom_recipes.json", {"recipes": recipes})
            self.send_json({"ok": True, "recipe": saved, "recipes": recipes})

        elif path == "/api/recipes/delete":
            data = read_body(self)
            rid = str(data.get("id") or "").strip()
            store = _recipe_store(current_user(self))
            data_obj = store.read("custom_recipes.json")
            old_list = data_obj.get("recipes", []) if isinstance(data_obj, dict) else []
            recipes = [r for r in old_list if isinstance(r, dict) and r.get("id") != rid]
            store.write("custom_recipes.json", {"recipes": recipes})
            self.send_json({"ok": True, "recipes": recipes})

        elif path == "/api/good_recipes/delete":
            data = read_body(self)
            want_key = str(data.get("key") or "").strip()
            store = _good_recipes_store(current_user(self))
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
                    key_src = say + "|" + ",".join(i["path"] + ":" + str(i["weight"]) for i in items)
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
                pid, user["id"], user["username"], body,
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
            if not recipe_id or len(recipe_id) > 32 or not re.match(r"^[A-Za-z0-9_-]+$", recipe_id):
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
            self.send_json(resp)

        elif path == "/api/community_posts":
            if not require_login(self, "把配方发到广场"):
                return
            data = read_body(self)
            raw_tracks = data.get("tracks")
            if raw_tracks is None:
                raw_tracks = data.get("items", [])
            tracks = map_client_tracks(raw_tracks)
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

            author = user["username"] if user else (str(data.get("author_name") or "").strip()[:20] or "深夜旅人")
            title = str(data.get("title") or "我的夜息声景").strip()[:36] or "我的夜息声景"
            story = str(data.get("story") or "").strip()[:120]

            clean_tracks = [{
                "path": os.path.basename(t["rel"]),
                "weight": round(t["weight"], 3),
                "pan": round(t["pan"], 3),
                "mode": t["mode"],
                "density": round(t["density"], 3),
            } for t in tracks]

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
                        is_parent_owner = bool(user and parent.get("user_id") and user["id"] == parent.get("user_id"))
                        if parent["remix_policy"] == "listen_only" and not is_parent_owner:
                            self.send_json({"error": "原作者将此配方设为「仅限聆听」，暂不支持 Remix 改编"}, 403)
                            return
                        if parent["remix_policy"] == "star_to_fork" and not is_parent_owner and (parent["id"], "borrow") not in voter_votes:
                            self.send_json({"error": "请先点击「借我一晚」解锁该配方的微调权限"}, 403)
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
                        self.send_json({
                            "error": "和原配方几乎一样哦，微调一点声层或空间感再发布吧，或者直接点「借我一晚」收藏"
                        }, 400)
                        return
                elif str(remix_raw.get("title") or "").strip():
                    remix_of = {
                        "id": parent_id,
                        "title": str(remix_raw.get("title") or "").strip()[:36],
                        "author": str(remix_raw.get("author") or "夜息").strip()[:24] or "夜息",
                    }

            post_id = "u_" + secrets.token_hex(5)
            delete_token = secrets.token_hex(8)
            now = int(time.time())
            created = auth_db.create_community_post({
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
                "created_at": now,
                "updated_at": now,
                "delete_token": delete_token,
            })

            formatted = _format_public_post(
                created, user, voter_votes, {}, {}, force_unlock=True
            )
            self.send_json({
                "ok": True,
                "post": formatted,
                "delete_token": delete_token,
            })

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
            if not require_login(self, "导出商用音频与授权凭证"):
                return
            import io
            data = read_body(self)
            raw_tracks = data.get("items")
            if raw_tracks is None:
                raw_tracks = data.get("tracks", [])
            items = map_client_tracks(raw_tracks)
            if not items:
                self.send_json({"error": "配方里没有可用素材"}, 400)
                return
            try:
                sec = int(data.get("seconds", 30))
            except (TypeError, ValueError):
                sec = 30
            if sec not in (30, 180, 300):
                sec = 30

            mix, sr = render(items, sec)
            buf = io.BytesIO()
            executor.write_wav(buf, mix, sr)
            body = buf.getvalue()
            cert_id = "YX-CC0-" + time.strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()

            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "X-Yexi-Cert-Id")
            self.send_header("X-Yexi-Cert-Id", cert_id)
            self.send_header("Content-Disposition", 'attachment; filename="yexi_commercial.wav"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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

            raw_scores = data.get("scores") if isinstance(data.get("scores"), dict) else {}
            clean_scores = {}
            for sk in ("warmth", "crisp", "space", "nature", "immersion"):
                try:
                    sv = int(round(float(raw_scores.get(sk, 50))))
                except (TypeError, ValueError):
                    sv = 50
                clean_scores[sk] = max(0, min(100, sv))

            raw_intent = data.get("intent") if isinstance(data.get("intent"), dict) else {}
            clean_intent = {
                "scene": str(raw_intent.get("scene") or "rain")[:24],
                "mood": str(raw_intent.get("mood") or "sleep")[:24],
                "warmth": str(raw_intent.get("warmth") or "warm")[:24],
                "dynamics": str(raw_intent.get("dynamics") or "steady")[:24],
            }

            clean_tracks = [{
                "path": os.path.basename(t["rel"]),
                "weight": round(t["weight"], 3),
                "pan": round(t["pan"], 3),
                "mode": t["mode"],
                "density": round(t["density"], 3),
            } for t in tracks]

            profile = {
                "archetype_id": arch_id,
                "archetype_name": str(data.get("archetype_name") or "夜息聆听者").strip()[:24],
                "tagline": str(data.get("tagline") or "").strip()[:80],
                "icon": str(data.get("icon") or "☾").strip()[:8],
                "scores": clean_scores,
                "intent": clean_intent,
                "tracks": clean_tracks,
                "prompt": str(data.get("prompt") or "").strip()[:100],
                "updated_at": int(time.time()),
            }

            store = _recipe_store(current_user(self))
            store.write("ear_profile.json", profile)
            memory.save_preferences(clean_intent, store)
            self.send_json({"ok": True, "ear_profile": profile})

        elif path == "/api/queue_state":
            user = current_user(self)
            if not user:
                self.send_json({"error": "游客队列仅保存在本地浏览器"}, 401)
                return
            data = read_body(self)
            raw_state = data.get("state") if isinstance(data.get("state"), dict) else data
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
            seconds = max(5, min(60, int(data.get("seconds", 30) or 30)))

            # 登录用户存自己的库，游客存本机；会话与记忆均按人隔离
            user = current_user(self)
            st = _get_session(self, user)
            items = st["items"]
            intent = st["intent"] or {}
            store = memory.DbStore(user["id"]) if user else memory.FileStore()

            say_text = st["say"] or str(data.get("say", ""))

            if fb in ("满意", "", "like"):
                mapped = map_client_items(data.get("items"))
                saved_items = mapped if mapped else items
                memory.save_preferences(intent, store)
                memory.save_good_recipe(say_text, intent,
                                        [[p, round(w, 3)] for p, w in saved_items], store)
                self.send_json({"ok": True, "saved": "good"})
                return

            if not items:
                items = map_client_items(data.get("items"))
            if not items:
                self.send_json({"error": "还没有可调整的声轨"}, 400)
                return

            memory.save_bad_case(say_text, fb,
                                 [[p, round(w, 3)] for p, w in items], store)
            new_items, notes = ft.apply_feedback(fb, items)
            st["items"] = new_items
            aname, _ = play_file(new_items, seconds)
            st["last_audio_name"] = aname

            self.send_json({
                "ok": True,
                "notes": notes,
                "items": [{"path": os.path.basename(p), "weight": round(w, 2)}
                          for p, w in new_items if w > 0],
                "audio": "/api/play_audio?name=" + aname
            })

        else:
            self.send_json({"error": "not found"}, 404)

    def log_message(self, fmt, *args):
        # 安静一点，只打印关键行
        pass


if __name__ == "__main__":
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(PLAY_DIR, exist_ok=True)
    # 部署平台要求监听 0.0.0.0，本机开发这样也能访问
    print("夜息已启动：http://0.0.0.0:" + str(PORT), flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.serve_forever()
