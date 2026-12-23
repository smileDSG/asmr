# 已有作品 → AI 二创鉴权、权威底稿解析与上下文组装模块
# 零第三方新依赖，只复用标准库与现有 auth_db

import os

import auth_db

LOCAL_TRACK_ERR = "包含本机私密声音，仅限本机收听，暂不支持发给 AI 改编"
SEGMENT_ERR = "多段落时间线拼接作品暂不支持直接交给 AI 改，请在工坊时间线中调整"
FORBIDDEN_POST_ERR = "该广场作品未开放二创或尚未解锁，不能发给 AI 改编"
NOT_FOUND_POST_ERR = "原广场作品不存在或已删除，无法继续二创"
INVALID_SOURCE_ERR = "底稿来源参数无效"
EMPTY_TRACKS_ERR = "底稿配方没有可用的站内声轨"

VALID_SOURCE_TYPES = (
    "community_post",
    "builtin",
    "my_post",
    "custom_recipe",
    "ai_recipe",
)

SOURCE_LABELS = {
    "community_post": "广场可二创作品",
    "builtin": "官方预设配方",
    "my_post": "我发布的广场作品",
    "custom_recipe": "我的工坊草稿",
    "ai_recipe": "我收藏的 AI 配方",
}


def _has_nonempty_segments(raw_segments):
    return isinstance(raw_segments, list) and len(raw_segments) > 0


def _clean_text(val, limit):
    return str(val or "").strip()[:limit]


def _empty_result():
    return {
        "ok": True,
        "has_base": False,
        "tracks": None,
        "prompt_context": None,
        "remix_of": None,
    }


def _err(status, message):
    return {"ok": False, "status": status, "error": message}


def _build_prompt_context(source_type, title, author, story):
    return {
        "source_type": source_type,
        "title": _clean_text(title, 60) or "夜息声景",
        "author": _clean_text(author, 32),
        "story": _clean_text(story, 160),
        "is_remix": True,
    }


def _resolve_community_post(
    source_id,
    *,
    viewer_user,
    voter_votes,
    map_tracks_fn,
    contains_local_fn,
    is_first_turn,
    require_owner=False,
):
    post = auth_db.get_community_post_raw(source_id)
    if not post:
        return _err(404, NOT_FOUND_POST_ERR)

    if _has_nonempty_segments(post.get("segments")):
        return _err(400, SEGMENT_ERR)

    items = post.get("items") or []
    if contains_local_fn(items):
        return _err(400, LOCAL_TRACK_ERR)

    is_mine = bool(
        viewer_user and post.get("user_id") and viewer_user["id"] == post.get("user_id")
    )
    if require_owner:
        if not is_mine:
            return _err(403, FORBIDDEN_POST_ERR)
    else:
        policy = post.get("remix_policy") or "star_to_fork"
        if policy not in auth_db.VALID_REMIX_POLICIES:
            policy = "star_to_fork"
        starred = (source_id, "borrow") in (voter_votes or set())
        if not is_mine and (
            policy == "listen_only" or (policy == "star_to_fork" and not starred)
        ):
            return _err(403, FORBIDDEN_POST_ERR)

    auth_tracks = None
    if is_first_turn:
        auth_tracks = map_tracks_fn(items)
        if not auth_tracks:
            return _err(400, EMPTY_TRACKS_ERR)

    title = _clean_text(post.get("title"), 60) or "夜息声景"
    author = _clean_text(post.get("author"), 32) or "深夜旅人"
    story = _clean_text(post.get("story"), 160)

    remix_of = None
    if not require_owner and not is_mine:
        remix_of = {"id": post["id"], "title": title, "author": author}
    elif isinstance(post.get("remix_of"), dict) and post["remix_of"].get("title"):
        remix_of = {
            "id": _clean_text(post["remix_of"].get("id"), 48),
            "title": _clean_text(post["remix_of"].get("title"), 60),
            "author": _clean_text(post["remix_of"].get("author"), 32) or "夜息",
        }

    source_type = "my_post" if require_owner else "community_post"
    return {
        "ok": True,
        "has_base": True,
        "tracks": auth_tracks,
        "prompt_context": _build_prompt_context(source_type, title, author, story),
        "remix_of": remix_of,
    }


