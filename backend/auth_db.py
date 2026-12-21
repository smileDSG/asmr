# 用户账号与会话：SQLite 数据库 + 标准库密码哈希
# 安全做法依据 OWASP Password Storage Cheat Sheet（2026）：
#   - 密码绝不存明文，用慢哈希 PBKDF2-HMAC-SHA256
#   - 60 万次迭代，每个用户独立随机盐（16 字节）
#   - 全程参数化查询，防 SQL 注入
#   - 会话用随机 token，只存服务端，带过期时间
#   - 登录错误统一文案，防用户枚举；失败次数限制，防暴力破解
# 只用标准库，不装任何包。

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time

import storage_paths

_TZ_CN = timezone(timedelta(hours=8))


def _today_str():
    """统一使用北京时间（UTC+8），避免服务器 UTC 时区导致早上 8 点才重置。"""
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = storage_paths.DATA_DIR
DB_PATH = os.path.join(DATA_DIR, "users.db")

PBKDF2_ROUNDS = 600000  # OWASP 对 PBKDF2-HMAC-SHA256 的建议迭代数
SALT_BYTES = 16  # 每用户随机盐
TOKEN_BYTES = 32  # 会话 token 长度
SESSION_SECONDS = 30 * 24 * 3600  # 会话 30 天；有效期过半就会自动续期
RENEW_THRESHOLD = SESSION_SECONDS // 2  # 剩余不足 15 天时，下一次使用自动续满 30 天
MAX_FAILED = 5  # 连续失败 5 次锁定
LOCK_SECONDS = 15 * 60  # 锁定 15 分钟
MAX_PASSWORD_LEN = 128  # 限制过长密码，防 CPU 耗尽
MIN_PASSWORD_LEN = 8


_DB_STATS_LOCK = threading.Lock()
_DB_STATS = {
    "write_count": 0,
    "lock_errors": 0,
    "slow_writes": 0,
    "max_write_ms": 0.0,
    "total_write_ms": 0.0,
}


def _record_write_stat(elapsed_ms, lock_err=False):
    with _DB_STATS_LOCK:
        _DB_STATS["write_count"] += 1
        _DB_STATS["total_write_ms"] += elapsed_ms
        if elapsed_ms > _DB_STATS["max_write_ms"]:
            _DB_STATS["max_write_ms"] = elapsed_ms
        if elapsed_ms >= 50.0:
            _DB_STATS["slow_writes"] += 1
        if lock_err:
            _DB_STATS["lock_errors"] += 1


def get_db_stats():
    with _DB_STATS_LOCK:
        cnt = _DB_STATS["write_count"]
        avg_ms = (_DB_STATS["total_write_ms"] / cnt) if cnt else 0.0
        return {
            "write_count": cnt,
            "lock_errors": _DB_STATS["lock_errors"],
            "slow_writes": _DB_STATS["slow_writes"],
            "max_write_ms": round(_DB_STATS["max_write_ms"], 2),
            "avg_write_ms": round(avg_ms, 2),
        }


def connect():
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


def init_db():
    conn = connect()
    conn.execute("PRAGMA journal_mode=WAL")  # 只在初始化时配置一次 WAL，避免每次 connect 都争抢锁
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            recovery_hash TEXT NOT NULL DEFAULT '',
            phone_hash    TEXT NOT NULL DEFAULT '',
            phone_masked  TEXT NOT NULL DEFAULT '',
            created_at    REAL NOT NULL
        )
    """)
    # 个性化资料：昵称、头像（预设图形+配色，不上传真脸）、一句话简介
    # 老库没有这些列，用 ALTER TABLE 补，已存在就跳过
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "recovery_hash" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN recovery_hash TEXT NOT NULL DEFAULT ''"
        )
    if "phone_hash" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN phone_hash TEXT NOT NULL DEFAULT ''"
        )
    if "phone_masked" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN phone_masked TEXT NOT NULL DEFAULT ''"
        )
    if "display_name" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"
        )
    if "avatar_glyph" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN avatar_glyph INTEGER NOT NULL DEFAULT 0"
        )
    if "avatar_tone" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN avatar_tone INTEGER NOT NULL DEFAULT 0"
        )
    if "bio" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token      TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_memory (
            user_id INTEGER NOT NULL,
            kind    TEXT NOT NULL,
            data    TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (user_id, kind),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            username   TEXT PRIMARY KEY,
            failed     INTEGER NOT NULL,
            locked_until REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS community_posts (
            id                TEXT PRIMARY KEY,
            user_id           INTEGER,
            author            TEXT NOT NULL,
            title             TEXT NOT NULL,
            story             TEXT NOT NULL DEFAULT '',
            grp               TEXT NOT NULL DEFAULT '自然',
            items_json        TEXT NOT NULL,
            remix_policy      TEXT NOT NULL DEFAULT 'star_to_fork',
            parent_post_id    TEXT NOT NULL DEFAULT '',
            root_post_id      TEXT NOT NULL DEFAULT '',
            remix_of_json     TEXT NOT NULL DEFAULT '',
            diff_summary_json TEXT NOT NULL DEFAULT '[]',
            recipe_hash       TEXT NOT NULL DEFAULT '',
            version           INTEGER NOT NULL DEFAULT 1,
            delete_token      TEXT NOT NULL DEFAULT '',
            created_at        REAL NOT NULL,
            updated_at        REAL NOT NULL,
            segments_json     TEXT NOT NULL DEFAULT '[]'
        )
    """)
    post_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(community_posts)").fetchall()
    }
    if "segments_json" not in post_cols:
        conn.execute(
            "ALTER TABLE community_posts ADD COLUMN segments_json TEXT NOT NULL DEFAULT '[]'"
        )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS community_vote_counts (
            post_id TEXT NOT NULL,
            tag     TEXT NOT NULL,
            count   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (post_id, tag)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS community_user_votes (
            voter_key  TEXT NOT NULL,
            post_id    TEXT NOT NULL,
            tag        TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (voter_key, post_id, tag)
        )
    """)
    # 短评论：不建树、不盖楼、不支持回复，保持睡前安静
    conn.execute("""
        CREATE TABLE IF NOT EXISTS community_comments (
            id         TEXT PRIMARY KEY,
            post_id    TEXT NOT NULL,
            user_id    INTEGER NOT NULL,
            author     TEXT NOT NULL,
            body       TEXT NOT NULL,
            created_at REAL NOT NULL,
            FOREIGN KEY(post_id) REFERENCES community_posts(id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_comments_post
        ON community_comments(post_id, created_at)
    """)
    # 订单：out_trade_no 是主键，保证同一笔订单只会入账一次。
    # 金额存「分」，不用浮点，避免 1.90 存成 1.8999999。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            out_trade_no TEXT PRIMARY KEY,
            user_id      INTEGER NOT NULL,
            product_id   TEXT NOT NULL,
            subject      TEXT NOT NULL DEFAULT '',
            amount_cents INTEGER NOT NULL,
            status       TEXT NOT NULL DEFAULT 'created',
            trade_no     TEXT NOT NULL DEFAULT '',
            channel      TEXT NOT NULL DEFAULT '',
            created_at   REAL NOT NULL,
            paid_at      REAL NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_orders_user
        ON orders(user_id, created_at)
    """)
    # 权益：一个用户一种 kind 一行，quota 是剩余次数，expire_at=0 表示永久
    conn.execute("""
        CREATE TABLE IF NOT EXISTS entitlements (
            user_id    INTEGER NOT NULL,
            kind       TEXT NOT NULL,
            quota      INTEGER NOT NULL DEFAULT 0,
            expire_at  REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (user_id, kind)
        )
    """)
    # 每日生成额度：游客按 client id 记，登录用户按 user id 记。
    # 用「天 + 主体」做主键，跨天自动换一行，不需要清理旧数据。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_quota (
            owner_key TEXT NOT NULL,
            day       TEXT NOT NULL,
            used      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (owner_key, day)
        )
    """)
    # 意见箱：用户反馈/建议。游客也能提（voter_key 标识），不强制登录。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feedback (
            id         TEXT PRIMARY KEY,
            voter_key  TEXT NOT NULL DEFAULT '',
            category   TEXT NOT NULL DEFAULT 'suggestion',
            content    TEXT NOT NULL,
            contact    TEXT NOT NULL DEFAULT '',
            status     TEXT NOT NULL DEFAULT 'open',
            created_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_feedback_created
        ON feedback(created_at DESC)
    """)
    # 音频系谱：记录每次生成附带的 3 次免费修改额度，以及用 1 次机会换 2 次修改的余量
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audio_lineages (
            lineage_id  TEXT PRIMARY KEY,
            user_id     INTEGER,
            client_id   TEXT NOT NULL DEFAULT '',
            ip          TEXT NOT NULL DEFAULT '',
            edits_left  INTEGER NOT NULL DEFAULT 0,
            total_edits INTEGER NOT NULL DEFAULT 0,
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_audio_lineages_client
        ON audio_lineages(client_id, user_id)
    """)
    conn.commit()
    conn.close()


def hash_password(password):
    # 返回：迭代数$盐(hex)$哈希(hex)，参数随哈希一起存，方便以后升级
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS
    )
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF2_ROUNDS, salt.hex(), digest.hex())


def verify_password(password, stored):
    # 用库里的 salt 和迭代数重算，constant-time 比较防时序攻击
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(rounds)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def valid_username(username):
    if not isinstance(username, str):
        return False
    n = username.strip()
    return 2 <= len(n) <= 32 and all(c.isalnum() or c in "_-" for c in n)


def valid_password(password):
    if not isinstance(password, str):
        return False
    return MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN


def _norm_phone(phone):
    s = re.sub(r"[\s-]+", "", str(phone or "").strip())
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s


def valid_phone(phone):
    return bool(re.match(r"^1[3-9]\d{9}$", _norm_phone(phone)))


def mask_phone(phone):
    n = _norm_phone(phone)
    return (n[:3] + "****" + n[-4:]) if len(n) == 11 else ""


RECOVERY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def generate_recovery_code():
    part1 = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(4))
    return "YX-%s-%s" % (part1, part2)


def _norm_recovery_code(code):
    raw = str(code or "").upper().replace("-", "").replace(" ", "").strip()
    return raw


def register_with_recovery(username, password, phone=""):
    # 返回 (ok, message, recovery_code)
    username = (username or "").strip()
    if not valid_username(username):
        return False, "用户名需 2-32 位，只能用字母数字下划线和短横线", ""
    if not valid_password(password):
        return False, "密码需 8-128 位", ""

    raw_phone = str(phone or "").strip()
    if raw_phone:
        if not valid_phone(raw_phone):
            return False, "请输入正确的 11 位手机号", ""
        norm_phone = _norm_phone(raw_phone)
        phone_hash = hash_password(norm_phone)
        phone_masked = mask_phone(norm_phone)
    else:
        phone_hash = ""
        phone_masked = ""

    conn = connect()
    try:
        conn.execute(
            "INSERT INTO users(username, password_hash, recovery_hash, phone_hash, phone_masked, created_at) VALUES(?,?,?,?,?,?)",
            (username, hash_password(password), "", phone_hash, phone_masked, time.time()),
        )
        conn.commit()
        return True, "注册成功", ""
    except sqlite3.IntegrityError:
        return False, "这个用户名已被占用", ""
    finally:
        conn.close()


def register(username, password, phone=""):
    ok, msg, _ = register_with_recovery(username, password, phone=phone)
    return ok, msg


def rotate_recovery_code(user_id):
    code = generate_recovery_code()
    rec_hash = hash_password(_norm_recovery_code(code))
    conn = connect()
    try:
        conn.execute("UPDATE users SET recovery_hash=? WHERE id=?", (rec_hash, int(user_id)))
        conn.commit()
        return code
    finally:
        conn.close()


def reset_password_with_recovery(username, recovery_code, new_password):
    # 返回 (ok, message, new_recovery_code)
    generic = "用户名或恢复码不对"
    username = (username or "").strip()
    norm_code = _norm_recovery_code(recovery_code)
    if not username or not norm_code:
        return False, "请填好用户名和恢复码", ""
    if not valid_password(new_password):
        return False, "新密码需 8-128 位", ""

    conn = connect()
    try:
        if is_locked(conn, username):
            return False, "尝试次数太多，请 15 分钟后再试", ""
        row = conn.execute(
            "SELECT id, recovery_hash FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not row or not row[1] or not verify_password(norm_code, row[1]):
            note_failed(conn, username)
            return False, generic, ""

        uid = row[0]
        conn.execute(
            "UPDATE users SET password_hash=?, recovery_hash='' WHERE id=?",
            (hash_password(new_password), uid),
        )
        # 重置密码后清除旧会话，防旧设备继续保持登录
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM login_attempts WHERE username=?", (username,))
        conn.commit()
        return True, "密码已重置", ""
    finally:
        conn.close()


def get_account_security(user_id):
    if not user_id:
        return None
    conn = connect()
    try:
        row = conn.execute(
            "SELECT phone_hash, phone_masked, recovery_hash FROM users WHERE id=?",
            (int(user_id),),
        ).fetchone()
        if not row:
            return None
        return {
            "has_phone": bool(row[0]),
            "phone_masked": row[1] or "",
            "has_recovery": bool(row[2]),
        }
    finally:
        conn.close()


def bind_phone(user_id, phone, current_password=""):
    if not valid_phone(phone):
        return False, "请输入正确的 11 位手机号", ""
    norm = _norm_phone(phone)
    conn = connect()
    try:
        row = conn.execute(
            "SELECT password_hash, phone_hash FROM users WHERE id=?",
            (int(user_id),),
        ).fetchone()
        if not row:
            return False, "账号不存在", ""
        if row[1] and not verify_password(current_password or "", row[0]):
            return False, "更换手机号需验证当前登录密码", ""
        p_hash = hash_password(norm)
        masked = mask_phone(norm)
        conn.execute(
            "UPDATE users SET phone_hash=?, phone_masked=? WHERE id=?",
            (p_hash, masked, int(user_id)),
        )
        conn.commit()
        return True, "手机号已绑定", masked
    finally:
        conn.close()


def admin_bind_phone(username, phone):
    username = (username or "").strip()
    if not valid_phone(phone):
        return False, "请输入正确的 11 位手机号", ""
    norm = _norm_phone(phone)
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not row:
            return False, "未找到该用户名", ""
        p_hash = hash_password(norm)
        masked = mask_phone(norm)
        conn.execute(
            "UPDATE users SET phone_hash=?, phone_masked=? WHERE id=?",
            (p_hash, masked, row[0]),
        )
        conn.execute("DELETE FROM login_attempts WHERE username=?", (username,))
        conn.commit()
        return True, "已为该账号绑定手机号", masked
    finally:
        conn.close()


def claim_recovery_code_by_phone(username, phone):
    generic = "用户名或手机号不对"
    username = (username or "").strip()
    norm = _norm_phone(phone)
    if not username or not norm:
        return False, "请填好用户名和手机号", ""
    if not valid_phone(norm):
        return False, "请输入正确的 11 位手机号", ""

    conn = connect()
    try:
        if is_locked(conn, username):
            return False, "尝试次数太多，请 15 分钟后再试", ""
        row = conn.execute(
            "SELECT id, phone_hash FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not row or not row[1] or not verify_password(norm, row[1]):
            note_failed(conn, username)
            return False, generic, ""

        uid = row[0]
        code = generate_recovery_code()
        rec_hash = hash_password(_norm_recovery_code(code))
        conn.execute(
            "UPDATE users SET recovery_hash=? WHERE id=?",
            (rec_hash, uid),
        )
        conn.execute("DELETE FROM login_attempts WHERE username=?", (username,))
        conn.commit()
        return True, "身份验证通过，已生成新的恢复码", code
    finally:
        conn.close()


def is_locked(conn, username):
    row = conn.execute(
        "SELECT failed, locked_until FROM login_attempts WHERE username=?", (username,)
    ).fetchone()
    if not row:
        return False
    failed, locked_until = row
    if locked_until > time.time():
        return True
    if failed >= MAX_FAILED and locked_until <= time.time():
        # 锁定时间到了，清零重新开始
        conn.execute("DELETE FROM login_attempts WHERE username=?", (username,))
        conn.commit()
    return False


def note_failed(conn, username):
    row = conn.execute(
        "SELECT failed FROM login_attempts WHERE username=?", (username,)
    ).fetchone()
    failed = (row[0] if row else 0) + 1
    locked_until = time.time() + LOCK_SECONDS if failed >= MAX_FAILED else 0
    conn.execute(
        """
        INSERT INTO login_attempts(username, failed, locked_until) VALUES(?,?,?)
        ON CONFLICT(username) DO UPDATE SET failed=excluded.failed,
        locked_until=excluded.locked_until
    """,
        (username, failed, locked_until),
    )
    conn.commit()


def login(username, password):
    # 返回 (user_dict 或 None, message)
    # 错误文案统一，避免告诉对方"用户名不存在"还是"密码错了"
    generic = "用户名或密码不对"
    username = (username or "").strip()
    conn = connect()
    try:
        if is_locked(conn, username):
            return None, "尝试次数太多，请 15 分钟后再试"
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not row or not verify_password(password or "", row[2]):
            note_failed(conn, username)
            return None, generic
        conn.execute("DELETE FROM login_attempts WHERE username=?", (username,))
        conn.commit()
        return {"id": row[0], "username": row[1]}, "登录成功"
    finally:
        conn.close()


def create_session(user_id):
    token = secrets.token_urlsafe(TOKEN_BYTES)
    now = time.time()
    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?,?,?,?)",
            (token, user_id, now, now + SESSION_SECONDS),
        )
        conn.commit()
    except sqlite3.OperationalError:
        lock_err = True
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)
    return token


def user_from_token(token):
    if not token:
        return None
    conn = connect()
    row = conn.execute(
        """
        SELECT u.id, u.username, s.expires_at FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token=? AND s.expires_at > ?
    """,
        (token, time.time()),
    ).fetchone()
    if not row:
        conn.close()
        return None
    # 滑动续期：活跃用户的会话有效期过半就自动续满，
    # 只要持续在用就永不掉线；只有 30 天完全没来的才会过期。
    expires_at = float(row[2] or 0)
    if expires_at < time.time() + RENEW_THRESHOLD:
        conn.execute(
            "UPDATE sessions SET expires_at=? WHERE token=?",
            (time.time() + SESSION_SECONDS, token),
        )
        conn.commit()
    conn.close()
    return {"id": row[0], "username": row[1]}


def logout(token):
    if not token:
        return
    conn = connect()
    conn.execute("DELETE FROM sessions WHERE token=?", (token,))
    conn.commit()
    conn.close()


# ---------- 个性化资料（昵称 / 预设头像 / 简介） ----------
# 头像是「预设图形 + 配色」的组合，不存照片，保护隐私。
AVATAR_GLYPH_COUNT = 12
AVATAR_TONE_COUNT = 6


def get_profile(user_id):
    if not user_id:
        return None
    conn = connect()
    row = conn.execute(
        """
        SELECT id, username, display_name, avatar_glyph, avatar_tone, bio, created_at
        FROM users WHERE id=?
    """,
        (user_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "id": row[0],
        "username": row[1],
        "display_name": row[2] or "",
        "avatar_glyph": int(row[3] or 0),
        "avatar_tone": int(row[4] or 0),
        "bio": row[5] or "",
        "created_at": row[6] or 0,
    }


def update_profile(
    user_id, display_name=None, avatar_glyph=None, avatar_tone=None, bio=None
):
    """只更新传进来的字段；返回更新后的 profile。"""
    if not user_id:
        return None, "请先登录"
    sets = []
    vals = []
    if display_name is not None:
        sets.append("display_name=?")
        vals.append(display_name)
    if avatar_glyph is not None:
        sets.append("avatar_glyph=?")
        vals.append(int(avatar_glyph))
    if avatar_tone is not None:
        sets.append("avatar_tone=?")
        vals.append(int(avatar_tone))
    if bio is not None:
        sets.append("bio=?")
        vals.append(bio)
    if not sets:
        return get_profile(user_id), "没有要更新的内容"
    conn = connect()
    try:
        vals.append(user_id)
        conn.execute("UPDATE users SET " + ", ".join(sets) + " WHERE id=?", tuple(vals))
        conn.commit()
    finally:
        conn.close()
    return get_profile(user_id), "已保存"


def display_name_of(user_id, fallback=""):
    """取用户对外显示的名字；没设昵称就用登录名。"""
    p = get_profile(user_id)
    if not p:
        return fallback
    return p["display_name"] or p["username"] or fallback


def get_profiles_map(user_ids):
    """批量取 profile，避免列表里逐个查库。返回 {user_id: profile}。"""
    ids = [int(x) for x in user_ids if x]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    conn = connect()
    rows = conn.execute(
        """
        SELECT id, username, display_name, avatar_glyph, avatar_tone, bio, created_at
        FROM users WHERE id IN ("""
        + marks
        + ")",
        tuple(ids),
    ).fetchall()
    conn.close()
    out = {}
    for r in rows:
        out[r[0]] = {
            "id": r[0],
            "username": r[1],
            "display_name": r[2] or "",
            "avatar_glyph": int(r[3] or 0),
            "avatar_tone": int(r[4] or 0),
            "bio": r[5] or "",
            "created_at": r[6] or 0,
        }
    return out


# ---------- 订单与权益（支付） ----------
# 金额一律用「分」存整数，不用浮点；时间用 time.time() 的秒数。


def create_order(out_trade_no, user_id, product_id, subject, amount_cents, channel=""):
    conn = connect()
    conn.execute(
        """
        INSERT INTO orders(
            out_trade_no, user_id, product_id, subject,
            amount_cents, status, channel, created_at
        ) VALUES(?,?,?,?,?,'created',?,?)
    """,
        (
            out_trade_no,
            user_id,
            product_id,
            subject,
            amount_cents,
            channel,
            time.time(),
        ),
    )
    conn.commit()
    conn.close()


def get_order(out_trade_no):
    conn = connect()
    row = conn.execute(
        """
        SELECT out_trade_no, user_id, product_id, subject, amount_cents,
               status, trade_no, channel, created_at, paid_at
        FROM orders WHERE out_trade_no=?
    """,
        (out_trade_no,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "out_trade_no": row[0],
        "user_id": row[1],
        "product_id": row[2],
        "subject": row[3],
        "amount_cents": row[4],
        "status": row[5],
        "trade_no": row[6],
        "channel": row[7],
        "created_at": row[8],
        "paid_at": row[9],
    }


def mark_order_paid(out_trade_no, trade_no=""):
    # 只认 created -> paid 这一次变更。重复通知返回 False，避免重复发权益。
    conn = connect()
    cur = conn.execute(
        """
        UPDATE orders SET status='paid', trade_no=?, paid_at=?
        WHERE out_trade_no=? AND status='created'
    """,
        (trade_no, time.time(), out_trade_no),
    )
    changed = cur.rowcount == 1
    conn.commit()
    conn.close()
    return changed


def add_entitlement(user_id, kind, quota, expire_at=0):
    # 未过期就叠加次数、到期时间取更晚；已过期就覆盖重来。0 表示永久。
    now = time.time()
    conn = connect()
    row = conn.execute(
        "SELECT quota, expire_at FROM entitlements WHERE user_id=? AND kind=?",
        (user_id, kind),
    ).fetchone()
    if not row:
        conn.execute(
            """
            INSERT INTO entitlements(user_id, kind, quota, expire_at, updated_at)
            VALUES(?,?,?,?,?)
        """,
            (user_id, kind, quota, expire_at, now),
        )
    else:
        old_quota, old_expire = row[0], row[1]
        expired = old_expire != 0 and old_expire < now
        if expired:
            new_quota = quota
            new_expire = expire_at
        else:
            new_quota = old_quota + quota
            if old_expire == 0 or expire_at == 0:
                new_expire = 0
            else:
                new_expire = max(old_expire, expire_at)
        conn.execute(
            """
            UPDATE entitlements SET quota=?, expire_at=?, updated_at=?
            WHERE user_id=? AND kind=?
        """,
            (new_quota, new_expire, now, user_id, kind),
        )
    conn.commit()
    conn.close()


def consume_entitlement(user_id, kind, n=1):
    # 一条语句完成「检查 + 扣减」，并发下也不会扣成负数
    now = time.time()
    conn = connect()
    cur = conn.execute(
        """
        UPDATE entitlements SET quota = quota - ?, updated_at = ?
        WHERE user_id=? AND kind=? AND quota >= ?
          AND (expire_at = 0 OR expire_at > ?)
    """,
        (n, now, user_id, kind, n, now),
    )
    ok = cur.rowcount == 1
    conn.commit()
    conn.close()
    return ok


def refund_entitlement(user_id, kind, n=1):
    """退还一次预占的计次权益（例如 LLM 追问或渲染异常时退回）。"""
    if not user_id or n <= 0:
        return False
    now = time.time()
    conn = connect()
    try:
        cur = conn.execute(
            "UPDATE entitlements SET quota = quota + ?, updated_at = ? WHERE user_id=? AND kind=?",
            (n, now, user_id, kind),
        )
        if cur.rowcount == 0:
            conn.execute(
                """
                INSERT INTO entitlements(user_id, kind, quota, expire_at, updated_at)
                VALUES(?,?,?,0,?)
            """,
                (user_id, kind, n, now),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def list_entitlements(user_id):
    now = time.time()
    conn = connect()
    rows = conn.execute(
        "SELECT kind, quota, expire_at FROM entitlements WHERE user_id=?", (user_id,)
    ).fetchall()
    conn.close()
    out = {}
    for kind, quota, expire_at in rows:
        expired = expire_at != 0 and expire_at < now
        out[kind] = {
            "quota": 0 if expired else quota,
            "expire_at": expire_at,
            "active": not expired,
        }
    return out


def peek_daily_quota(owner_key, limit):
    # 看一眼今天还剩几次，不消耗
    day = _today_str()
    conn = connect()
    row = conn.execute(
        "SELECT used FROM daily_quota WHERE owner_key=? AND day=?", (owner_key, day)
    ).fetchone()
    conn.close()
    used = row[0] if row else 0
    return {"used": used, "limit": limit, "left": max(0, limit - used)}


def take_daily_quota(owner_key, limit):
    # 原子扣一次：只有 used 还没到上限才 +1，并发下也不会超额
    day = _today_str()
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO daily_quota(owner_key, day, used) VALUES(?,?,0)",
        (owner_key, day),
    )
    cur = conn.execute(
        "UPDATE daily_quota SET used = used + 1 "
        "WHERE owner_key=? AND day=? AND used < ?",
        (owner_key, day, limit),
    )
    ok = cur.rowcount == 1
    row = conn.execute(
        "SELECT used FROM daily_quota WHERE owner_key=? AND day=?", (owner_key, day)
    ).fetchone()
    conn.commit()
    conn.close()
    used = row[0] if row else 0
    return ok, {"used": used, "limit": limit, "left": max(0, limit - used)}


def _dedup_keys(keys):
    seen = set()
    out = []
    for k in keys or []:
        s = str(k or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _quota_snapshot(used_map, clean_keys, limits_map):
    if not clean_keys:
        return {"used": 0, "limit": 0, "left": 0, "by_key": {}}
    primary_limit = min(int(limits_map.get(k, 0)) for k in clean_keys)
    left = min(
        max(0, int(limits_map.get(k, 0)) - int(used_map.get(k, 0)))
        for k in clean_keys
    )
    used = max(0, primary_limit - left)
    return {"used": used, "limit": primary_limit, "left": left, "by_key": used_map}


def peek_free_quota(keys, limits_map):
    """查看多维度键（账号/设备/IP）今天还剩几次免费额度，不消耗。"""
    clean_keys = _dedup_keys(keys)
    if not clean_keys:
        return {"used": 0, "limit": 0, "left": 0, "by_key": {}}
    day = _today_str()
    marks = ",".join("?" for _ in clean_keys)
    conn = connect()
    try:
        rows = conn.execute(
            f"SELECT owner_key, used FROM daily_quota WHERE day=? AND owner_key IN ({marks})",
            tuple([day] + clean_keys),
        ).fetchall()
    finally:
        conn.close()
    used_map = {k: 0 for k in clean_keys}
    for ok_key, val in rows:
        used_map[ok_key] = int(val or 0)
    return _quota_snapshot(used_map, clean_keys, limits_map)


def reserve_free_quota(keys, limits_map):
    """在单个 SQLite 写事务内原子检查并预占所有键的今日免费额度，防并发超扣。"""
    clean_keys = _dedup_keys(keys)
    if not clean_keys:
        return False, {"used": 0, "limit": 0, "left": 0, "by_key": {}}
    day = _today_str()
    marks = ",".join("?" for _ in clean_keys)
    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        for k in clean_keys:
            conn.execute(
                "INSERT OR IGNORE INTO daily_quota(owner_key, day, used) VALUES(?,?,0)",
                (k, day),
            )
        rows = conn.execute(
            f"SELECT owner_key, used FROM daily_quota WHERE day=? AND owner_key IN ({marks})",
            tuple([day] + clean_keys),
        ).fetchall()
        used_map = {k: int(v or 0) for k, v in rows}
        for k in clean_keys:
            if used_map.get(k, 0) >= int(limits_map.get(k, 0)):
                conn.execute("ROLLBACK")
                return False, _quota_snapshot(used_map, clean_keys, limits_map)
        for k in clean_keys:
            conn.execute(
                "UPDATE daily_quota SET used = used + 1 WHERE owner_key=? AND day=?",
                (k, day),
            )
            used_map[k] = used_map.get(k, 0) + 1
        conn.execute("COMMIT")
        return True, _quota_snapshot(used_map, clean_keys, limits_map)
    except sqlite3.OperationalError:
        lock_err = True
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)


def refund_free_quota(keys):
    """退还一次预占的今日免费额度（例如追问/拦截/渲染报错时）。"""
    clean_keys = _dedup_keys(keys)
    if not clean_keys:
        return
    day = _today_str()
    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        for k in clean_keys:
            conn.execute(
                "UPDATE daily_quota SET used = MAX(0, used - 1) WHERE owner_key=? AND day=?",
                (k, day),
            )
        conn.execute("COMMIT")
    except sqlite3.OperationalError:
        lock_err = True
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)


def merge_daily_quota(from_keys, to_key):
    """登录或迁移时把游客设备今天已用次数同步给账号，防止用完 2 次再登录白嫖。"""
    to_k = str(to_key or "").strip()
    sources = _dedup_keys(from_keys)
    if not to_k or not sources:
        return
    all_keys = _dedup_keys(sources + [to_k])
    day = _today_str()
    marks = ",".join("?" for _ in all_keys)
    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            f"SELECT owner_key, used FROM daily_quota WHERE day=? AND owner_key IN ({marks})",
            tuple([day] + all_keys),
        ).fetchall()
        max_used = max((int(r[1] or 0) for r in rows), default=0)
        if max_used > 0:
            conn.execute(
                """
                INSERT INTO daily_quota(owner_key, day, used) VALUES(?,?,?)
                ON CONFLICT(owner_key, day) DO UPDATE SET used = MAX(daily_quota.used, excluded.used)
            """,
                (to_k, day, max_used),
            )
        conn.execute("COMMIT")
    except sqlite3.OperationalError:
        lock_err = True
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)


def create_audio_lineage(user_id, client_id, ip, initial_edits=3):
    """生成一段新音频后签发 lineage_id，默认附带 3 次免费 AI 修改。"""
    lid = secrets.token_hex(12)
    now = time.time()
    conn = connect()
    try:
        conn.execute(
            """
            INSERT INTO audio_lineages(
                lineage_id, user_id, client_id, ip, edits_left, total_edits, created_at, updated_at
            ) VALUES(?,?,?,?,?,0,?,?)
        """,
            (
                lid,
                user_id if user_id else None,
                str(client_id or "").strip(),
                str(ip or "").strip(),
                max(0, int(initial_edits)),
                now,
                now,
            ),
        )
        conn.commit()
        return lid
    finally:
        conn.close()


def _lineage_owned_by(row_uid, row_cid, row_ip, user_id, client_id, ip):
    if row_uid is not None:
        return bool(user_id and int(user_id) == int(row_uid))
    if row_cid:
        return bool(client_id and str(client_id) == str(row_cid))
    return bool(ip and str(ip) == str(row_ip))


def reserve_lineage_edit(lineage_id, user_id, client_id, ip):
    """在写事务内校验归属并原子预占 1 次修改额度。
    返回 ('ok', edits_left_after) / ('empty', 0) / ('invalid', 0)。
    """
    lid = str(lineage_id or "").strip()
    if not lid:
        return "invalid", 0
    now = time.time()
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT user_id, client_id, ip, edits_left FROM audio_lineages WHERE lineage_id=?",
            (lid,),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return "invalid", 0
        row_uid, row_cid, row_ip, edits_left = row
        if not _lineage_owned_by(row_uid, row_cid, row_ip, user_id, client_id, ip):
            conn.execute("ROLLBACK")
            return "invalid", 0
        edits_left = int(edits_left or 0)
        if edits_left <= 0:
            conn.execute("ROLLBACK")
            return "empty", 0
        cur = conn.execute(
            """
            UPDATE audio_lineages
            SET edits_left = edits_left - 1, total_edits = total_edits + 1, updated_at = ?
            WHERE lineage_id = ? AND edits_left >= 1
        """,
            (now, lid),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return "empty", 0
        conn.execute("COMMIT")
        return "ok", edits_left - 1
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def refund_lineage_edit(lineage_id, n=1):
    """追问或渲染失败时退还预占的修改次数。"""
    lid = str(lineage_id or "").strip()
    if not lid or n <= 0:
        return
    now = time.time()
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE audio_lineages
            SET edits_left = edits_left + ?, total_edits = MAX(0, total_edits - ?), updated_at = ?
            WHERE lineage_id = ?
        """,
            (n, n, now, lid),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def refill_lineage_edits(lineage_id, add_left=1):
    """用 1 次生成机会换 2 次修改时，本次扣掉 1 次、剩余 +add_left 次写入记录。"""
    lid = str(lineage_id or "").strip()
    if not lid:
        return 0
    now = time.time()
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE audio_lineages
            SET edits_left = edits_left + ?, total_edits = total_edits + 1, updated_at = ?
            WHERE lineage_id = ?
        """,
            (max(0, int(add_left)), now, lid),
        )
        row = conn.execute(
            "SELECT edits_left FROM audio_lineages WHERE lineage_id = ?", (lid,)
        ).fetchone()
        conn.execute("COMMIT")
        return int(row[0] or 0) if row else 0
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def claim_guest_lineages(client_id, user_id):
    """游客登录后把同设备刚生成的音频修改额度绑定到账号，不丢失剩余修改次数。"""
    cid = str(client_id or "").strip()
    if not cid or not user_id:
        return
    now = time.time()
    conn = connect()
    try:
        conn.execute(
            "UPDATE audio_lineages SET user_id = ?, updated_at = ? WHERE user_id IS NULL AND client_id = ?",
            (int(user_id), now, cid),
        )
        conn.commit()
    finally:
        conn.close()


def save_memory(user_id, kind, data):
    import json

    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    try:
        conn.execute(
            """
            INSERT INTO user_memory(user_id, kind, data, updated_at) VALUES(?,?,?,?)
            ON CONFLICT(user_id, kind) DO UPDATE SET data=excluded.data,
            updated_at=excluded.updated_at
        """,
            (user_id, kind, json.dumps(data, ensure_ascii=False), time.time()),
        )
        conn.commit()
    except sqlite3.OperationalError:
        lock_err = True
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)


def load_memory(user_id, kind):
    conn = connect()
    row = conn.execute(
        "SELECT data FROM user_memory WHERE user_id=? AND kind=?", (user_id, kind)
    ).fetchone()
    conn.close()
    if not row:
        return {}
    return json.loads(row[0])


VALID_REMIX_POLICIES = ("open", "star_to_fork", "listen_only")
ALLOWED_VOTE_TAGS = ("steady", "warm", "crisp", "deep", "borrow")


def _track_key(item):
    raw = str(item.get("path") or item.get("rel") or "").strip()
    return os.path.basename(raw)


def _round_step(val, step):
    return round(round(float(val or 0.0) / step) * step, 2)


def normalize_recipe_hash(items):
    """Build deterministic short fingerprint so near-identical remixes are detected."""
    normalized = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        key = _track_key(it)
        if not key:
            continue
        normalized.append(
            {
                "path": key,
                "weight": _round_step(it.get("weight", 0.0), 0.05),
                "pan": round(float(it.get("pan", 0.0) or 0.0), 1),
                "mode": "intermittent" if it.get("mode") == "intermittent" else "loop",
                "density": round(float(it.get("density", 0.4) or 0.4), 1),
            }
        )
    normalized.sort(key=lambda x: x["path"])
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_recipe_diff(parent_items, new_items, label_fn=None):
    """Compare parent vs new recipe items and return up to 5 concise Chinese diff strings."""

    def name_of(path_key):
        if callable(label_fn):
            lbl = label_fn(path_key)
            if lbl:
                return str(lbl)
        return os.path.splitext(path_key)[0]

    def to_map(items):
        out = {}
        for it in items or []:
            if not isinstance(it, dict):
                continue
            k = _track_key(it)
            if not k:
                continue
            out[k] = {
                "weight": float(it.get("weight", 0.0) or 0.0),
                "pan": float(it.get("pan", 0.0) or 0.0),
                "mode": "intermittent" if it.get("mode") == "intermittent" else "loop",
                "density": float(it.get("density", 0.4) or 0.4),
            }
        return out

    old_map = to_map(parent_items)
    new_map = to_map(new_items)
    diffs = []

    for k, n_it in new_map.items():
        if k not in old_map:
            pct = int(round(n_it["weight"] * 100))
            diffs.append(f"+ {name_of(k)} {pct}%")
            continue
        o_it = old_map[k]
        lbl = name_of(k)
        if abs(n_it["weight"] - o_it["weight"]) >= 0.05:
            old_pct = int(round(o_it["weight"] * 100))
            new_pct = int(round(n_it["weight"] * 100))
            diffs.append(f"{lbl} {old_pct}% → {new_pct}%")
        if n_it["mode"] != o_it["mode"]:
            mode_txt = "偶发" if n_it["mode"] == "intermittent" else "持续"
            diffs.append(f"{lbl} 切换为{mode_txt}")
        if abs(n_it["pan"] - o_it["pan"]) >= 0.15:
            diffs.append(f"{lbl} 声像调整")
        elif (
            n_it["mode"] == "intermittent"
            and abs(n_it["density"] - o_it["density"]) >= 0.15
        ):
            diffs.append(f"{lbl} 偶发频率调整")

    for k in old_map:
        if k not in new_map:
            diffs.append(f"- {name_of(k)}")

    return diffs[:5]


def _row_to_post(row):
    if not row:
        return None
    try:
        items = json.loads(row[6] or "[]")
    except Exception:
        items = []
    try:
        remix_of = json.loads(row[10]) if row[10] else None
    except Exception:
        remix_of = None
    try:
        diff_summary = json.loads(row[11] or "[]")
    except Exception:
        diff_summary = []
    try:
        segments = json.loads(row[17] or "[]") if len(row) > 17 else []
    except Exception:
        segments = []
    return {
        "id": row[0],
        "user_id": row[1],
        "author": row[2],
        "title": row[3],
        "story": row[4] or "",
        "group": row[5] or "自然",
        "items": items if isinstance(items, list) else [],
        "segments": segments if isinstance(segments, list) else [],
        "remix_policy": row[7] if row[7] in VALID_REMIX_POLICIES else "star_to_fork",
        "parent_post_id": row[8] or "",
        "root_post_id": row[9] or "",
        "remix_of": remix_of if isinstance(remix_of, dict) else None,
        "diff_summary": diff_summary if isinstance(diff_summary, list) else [],
        "recipe_hash": row[12] or "",
        "version": int(row[13] or 1),
        "delete_token": row[14] or "",
        "created_at": float(row[15] or 0),
        "updated_at": float(row[16] or 0),
    }


_POST_COLS = (
    "id, user_id, author, title, story, grp, items_json, remix_policy, "
    "parent_post_id, root_post_id, remix_of_json, diff_summary_json, "
    "recipe_hash, version, delete_token, created_at, updated_at, segments_json"
)


def create_community_post(post_dict):
    now = float(post_dict.get("created_at") or time.time())
    updated = float(post_dict.get("updated_at") or now)
    items = post_dict.get("items") or []
    segments = post_dict.get("segments") or []
    if not isinstance(segments, list):
        segments = []
    policy = post_dict.get("remix_policy") or "star_to_fork"
    if policy not in VALID_REMIX_POLICIES:
        policy = "star_to_fork"
    remix_of = post_dict.get("remix_of")
    diff_summary = post_dict.get("diff_summary") or []
    recipe_hash = post_dict.get("recipe_hash") or normalize_recipe_hash(items)

    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    try:
        conn.execute(
            """
            INSERT INTO community_posts(
                id, user_id, author, title, story, grp, items_json, remix_policy,
                parent_post_id, root_post_id, remix_of_json, diff_summary_json,
                recipe_hash, version, delete_token, created_at, updated_at, segments_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                post_dict["id"],
                post_dict.get("user_id"),
                post_dict.get("author") or "深夜旅人",
                post_dict.get("title") or "我的夜息声景",
                post_dict.get("story") or "",
                post_dict.get("group") or post_dict.get("grp") or "自然",
                json.dumps(items, ensure_ascii=False),
                policy,
                post_dict.get("parent_post_id") or "",
                post_dict.get("root_post_id") or "",
                json.dumps(remix_of, ensure_ascii=False) if remix_of else "",
                json.dumps(diff_summary, ensure_ascii=False),
                recipe_hash,
                int(post_dict.get("version") or 1),
                post_dict.get("delete_token") or "",
                now,
                updated,
                json.dumps(segments, ensure_ascii=False),
            ),
        )
        conn.commit()
    except sqlite3.OperationalError:
        lock_err = True
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)
    return get_community_post_raw(post_dict["id"])