def resolve_base_recipe(
    raw_base,
    raw_current_tracks,
    raw_segments,
    *,
    viewer_user,
    voter_votes,
    builtin_recipes,
    map_tracks_fn,
    contains_local_fn,
    is_first_turn,
):
    """校验二创底稿权限并返回权威音轨、血缘信息与提示词上下文。

    无 raw_base 时直接放行（保持纯对话零回归）。
    """
    if raw_base is None or raw_base == {} or raw_base == "":
        return _empty_result()

    if not isinstance(raw_base, dict):
        return _err(400, INVALID_SOURCE_ERR)

    if _has_nonempty_segments(raw_segments) or _has_nonempty_segments(
        raw_base.get("segments")
    ):
        return _err(400, SEGMENT_ERR)

    base_tracks_raw = raw_base.get("tracks")
    if base_tracks_raw is None:
        base_tracks_raw = raw_base.get("items")

    if contains_local_fn(raw_current_tracks, raw_segments) or contains_local_fn(
        base_tracks_raw
    ):
        return _err(400, LOCAL_TRACK_ERR)

    source_type = _clean_text(raw_base.get("source_type"), 32)
    if source_type not in VALID_SOURCE_TYPES:
        return _err(400, INVALID_SOURCE_ERR)

    source_id = _clean_text(raw_base.get("source_id"), 64)

    if source_type == "community_post":
        if not source_id:
            return _err(400, INVALID_SOURCE_ERR)
        return _resolve_community_post(
            source_id,
            viewer_user=viewer_user,
            voter_votes=voter_votes,
            map_tracks_fn=map_tracks_fn,
            contains_local_fn=contains_local_fn,
            is_first_turn=is_first_turn,
            require_owner=False,
        )

    if source_type == "my_post":
        if not source_id:
            return _err(400, INVALID_SOURCE_ERR)
        return _resolve_community_post(
            source_id,
            viewer_user=viewer_user,
            voter_votes=voter_votes,
            map_tracks_fn=map_tracks_fn,
            contains_local_fn=contains_local_fn,
            is_first_turn=is_first_turn,
            require_owner=True,
        )

    if source_type == "builtin":
        entry = (builtin_recipes or {}).get(source_id)
        if not entry:
            return _err(404, NOT_FOUND_POST_ERR)
        items = entry.get("items") or []
        auth_tracks = None
        if is_first_turn:
            auth_tracks = map_tracks_fn(items)
            if not auth_tracks:
                return _err(400, EMPTY_TRACKS_ERR)
        title = _clean_text(entry.get("title"), 60) or "夜息预设"
        author = _clean_text(entry.get("author"), 32) or "夜息"
        return {
            "ok": True,
            "has_base": True,
            "tracks": auth_tracks,
            "prompt_context": _build_prompt_context(
                source_type, title, author, entry.get("desc") or ""
            ),
            "remix_of": {"id": source_id, "title": title, "author": author},
        }

    # custom_recipe / ai_recipe：仅校验轨道合法性与非空，不挂他人 remix_of 血缘
    candidate_tracks = (
        base_tracks_raw
        if isinstance(base_tracks_raw, list) and len(base_tracks_raw) > 0
        else raw_current_tracks
    )
    if is_first_turn:
        mapped = map_tracks_fn(candidate_tracks or [])
        if not mapped:
            return _err(400, EMPTY_TRACKS_ERR)
        auth_tracks = mapped
    else:
        auth_tracks = None
        if isinstance(candidate_tracks, list) and len(candidate_tracks) > 0:
            if not map_tracks_fn(candidate_tracks):
                return _err(400, EMPTY_TRACKS_ERR)

    title = _clean_text(raw_base.get("title"), 60) or "我的声景底稿"
    story = _clean_text(raw_base.get("story"), 160)
    return {
        "ok": True,
        "has_base": True,
        "tracks": auth_tracks,
        "prompt_context": _build_prompt_context(source_type, title, "", story),
        "remix_of": None,
    }


def format_base_recipe_prompt(base_context):
    """把二创底稿元信息格式化为注入系统提示词的中文说明。"""
    if not isinstance(base_context, dict) or not base_context.get("is_remix"):
        return ""
    src = SOURCE_LABELS.get(base_context.get("source_type"), "已有作品")
    title = _clean_text(base_context.get("title"), 60) or "未命名作品"
    author = _clean_text(base_context.get("author"), 32)
    story = _clean_text(base_context.get("story"), 160)
    head = f"【二创底稿来源】\n当前用户是在基于{src}《{title}》"
    if author:
        head += f"（原作者：@{author}）"
    head += "进行二创改编。"
    lines = [head]
    if story:
        lines.append(f"原作品简介：{story}")
    lines.append(
        "重要要求：这不是你上一轮刚生成的作品，不要说「我刚才为你配的」；"
        "请保留底稿中贴合用户需求的好轨道，针对用户本次要求做精准增删或强弱/空间微调，"
        "并在 reply 里简洁说明保留了什么、改了哪里。"
    )
    return "\n".join(lines)


def serialize_tracks_for_brain(tracks):
    """把服务端规范化轨道列表转成理解脑可读的精简字典列表。"""
    out = []
    for t in tracks or []:
        out.append(
            {
                "path": os.path.basename(t["rel"]),
                "weight": round(t["weight"], 2),
                "pan": round(t["pan"], 2),
                "mode": t["mode"],
                "density": round(t["density"], 2),
            }
        )
    return out