def get_community_post_raw(post_id):
    if not post_id:
        return None
    conn = connect()
    row = conn.execute(
        f"SELECT {_POST_COLS} FROM community_posts WHERE id=?",
        (post_id,),
    ).fetchone()
    conn.close()
    return _row_to_post(row)


def list_community_posts_raw(limit=100, before_ts=None, before_id=None):
    """按时间倒序列配方，支持 keyset 分页。

    before_ts / before_id 成对给出时，只取严格排在 (before_ts, before_id) 之后的一批，
    适合「翻到底再加载更多」。排序固定 created_at DESC, id DESC —— id 只用来在
    时间戳并列时给出稳定次序，保证翻页不漏也不重。
    """
    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 100
    safe_limit = max(1, min(safe_limit, 200))
    conn = connect()
    try:
        if before_ts is None or before_id is None:
            rows = conn.execute(
                f"SELECT {_POST_COLS} FROM community_posts "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_POST_COLS} FROM community_posts "
                "WHERE (created_at < ? OR (created_at = ? AND id < ?)) "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (float(before_ts), float(before_ts), str(before_id), safe_limit),
            ).fetchall()
    finally:
        conn.close()
    return [_row_to_post(r) for r in rows]


def list_forks_of(post_id):
    if not post_id:
        return []
    conn = connect()
    rows = conn.execute(
        f"""
        SELECT {_POST_COLS} FROM community_posts
        WHERE (parent_post_id=? OR root_post_id=?) AND id != ?
        ORDER BY created_at DESC
        """,
        (post_id, post_id, post_id),
    ).fetchall()
    conn.close()
    return [_row_to_post(r) for r in rows]


def get_fork_counts_map():
    """Return {post_id: fork_count} counting direct and root descendants per post."""
    conn = connect()
    rows = conn.execute(
        "SELECT id, parent_post_id, root_post_id FROM community_posts"
    ).fetchall()
    conn.close()
    sets = {}
    for pid, parent_id, root_id in rows:
        if parent_id and parent_id != pid:
            sets.setdefault(parent_id, set()).add(pid)
        if root_id and root_id != pid:
            sets.setdefault(root_id, set()).add(pid)
    return {k: len(v) for k, v in sets.items()}


def list_comments(post_id, limit=20, before_ts=None, before_id=None):
    """取某配方的短评论，支持 keyset 分页。

    分页是从最新往回走的：先按 created_at DESC, id DESC 取一批，再翻回时间正序返回，
    前端可以直接按顺序铺。before_ts / before_id 给出时只取严格更早的那批评论。
    """
    if not post_id:
        return []
    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 20
    safe_limit = max(1, min(safe_limit, 200))
    conn = connect()
    try:
        if before_ts is None or before_id is None:
            rows = conn.execute(
                """
                SELECT id, post_id, user_id, author, body, created_at
                FROM community_comments WHERE post_id=?
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (post_id, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, post_id, user_id, author, body, created_at
                FROM community_comments WHERE post_id=?
                  AND (created_at < ? OR (created_at = ? AND id < ?))
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (
                    post_id,
                    float(before_ts),
                    float(before_ts),
                    str(before_id),
                    safe_limit,
                ),
            ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        out.append(
            {
                "id": r[0],
                "post_id": r[1],
                "user_id": r[2],
                "author": r[3],
                "body": r[4],
                "created_at": r[5],
            }
        )
    out.reverse()  # 翻回时间正序
    return out


def count_comments(post_id):
    """某个配方一共多少条留言（分页时用来显示真实总数）。"""
    if not post_id:
        return 0
    conn = connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM community_comments WHERE post_id=?", (post_id,)
        ).fetchone()
    finally:
        conn.close()
    return int(row[0] if row else 0)


def add_comment(post_id, user_id, author, body, allow_builtin=False):
    """新增一条短评论，返回新增的评论；配方不存在时返回 None。
    allow_builtin=True 时允许给官方示例（不在 posts 表里）留言。"""
    conn = connect()
    try:
        exists = conn.execute(
            "SELECT 1 FROM community_posts WHERE id=?", (post_id,)
        ).fetchone()
        if not exists and not allow_builtin:
            return None
        cid = "c_" + secrets.token_hex(5)
        now = time.time()
        conn.execute(
            """
            INSERT INTO community_comments
            (id, post_id, user_id, author, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cid, post_id, user_id, author, body, now),
        )
        conn.commit()
        return {
            "id": cid,
            "post_id": post_id,
            "user_id": user_id,
            "author": author,
            "body": body,
            "created_at": now,
        }
    finally:
        conn.close()


def delete_comment(comment_id, user_id):
    """只让作者本人删自己的评论。"""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT user_id FROM community_comments WHERE id=?", (comment_id,)
        ).fetchone()
        if not row:
            return False, 404, "评论不存在"
        if row[0] != user_id:
            return False, 403, "只能删除自己的评论"
        conn.execute("DELETE FROM community_comments WHERE id=?", (comment_id,))
        conn.commit()
        return True, 200, "已删除"
    finally:
        conn.close()


def get_comment_counts():
    """返回 {post_id: 评论数}，广场卡片上一并显示。"""
    conn = connect()
    rows = conn.execute(
        "SELECT post_id, COUNT(*) FROM community_comments GROUP BY post_id"
    ).fetchall()
    conn.close()
    return {r[0]: int(r[1]) for r in rows}


def get_creator_summary(author):
    """某作者的作品数与累计被借走/被改编次数（按昵称聚合，游客也能看）。"""
    conn = connect()
    try:
        rows = conn.execute(
            f"SELECT {_POST_COLS} FROM community_posts WHERE author=? ORDER BY created_at DESC",
            (author,),
        ).fetchall()
        post_ids = [r[0] for r in rows]
        # _POST_COLS 顺序：0=id 3=title 5=grp 15=created_at
        first_ts = min((r[15] for r in rows), default=0)
    finally:
        conn.close()
    borrow = 0
    fork = 0
    if post_ids:
        conn = connect()
        try:
            marks = ",".join("?" for _ in post_ids)
            vrow = conn.execute(
                f"SELECT COALESCE(SUM(count),0) FROM community_vote_counts WHERE tag='borrow' AND post_id IN ({marks})",
                tuple(post_ids),
            ).fetchone()
            borrow = int(vrow[0] or 0)
            for pid in post_ids:
                fork += len(list_forks_of(pid))
        finally:
            conn.close()
    works = []
    for r in rows:
        works.append(
            {
                "id": r[0],
                "title": r[3],
                "author": r[2],
                "grp": r[5],
                "created_at": r[15],
            }
        )
    return {
        "author": author,
        "since": first_ts,
        "post_count": len(works),
        "borrow_count": borrow,
        "fork_count": fork,
        "works": works,
    }


def update_community_post_policy(post_id, user_id, remix_policy):
    if remix_policy not in VALID_REMIX_POLICIES:
        return False, "无效的配方许可"
    if not user_id:
        return False, "请先登录"
    conn = connect()
    try:
        row = conn.execute(
            "SELECT user_id FROM community_posts WHERE id=?",
            (post_id,),
        ).fetchone()
        if not row:
            return False, "配方不存在"
        if row[0] != user_id:
            return False, "没有权限修改配方许可"
        conn.execute(
            "UPDATE community_posts SET remix_policy=?, updated_at=? WHERE id=?",
            (remix_policy, time.time(), post_id),
        )
        conn.commit()
        return True, "已更新配方许可"
    finally:
        conn.close()


def delete_community_post(post_id, user_id=None, delete_token=""):
    conn = connect()
    try:
        row = conn.execute(
            "SELECT user_id, delete_token FROM community_posts WHERE id=?",
            (post_id,),
        ).fetchone()
        if not row:
            return False, 404, "配方不存在"
        owner_uid, stored_tok = row
        owner_ok = bool(user_id and owner_uid and user_id == owner_uid)
        token_ok = bool(
            delete_token
            and stored_tok
            and hmac.compare_digest(str(delete_token), str(stored_tok))
        )
        if not (owner_ok or token_ok):
            return False, 403, "没有删除权限"
        conn.execute("DELETE FROM community_posts WHERE id=?", (post_id,))
        conn.execute("DELETE FROM community_vote_counts WHERE post_id=?", (post_id,))
        conn.execute("DELETE FROM community_user_votes WHERE post_id=?", (post_id,))
        conn.execute("DELETE FROM community_comments WHERE post_id=?", (post_id,))
        conn.commit()
        return True, 200, "已删除"
    finally:
        conn.close()


def get_post_vote_counts(conn, post_id):
    rows = conn.execute(
        "SELECT tag, count FROM community_vote_counts WHERE post_id=?",
        (post_id,),
    ).fetchall()
    counts = {k: 0 for k in ALLOWED_VOTE_TAGS}
    for tag, cnt in rows:
        if tag in counts:
            counts[tag] = max(0, int(cnt or 0))
    return counts


def get_all_vote_counts():
    conn = connect()
    rows = conn.execute(
        "SELECT post_id, tag, count FROM community_vote_counts"
    ).fetchall()
    conn.close()
    out = {}
    for pid, tag, cnt in rows:
        if tag not in ALLOWED_VOTE_TAGS:
            continue
        entry = out.setdefault(pid, {k: 0 for k in ALLOWED_VOTE_TAGS})
        entry[tag] = max(0, int(cnt or 0))
    return out


def get_voter_votes(voter_key):
    if not voter_key:
        return set()
    conn = connect()
    rows = conn.execute(
        "SELECT post_id, tag FROM community_user_votes WHERE voter_key=?",
        (voter_key,),
    ).fetchall()
    conn.close()
    return {(r[0], r[1]) for r in rows}


def toggle_community_vote(post_id, tag, delta, voter_key=None):
    """Update vote count (with per-voter deduplication when voter_key is present).
    Returns (counts_dict, is_voted_on).
    """
    if tag not in ALLOWED_VOTE_TAGS:
        return {k: 0 for k in ALLOWED_VOTE_TAGS}, False
    delta = 1 if int(delta) >= 1 else -1

    t0 = time.monotonic()
    lock_err = False
    conn = connect()
    try:
        voted_on = False
        if voter_key:
            exists = (
                conn.execute(
                    "SELECT 1 FROM community_user_votes WHERE voter_key=? AND post_id=? AND tag=?",
                    (voter_key, post_id, tag),
                ).fetchone()
                is not None
            )

            if delta == 1:
                voted_on = True
                if not exists:
                    conn.execute(
                        "INSERT INTO community_user_votes(voter_key, post_id, tag, created_at) VALUES(?,?,?,?)",
                        (voter_key, post_id, tag, time.time()),
                    )
                    conn.execute(
                        """
                        INSERT INTO community_vote_counts(post_id, tag, count) VALUES(?,?,1)
                        ON CONFLICT(post_id, tag) DO UPDATE SET count = MAX(0, count + 1)
                        """,
                        (post_id, tag),
                    )
            else:
                voted_on = False
                if exists:
                    conn.execute(
                        "DELETE FROM community_user_votes WHERE voter_key=? AND post_id=? AND tag=?",
                        (voter_key, post_id, tag),
                    )
                    conn.execute(
                        """
                        INSERT INTO community_vote_counts(post_id, tag, count) VALUES(?,?,0)
                        ON CONFLICT(post_id, tag) DO UPDATE SET count = MAX(0, count - 1)
                        """,
                        (post_id, tag),
                    )
        else:
            voted_on = delta == 1
            if delta == 1:
                conn.execute(
                    """
                    INSERT INTO community_vote_counts(post_id, tag, count) VALUES(?,?,1)
                    ON CONFLICT(post_id, tag) DO UPDATE SET count = MAX(0, count + 1)
                    """,
                    (post_id, tag),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO community_vote_counts(post_id, tag, count) VALUES(?,?,0)
                    ON CONFLICT(post_id, tag) DO UPDATE SET count = MAX(0, count - 1)
                    """,
                    (post_id, tag),
                )
        conn.commit()
        counts = get_post_vote_counts(conn, post_id)
        return counts, voted_on
    except sqlite3.OperationalError:
        lock_err = True
        raise
    finally:
        conn.close()
        _record_write_stat((time.monotonic() - t0) * 1000.0, lock_err=lock_err)


def migrate_legacy_community(posts_list, votes_dict):
    """Idempotent import from legacy memory/*.json when SQLite tables are empty."""
    conn = connect()
    try:
        post_cnt = conn.execute("SELECT COUNT(*) FROM community_posts").fetchone()[0]
        if post_cnt == 0 and isinstance(posts_list, list):
            for p in posts_list:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                items = p.get("items") or []
                remix_of = (
                    p.get("remix_of") if isinstance(p.get("remix_of"), dict) else None
                )
                parent_id = str((remix_of or {}).get("id") or "")
                now = float(p.get("created_at") or time.time())
                conn.execute(
                    """
                    INSERT OR IGNORE INTO community_posts(
                        id, user_id, author, title, story, grp, items_json, remix_policy,
                        parent_post_id, root_post_id, remix_of_json, diff_summary_json,
                        recipe_hash, version, delete_token, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        str(p["id"]),
                        p.get("user_id"),
                        str(p.get("author") or "深夜旅人"),
                        str(p.get("title") or "我的夜息声景"),
                        str(p.get("story") or ""),
                        str(p.get("group") or "自然"),
                        json.dumps(items, ensure_ascii=False),
                        p.get("remix_policy")
                        if p.get("remix_policy") in VALID_REMIX_POLICIES
                        else "star_to_fork",
                        parent_id,
                        parent_id,
                        json.dumps(remix_of, ensure_ascii=False) if remix_of else "",
                        json.dumps(p.get("diff_summary") or [], ensure_ascii=False),
                        normalize_recipe_hash(items),
                        int(p.get("version") or 1),
                        str(p.get("delete_token") or ""),
                        now,
                        now,
                    ),
                )

        vote_cnt = conn.execute(
            "SELECT COUNT(*) FROM community_vote_counts"
        ).fetchone()[0]
        if vote_cnt == 0 and isinstance(votes_dict, dict):
            for pid, entry in votes_dict.items():
                if not isinstance(entry, dict):
                    continue
                for tag in ALLOWED_VOTE_TAGS:
                    cnt = max(0, int(entry.get(tag, 0) or 0))
                    if cnt > 0:
                        conn.execute(
                            "INSERT OR IGNORE INTO community_vote_counts(post_id, tag, count) VALUES(?,?,?)",
                            (str(pid), tag, cnt),
                        )
        conn.commit()
    finally:
        conn.close()


def get_user_hub_data(user_id, voter_key):
    conn = connect()
    try:
        my_posts = []
        if user_id:
            rows = conn.execute(
                f"SELECT {_POST_COLS} FROM community_posts WHERE user_id=? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
            my_posts = [_row_to_post(r) for r in rows]

        starred_post_ids = []
        if voter_key:
            s_rows = conn.execute(
                """
                SELECT post_id FROM community_user_votes
                WHERE voter_key=? AND tag='borrow'
                ORDER BY created_at DESC
                """,
                (voter_key,),
            ).fetchall()
            starred_post_ids = [r[0] for r in s_rows]

        vote_counts = get_all_vote_counts()
        fork_counts = get_fork_counts_map()

        original_count = 0
        fork_count = 0
        total_stars_received = 0
        my_ids = set()
        for p in my_posts:
            my_ids.add(p["id"])
            is_fork = bool(p.get("parent_post_id")) or bool(
                isinstance(p.get("remix_of"), dict) and p["remix_of"].get("title")
            )
            if is_fork:
                fork_count += 1
            else:
                original_count += 1
            total_stars_received += int(vote_counts.get(p["id"], {}).get("borrow", 0))

        total_forks_received = 0
        if my_ids:
            placeholders = ",".join("?" for _ in my_ids)
            id_tuple = tuple(my_ids)
            row = conn.execute(
                f"""
                SELECT COUNT(DISTINCT id) FROM community_posts
                WHERE (parent_post_id IN ({placeholders}) OR root_post_id IN ({placeholders}))
                  AND id NOT IN ({placeholders})
                """,
                id_tuple + id_tuple + id_tuple,
            ).fetchone()
            total_forks_received = int(row[0] if row else 0)

        return {
            "stats": {
                "original_count": original_count,
                "fork_count": fork_count,
                "total_stars_received": total_stars_received,
                "total_forks_received": total_forks_received,
            },
            "my_posts": my_posts,
            "starred_post_ids": starred_post_ids,
            "fork_counts": fork_counts,
            "vote_counts": vote_counts,
        }
    finally:
        conn.close()


def add_feedback(voter_key, category, content, contact):
    """新增一条意见反馈，返回存好的记录。"""
    conn = connect()
    try:
        fid = "fb_" + secrets.token_hex(6)
        now = time.time()
        conn.execute(
            """
            INSERT INTO feedback
            (id, voter_key, category, content, contact, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'open', ?)
            """,
            (fid, voter_key or "", category, content, contact or "", now),
        )
        conn.commit()
        return {
            "id": fid,
            "category": category,
            "content": content,
            "contact": contact or "",
            "status": "open",
            "created_at": now,
        }
    finally:
        conn.close()


def list_feedback(limit=100, status=None):
    """按时间倒序列出反馈，管理页用。"""
    conn = connect()
    try:
        sql = "SELECT id, voter_key, category, content, contact, status, created_at FROM feedback"
        args = []
        if status in ("open", "done"):
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        return [
            {
                "id": r[0],
                "voter_key": r[1],
                "category": r[2],
                "content": r[3],
                "contact": r[4],
                "status": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]
    finally:
        conn.close()


def set_feedback_status(fid, status):
    conn = connect()
    try:
        cur = conn.execute(
            "UPDATE feedback SET status=? WHERE id=?",
            (status, fid),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_feedback(fid):
    conn = connect()
    try:
        cur = conn.execute("DELETE FROM feedback WHERE id=?", (fid,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


if os.environ.get("AUTH_SELFTEST") == "1":
    init_db()
    name = "selftest_" + secrets.token_hex(3)
    ok, msg = register(name, "goodpass123")
    print("注册:", ok, msg)
    user, msg = login(name, "goodpass123")
    print("正确密码:", user is not None, msg)
    bad, msg = login(name, "wrongpass")
    print("错误密码:", bad is None, msg)
    token = create_session(user["id"])
    print("会话有效:", user_from_token(token) is not None)
    logout(token)
    print("登出后失效:", user_from_token(token) is None)
    save_memory(user["id"], "preferences", {"counts": {"scene_rain": 2}})
    print("记忆读写:", load_memory(user["id"], "preferences"))
