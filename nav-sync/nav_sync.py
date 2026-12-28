#!/usr/bin/env python3
"""导航页账户、配置同步与管理员后台服务（仅依赖 Python 3 标准库）。

部署形态：systemd 常驻，监听 127.0.0.1，由 OpenResty 将 https://guide.szjmhxd.online/api/nav/
反代到本服务。数据存 SQLite；密码使用 PBKDF2-HMAC-SHA256；会话为 HttpOnly Cookie。
管理后台：https://guide.szjmhxd.online/api/nav/admin
"""
import argparse
import base64
import datetime
import getpass
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import random
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COOKIE_NAME = "nav_session"
SESSION_SECONDS = 30 * 24 * 3600
PBKDF2_ITERATIONS = 210_000
MAX_BODY = 12 * 1024 * 1024
DEFAULT_DB = "/var/lib/nav-sync/nav.db"
ADMIN_HTML_PATH = Path(__file__).resolve().parent / "admin.html"
PASSGEN_HTML_PATH = Path(__file__).resolve().parent / "passgen.html"
CORPUS_PATH = Path(os.environ.get("NAV_SYNC_CORPUS") or (Path(__file__).resolve().parent / "poetry_corpus.json"))
DAILY_ITERATIONS = 10_000
# 每日密码日历只需防在线撞库与低成本存储，使用较轻的 PBKDF2 轮数，避免改规则时预生成 365 天过慢
DAILY_HASH_ITERATIONS = 10_000
DAILY_RULE_DEFAULT = "{project}-{hash}"
DAILY_PROJECT_DEFAULT = "guide"
DAILY_PROJECT_RE = re.compile(r"^[a-z0-9_.\-\u4e00-\u9fff]{1,64}$")
DAILY_RULE_VARS = {
    "project": "小写项目标识（如 guide），用于区分不同项目",
    "date": "北京时间当天 YYYYMMDD（页面隐藏变量，如 20261228）",
    "yyyymmdd": "{date} 的别名",
    "yyyy": "4 位年份",
    "mm": "2 位月份",
    "dd": "2 位日期",
    "username": "小写用户名",
    "key": "密钥（同 {seed}，不落库，在密码生成页/CLI 输入）",
    "seed": "{key} 的别名",
    "hash": "PBKDF2 计算的 24 位短横分组校验段（依赖项目、密钥、用户名、隐藏日期与规则）",
}
DAILY_RULE_RE = re.compile(r"\{([a-z0-9_]+)\}")
CST = datetime.timezone(datetime.timedelta(hours=8))
ORIGIN_RE = re.compile(
    r"^https?://([a-z0-9-]+\.)?szjmhxd\.online(:\d+)?$"
    r"|^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    re.I,
)
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]{2,32}$")
LOGIN_LOCK = threading.Lock()
LOGIN_FAILS = {}  # ip -> [timestamps]
LOGIN_WINDOW = 300
LOGIN_MAX_FAILS = 10
CONFIG_KEY = "site_config"

ENGINE_DEFS = {
    "bing": {"name": "必应", "hint": "form=…"},
    "google": {"name": "Google", "hint": "client=…"},
    "baidu": {"name": "百度", "hint": "tn=…"},
    "sogou": {"name": "搜狗", "hint": "sourceid=…"},
    "so360": {"name": "360", "hint": "src=…&ls=…"},
    "duckduckgo": {"name": "DuckDuckGo", "hint": "t=…"},
}
HITOKOTO_CATEGORIES = {
    "a": "动画", "b": "漫画", "c": "游戏", "d": "文学", "e": "原创", "f": "网络",
    "g": "其他", "h": "影视", "i": "诗词", "j": "音乐", "k": "哲学", "l": "抖机灵",
}
SENTENCE_PROVIDERS = ("builtin", "corpus", "hitokoto", "jinrishici", "custom")
POEM_SCENE_LABELS = {
    "mountain": "山水", "river": "江河", "bamboo": "翠竹", "blossom": "花木",
    "lotus": "荷花", "moon": "明月", "snow": "冰雪", "waterfall": "瀑布",
    "willow": "杨柳", "rain": "烟雨", "autumn": "秋色", "spring": "春光",
}
DEFAULT_ENDPOINTS = {
    "corpus": "",
    "hitokoto": "https://v1.hitokoto.cn/",
    "jinrishici": "https://v2.jinrishici.com/sentence",
    "custom": "",
}

DEFAULT_CONFIG = {
    "engines": {k: {"enabled": True, "promo": ""} for k in ENGINE_DEFS},
    "defaultEngine": "bing",
    "sentence": {
        "provider": "corpus",
        "endpoint": "https://v1.hitokoto.cn/",
        "categories": ["i"],
        "minLength": 0,
        "maxLength": 60,
        "textPath": "hitokoto",
        "fromPath": "from",
        "authorPath": "from_who",
        "typePath": "type",
        "token": "",
    },
    "wallpapers": [],
    "dailyPassword": {"rule": DAILY_RULE_DEFAULT, "days": 365, "project": DAILY_PROJECT_DEFAULT},
    "githubOAuth": {
        "enabled": False,
        "clientId": "",
        "clientSecret": "",
        "callbackUrl": "https://guide.szjmhxd.online/api/nav/auth/github/callback",
    },
}


def now_ms():
    return int(time.time() * 1000)


def connect_db(db_path):
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db(db_path):
    con = connect_db(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              username TEXT NOT NULL UNIQUE COLLATE NOCASE,
              pw_salt TEXT NOT NULL,
              pw_hash TEXT NOT NULL,
              iterations INTEGER NOT NULL,
              created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
              token_hash TEXT PRIMARY KEY,
              user_id INTEGER NOT NULL,
              expires_at INTEGER NOT NULL,
              created_at INTEGER NOT NULL,
              method TEXT NOT NULL DEFAULT 'password',
              FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS prefs (
              user_id INTEGER PRIMARY KEY,
              payload TEXT NOT NULL,
              updated_at INTEGER NOT NULL,
              FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS settings (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_passwords (
              username TEXT NOT NULL COLLATE NOCASE,
              day TEXT NOT NULL,
              pw_salt TEXT NOT NULL,
              pw_hash TEXT NOT NULL,
              iterations INTEGER NOT NULL,
              PRIMARY KEY (username, day)
            );
            CREATE TABLE IF NOT EXISTS oauth_states (
              state TEXT PRIMARY KEY,
              mode TEXT NOT NULL,
              user_id INTEGER,
              next_path TEXT NOT NULL,
              created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
            """
        )
        cols = {row["name"] for row in con.execute("PRAGMA table_info(users)").fetchall()}
        if "role" not in cols:
            con.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        if "disabled" not in cols:
            con.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
        for col, typ in (
            ("github_id", "TEXT"),
            ("github_login", "TEXT"),
            ("github_avatar", "TEXT"),
            ("github_linked_at", "INTEGER"),
        ):
            if col not in cols:
                con.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_github_id "
            "ON users(github_id) WHERE github_id IS NOT NULL AND github_id <> ''"
        )
        sess_cols = {row["name"] for row in con.execute("PRAGMA table_info(sessions)").fetchall()}
        if "method" not in sess_cols:
            con.execute("ALTER TABLE sessions ADD COLUMN method TEXT NOT NULL DEFAULT 'password'")
        # 首次升级或从未指定管理员时，把最早创建的账号设为管理员
        admin_count = con.execute("SELECT COUNT(*) AS n FROM users WHERE role='admin'").fetchone()["n"]
        if admin_count == 0:
            first = con.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
            if first:
                con.execute("UPDATE users SET role='admin' WHERE id=?", (first["id"],))
        con.commit()
    finally:
        con.close()
    try:
        os.chmod(str(db_path), 0o600)
    except OSError:
        pass


def hash_password(password, iterations=PBKDF2_ITERATIONS):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return (
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
        int(iterations),
    )


def verify_password(password, salt_b64, hash_b64, iterations):
    try:
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations)
        )
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def token_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def read_new_password():
    env = os.environ.get("NAV_SYNC_PASSWORD", "")
    if env:
        return env
    p1 = getpass.getpass("设置密码（至少 8 位）: ")
    if len(p1) < 8:
        raise SystemExit("密码至少 8 位")
    p2 = getpass.getpass("再次输入密码: ")
    if p1 != p2:
        raise SystemExit("两次输入的密码不一致")
    return p1


# ---------- 管理员每日轮换密码 ----------
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"


def cst_day(offset_days=0):
    return (datetime.datetime.now(CST).date() + datetime.timedelta(days=offset_days)).isoformat()


def crockford_base32(data):
    bits = 0
    value = 0
    out = []
    for byte in data:
        value = (value << 8) | byte
        bits += 8
        while bits >= 5:
            out.append(CROCKFORD[(value >> (bits - 5)) & 31])
            bits -= 5
    if bits:
        out.append(CROCKFORD[(value << (5 - bits)) & 31])
    return "".join(out)


def validate_daily_project(project):
    """项目标识：小写字母、数字、中文、下划线、点、短横线，1~64 位。"""
    p = str(project or "").strip().lower()
    if not p or not DAILY_PROJECT_RE.match(p):
        raise ValueError("项目标识需为 1~64 位字母、数字、中文、下划线、点或短横线")
    return p


def validate_daily_rule(rule):
    """校验每日密码规则模板：允许变量 {project}/{date}/{yyyymmdd}/{yyyy}/{mm}/{dd}/{username}/{key}/{seed}/{hash} 与普通文本。"""
    r = str(rule or "").strip()
    if not r:
        raise ValueError("每日密码规则不能为空")
    if len(r) > 120:
        raise ValueError("每日密码规则不能超过 120 个字符")
    def _check(m):
        name = m.group(1)
        if name not in DAILY_RULE_VARS:
            raise ValueError("不支持的规则变量 {" + name + "}")
        return ""
    rest = DAILY_RULE_RE.sub(_check, r)
    if "{" in rest or "}" in rest:
        raise ValueError("规则中的花括号未闭合或格式无效")
    return r


def daily_rule_vars(rule):
    return set(DAILY_RULE_RE.findall(str(rule or "")))


def daily_rule_requires_seed(rule):
    return bool({"key", "seed", "hash"} & daily_rule_vars(rule))


def derive_daily_hash(seed, username, day, rule, project):
    """与 passgen.html 一致：PBKDF2-HMAC-SHA256(密钥, nav-sync-daily-v3|项目|小写用户名|YYYY-MM-DD|规则) -> 24 位 Crockford Base32。"""
    material = f"nav-sync-daily-v3|{project}|{username.strip().lower()}|{day}|{rule}".encode("utf-8")
    dk = hashlib.pbkdf2_hmac("sha256", str(seed or "").encode("utf-8"), material, DAILY_ITERATIONS, dklen=15)
    raw = crockford_base32(dk)
    return "-".join(raw[i:i + 4] for i in range(0, 24, 4))


def render_daily_password(rule, username, seed, day, project):
    """按管理员配置的规则模板渲染某天密码。默认规则 {project}-{hash}；日期是隐藏变量。"""
    rule = validate_daily_rule(rule)
    project = validate_daily_project(project)
    try:
        datetime.date.fromisoformat(str(day))
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    yyyy, mm, dd = str(day).split("-")
    date = yyyy + mm + dd
    uname = str(username or "").strip().lower()
    seed_s = str(seed or "")

    def _repl(m):
        name = m.group(1)
        if name == "project":
            return project
        if name in ("date", "yyyymmdd"):
            return date
        if name == "yyyy":
            return yyyy
        if name == "mm":
            return mm
        if name == "dd":
            return dd
        if name == "username":
            return uname
        if name in ("key", "seed"):
            return seed_s
        if name == "hash":
            return derive_daily_hash(seed_s, uname, str(day), rule, project)
        raise ValueError("不支持的规则变量 {" + name + "}")

    pw = DAILY_RULE_RE.sub(_repl, rule)
    if not pw or len(pw) > 200:
        raise ValueError("规则生成的密码为空或超过 200 个字符")
    return pw


def read_daily_seed(required=True):
    if not required:
        return ""
    env = os.environ.get("NAV_SYNC_DAILY_SEED", "")
    if env:
        if len(env) < 8:
            raise SystemExit("密钥至少 8 位")
        return env
    s1 = getpass.getpass("设置每日密码密钥（至少 8 位，只用于生成日历哈希，不落库）: ")
    if len(s1) < 8:
        raise SystemExit("密钥至少 8 位")
    s2 = getpass.getpass("再次输入密钥: ")
    if s1 != s2:
        raise SystemExit("两次输入的密钥不一致")
    return s1


def regenerate_daily_calendars(con, rule, seed, usernames, days, project):
    """为给定管理员列表重新生成从北京时间今天起 days 天的每日密码哈希（不保存密钥/明文）。"""
    rule = validate_daily_rule(rule)
    project = validate_daily_project(project)
    if daily_rule_requires_seed(rule) and len(str(seed or "")) < 8:
        raise ValueError("当前规则包含 {key}/{seed}/{hash}，需要至少 8 位密钥")
    if days < 1 or days > 3660:
        days = 365
    today = datetime.datetime.now(CST).date()
    total = 0
    for username in usernames:
        key_name = str(username).strip().lower()
        row = con.execute("SELECT role FROM users WHERE lower(username)=?", (key_name,)).fetchone()
        if not row or row["role"] != "admin":
            continue
        con.execute("DELETE FROM daily_passwords WHERE username=?", (key_name,))
        rows = []
        for i in range(days):
            day = (today + datetime.timedelta(days=i)).isoformat()
            pw = render_daily_password(rule, key_name, seed, day, project)
            salt, pw_hash, iterations = hash_password(pw, DAILY_HASH_ITERATIONS)
            rows.append((key_name, day, salt, pw_hash, iterations))
        con.executemany(
            "INSERT INTO daily_passwords(username, day, pw_salt, pw_hash, iterations) VALUES (?,?,?,?,?)",
            rows,
        )
        total += len(rows)
    return total


def validate_username(username):
    if not USERNAME_RE.match(username or ""):
        raise SystemExit("用户名需为 2~32 位字母、数字、下划线、点、短横线或中文")


# ---------- 站点配置（数据库存储，公开接口脱敏） ----------

def _clean_url(value, max_len=500):
    v = str(value or "").strip()
    if not v:
        return ""
    if len(v) > max_len:
        v = v[:max_len]
    try:
        p = urllib.parse.urlsplit(v)
        if p.scheme not in ("http", "https") or not p.netloc:
            return ""
    except Exception:
        return ""
    return v


def _clean_promo(value):
    v = str(value or "").strip()
    v = re.sub(r"^[?&]+", "", v)
    return v[:300]


def _int_range(value, lo, hi, default):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def normalize_config(raw, existing=None, strict=False):
    raw = raw if isinstance(raw, dict) else {}
    existing = existing if isinstance(existing, dict) else DEFAULT_CONFIG
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))

    # 搜索引擎：推广参数与启用状态只允许管理员配置
    engines_in = raw.get("engines") if isinstance(raw.get("engines"), dict) else {}
    engines_out = {}
    for eid in ENGINE_DEFS:
        item = engines_in.get(eid) if isinstance(engines_in.get(eid), dict) else {}
        engines_out[eid] = {
            "enabled": bool(item.get("enabled", True)),
            "promo": _clean_promo(item.get("promo", "")),
        }
    if not any(v["enabled"] for v in engines_out.values()):
        engines_out["bing"]["enabled"] = True
    default_engine = str(raw.get("defaultEngine") or "bing")
    if default_engine not in ENGINE_DEFS or not engines_out[default_engine]["enabled"]:
        default_engine = next((k for k in ENGINE_DEFS if engines_out[k]["enabled"]), "bing")
    cfg["engines"] = engines_out
    cfg["defaultEngine"] = default_engine

    # 每日一句来源
    s_in = raw.get("sentence") if isinstance(raw.get("sentence"), dict) else {}
    existing_s = existing.get("sentence") if isinstance(existing.get("sentence"), dict) else {}
    provider = str(s_in.get("provider") or "corpus")
    if provider not in SENTENCE_PROVIDERS:
        provider = "corpus"
    endpoint = _clean_url(s_in.get("endpoint", ""))
    if provider in ("hitokoto", "jinrishici", "custom") and not endpoint:
        endpoint = DEFAULT_ENDPOINTS.get(provider, "")
    cats = s_in.get("categories")
    if not isinstance(cats, list):
        cats = existing_s.get("categories") if isinstance(existing_s.get("categories"), list) else ["i"]
    cats = [c for c in HITOKOTO_CATEGORIES if str(c) in cats]
    if provider == "hitokoto" and not cats:
        cats = ["i"]
    min_len = _int_range(s_in.get("minLength", 0), 0, 1000, 0)
    max_len = _int_range(s_in.get("maxLength", 60), 1, 1000, 60)
    if max_len <= min_len:
        max_len = max(min_len + 1, 60)
    if s_in.get("clearToken"):
        token = ""
    elif isinstance(s_in.get("token"), str) and s_in.get("token").strip():
        token = s_in.get("token").strip()[:500]
    else:
        token = str(existing_s.get("token") or "")
    cfg["sentence"] = {
        "provider": provider,
        "endpoint": endpoint or DEFAULT_ENDPOINTS.get(provider, ""),
        "categories": cats,
        "minLength": min_len,
        "maxLength": max_len,
        "textPath": str(s_in.get("textPath") or "hitokoto")[:80],
        "fromPath": str(s_in.get("fromPath") or "from")[:80],
        "authorPath": str(s_in.get("authorPath") or "from_who")[:80],
        "typePath": str(s_in.get("typePath") or "type")[:80],
        "token": token,
    }

    # 壁纸池：可按 Hitokoto 分类匹配，后续扩展新 provider 只需增加 type
    walls_in = raw.get("wallpapers") if isinstance(raw.get("wallpapers"), list) else []
    walls = []
    seen_ids = set()
    for i, w in enumerate(walls_in[:30]):
        if not isinstance(w, dict):
            continue
        wid = re.sub(r"[^A-Za-z0-9_-]", "", str(w.get("id") or ""))[:40] or f"wall-{i+1}"
        while wid in seen_ids:
            wid += "-x"
        seen_ids.add(wid)
        wtype = w.get("type") if w.get("type") in ("url", "bing") else "url"
        category = str(w.get("category") or "*")
        if category != "*" and category not in HITOKOTO_CATEGORIES:
            category = "*"
        urls = []
        if wtype == "url":
            raw_urls = w.get("urls") if isinstance(w.get("urls"), list) else []
            for u in raw_urls[:20]:
                cu = _clean_url(u, 1000)
                if cu:
                    urls.append(cu)
        wtags = w.get("tags") if isinstance(w.get("tags"), list) else []
        tags = []
        for t in wtags[:12]:
            ct = re.sub(r"\s+", "", str(t or ""))[:20]
            if ct and ct not in tags:
                tags.append(ct)
        walls.append({
            "id": wid,
            "name": str(w.get("name") or "壁纸")[:60],
            "category": category,
            "tags": tags,
            "type": wtype,
            "urls": urls,
            "enabled": bool(w.get("enabled", True)),
        })
    cfg["wallpapers"] = walls

    # 每日密码规则：默认 {date}（北京时间 YYYYMMDD），管理员可增加 {username}/{seed}/{hash} 等变量
    dp_in = raw.get("dailyPassword") if isinstance(raw.get("dailyPassword"), dict) else {}
    existing_dp = existing.get("dailyPassword") if isinstance(existing.get("dailyPassword"), dict) else {}
    raw_rule = dp_in.get("rule", existing_dp.get("rule", DAILY_RULE_DEFAULT))
    try:
        daily_rule = validate_daily_rule(raw_rule)
    except ValueError:
        if strict:
            raise
        daily_rule = DAILY_RULE_DEFAULT
    raw_project = dp_in.get("project", existing_dp.get("project", DAILY_PROJECT_DEFAULT))
    try:
        daily_project = validate_daily_project(raw_project)
    except ValueError:
        if strict:
            raise
        daily_project = DAILY_PROJECT_DEFAULT
    daily_days = _int_range(dp_in.get("days", existing_dp.get("days", 365)), 1, 3660, 365)
    cfg["dailyPassword"] = {"rule": daily_rule, "days": daily_days, "project": daily_project}

    # GitHub OAuth：管理员填写 GitHub OAuth App 的 Client ID / Client Secret 后启用
    gh_in = raw.get("githubOAuth") if isinstance(raw.get("githubOAuth"), dict) else {}
    existing_gh = existing.get("githubOAuth") if isinstance(existing.get("githubOAuth"), dict) else {}
    gh_enabled = bool(gh_in.get("enabled", existing_gh.get("enabled", False)))
    gh_client_id = re.sub(r"[^A-Za-z0-9._-]", "", str(gh_in.get("clientId", existing_gh.get("clientId", "")) or ""))[:100]
    if gh_in.get("clearClientSecret"):
        gh_secret = ""
    else:
        raw_secret = gh_in.get("clientSecret")
        gh_secret = str(raw_secret).strip()[:256] if raw_secret else str(existing_gh.get("clientSecret") or "")
    gh_callback = str(gh_in.get("callbackUrl", existing_gh.get("callbackUrl", "")) or "").strip()[:500]
    if gh_callback and not re.match(r"^https?://", gh_callback, re.I):
        if strict:
            raise ValueError("GitHub OAuth 回调地址必须以 https:// 或 http:// 开头")
        gh_callback = DEFAULT_CONFIG["githubOAuth"]["callbackUrl"]
    if not gh_callback:
        gh_callback = DEFAULT_CONFIG["githubOAuth"]["callbackUrl"]
    if strict and gh_enabled and (not gh_client_id or not gh_secret):
        raise ValueError("启用 GitHub 登录需要同时填写 Client ID 和 Client Secret")
    cfg["githubOAuth"] = {
        "enabled": gh_enabled,
        "clientId": gh_client_id,
        "clientSecret": gh_secret,
        "callbackUrl": gh_callback,
    }
    return cfg


def load_config(con=None):
    own = con is None
    if own:
        con = connect_db(CONFIG_DB_PATH[0])
    try:
        row = con.execute("SELECT value FROM settings WHERE key=?", (CONFIG_KEY,)).fetchone()
        raw = None
        if row:
            try:
                raw = json.loads(row["value"])
            except Exception:
                raw = None
        return normalize_config(raw, DEFAULT_CONFIG)
    finally:
        if own:
            con.close()


CONFIG_DB_PATH = [DEFAULT_DB]


def save_config(con, cfg):
    con.execute(
        "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (CONFIG_KEY, json.dumps(cfg, ensure_ascii=False, separators=(",", ":")), now_ms()),
    )
    con.commit()


def public_config(cfg):
    """移除所有密钥，只返回前端需要的公开配置。"""
    out = json.loads(json.dumps(cfg))
    for e in (out.get("engines") or {}).values():
        if not e.get("enabled"):
            e["promo"] = ""
    s = out.setdefault("sentence", {})
    has_token = bool(s.get("token"))
    s.pop("token", None)
    s["hasToken"] = has_token
    # 每日密码规则由 /api/nav/passgen/rule 单独提供，导航页配置无需暴露
    out.pop("dailyPassword", None)
    gh = out.pop("githubOAuth", None) or {}
    out["github"] = {"enabled": bool(gh.get("enabled") and gh.get("clientId") and gh.get("clientSecret"))}
    out["stats"] = {"corpusCount": corpus_count(), "matchedPoemCount": len(matched_corpus_poems(cfg))}
    return out


def admin_config(cfg):
    out = json.loads(json.dumps(cfg))
    s = out.setdefault("sentence", {})
    has_token = bool(s.get("token"))
    s["token"] = ""
    s["hasToken"] = has_token
    gh = out.setdefault("githubOAuth", {})
    has_secret = bool(gh.get("clientSecret"))
    gh["clientSecret"] = ""
    gh["hasClientSecret"] = has_secret
    return out


# ---------- GitHub OAuth ----------

def github_oauth_settings(cfg):
    gh = cfg.get("githubOAuth") or {}
    client_id = str(gh.get("clientId") or "").strip()
    client_secret = str(gh.get("clientSecret") or "").strip()
    callback = str(gh.get("callbackUrl") or "").strip() or DEFAULT_CONFIG["githubOAuth"]["callbackUrl"]
    ready = bool(gh.get("enabled") and client_id and client_secret and callback)
    return {"ready": ready, "clientId": client_id, "clientSecret": client_secret, "callbackUrl": callback}


def github_exchange_code(settings, code):
    body = urllib.parse.urlencode({
        "client_id": settings["clientId"],
        "client_secret": settings["clientSecret"],
        "code": code,
        "redirect_uri": settings["callbackUrl"],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://github.com/login/oauth/access_token",
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "GuideNav/3.0",
        },
        method="POST",
    )
    with _upstream_opener().open(req, timeout=12) as resp:
        raw = resp.read(256 * 1024)
    data = json.loads(raw.decode("utf-8", "replace"))
    token = str(data.get("access_token") or "")
    if not token:
        raise ValueError(str(data.get("error_description") or data.get("error") or "GitHub 未返回 access_token")[:160])
    return token


def github_fetch_user(access_token):
    req = urllib.request.Request(
        "https://api.github.com/user",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + access_token,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "GuideNav/3.0",
        },
    )
    with _upstream_opener().open(req, timeout=12) as resp:
        raw = resp.read(512 * 1024)
    data = json.loads(raw.decode("utf-8", "replace"))
    gid = data.get("id")
    login = str(data.get("login") or "").strip()
    if not gid or not login:
        raise ValueError("GitHub 用户信息不完整")
    return {
        "id": str(gid)[:64],
        "login": login[:100],
        "avatar": str(data.get("avatar_url") or "")[:500],
    }


def _safe_next_path(value, default="/"):
    value = str(value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\r" in value or "\n" in value:
        return default
    return value[:300]


# ---------- 每日一句 / 壁纸抓取 ----------

OUTBOUND_PROXY = os.environ.get("NAV_SYNC_PROXY", "").strip()


def _upstream_opener():
    """服务端访问外网（Wallhaven/Bing 等）的可选出站代理：NAV_SYNC_PROXY=http://127.0.0.1:7890。"""
    if OUTBOUND_PROXY:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": OUTBOUND_PROXY, "https": OUTBOUND_PROXY}))
    return urllib.request.build_opener()


def http_get_json(url, headers=None, timeout=7, max_bytes=512 * 1024):
    req = urllib.request.Request(url, headers={
        "User-Agent": "GuideNav/3.0 (https://guide.szjmhxd.online)",
        "Accept": "application/json,text/plain,*/*",
        **(headers or {}),
    })
    with _upstream_opener().open(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("upstream response too large")
        return json.loads(raw.decode("utf-8", "replace"))


def dig(data, path):
    cur = data
    for part in str(path or "").split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return None
        else:
            return None
    return cur


def _append_query(url, params):
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    q.extend(params)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), parts.fragment))


def _poem_matches_wallpaper(poem, wallpaper):
    if not isinstance(wallpaper, dict) or wallpaper.get("enabled") is False:
        return False
    if wallpaper.get("type") != "url":
        return False
    urls = wallpaper.get("urls")
    if not isinstance(urls, list) or not urls:
        return False
    raw_tags = poem.get("g") if isinstance(poem.get("g"), list) else []
    have = {str(t or "").strip().lower() for t in raw_tags if str(t or "").strip()}
    scene = str(poem.get("s") or "")
    if scene:
        have.add(scene.lower())
        if POEM_SCENE_LABELS.get(scene):
            have.add(POEM_SCENE_LABELS[scene].lower())
    theme = str(poem.get("c") or "")
    if theme:
        have.add(theme.lower())
    tags = wallpaper.get("tags") if isinstance(wallpaper.get("tags"), list) else []
    return any(str(t or "").strip().lower() in have for t in tags if str(t or "").strip())


def matched_corpus_poems(cfg):
    """返回标签能命中已启用图片壁纸的诗词（不含仅靠“全部分类”兜底的壁纸）。"""
    walls = (cfg or {}).get("wallpapers") or []
    if not isinstance(walls, list) or not walls:
        return []
    usable = [w for w in walls if isinstance(w, dict) and w.get("enabled") is not False
              and w.get("type") == "url" and isinstance(w.get("urls"), list) and w.get("urls")]
    if not usable:
        return []
    return [p for p in load_corpus() if any(_poem_matches_wallpaper(p, w) for w in usable)]


def _pick_corpus_poem(poems, nonce):
    if nonce:
        return poems[random.SystemRandom().randrange(len(poems))]
    digest = hashlib.sha256(cst_day().encode("utf-8")).digest()
    return poems[int.from_bytes(digest[:8], "big") % len(poems)]


def fetch_sentence(cfg, timeout=7, nonce=None, source=None, scope=None, cats=None):
    s = cfg.get("sentence", {})
    provider = s.get("provider", "builtin")
    if source in ("poem", "hitokoto"):
        provider = "corpus" if source == "poem" else "hitokoto"
    if provider == "builtin":
        return {"ok": True, "provider": "builtin", "sentence": None}
    if provider == "corpus":
        poems = load_corpus()
        if not poems:
            raise ValueError("尚未导入古诗词语料（poetry_corpus.json 不存在）")
        want_scope = "matched" if scope == "matched" else "all"
        if want_scope == "matched":
            poems = matched_corpus_poems(cfg)
            if not poems:
                raise ValueError("当前没有与分类壁纸适配的诗词，请先在管理后台配置带标签的壁纸")
        poem = _pick_corpus_poem(poems, nonce)
        sentence = {
            "text": poem.get("q", "")[:300],
            "from": poem.get("t", "")[:120],
            "author": poem.get("a", "")[:80],
            "type": "i",
            "categoryLabel": HITOKOTO_CATEGORIES["i"],
            "source": "corpus",
            "dynasty": poem.get("d", ""),
            "scene": poem.get("s", ""),
            "theme": poem.get("c", ""),
            "tags": poem.get("g", [])[:12],
            "uuid": str(poem.get("i", ""))[:80],
            "scope": want_scope,
        }
        return {"ok": True, "provider": "corpus", "sentence": sentence}
    if source == "hitokoto":
        endpoint = s.get("endpoint") if s.get("provider") == "hitokoto" and s.get("endpoint") else DEFAULT_ENDPOINTS["hitokoto"]
    else:
        endpoint = s.get("endpoint") or DEFAULT_ENDPOINTS.get(provider, "")
    if not endpoint:
        raise ValueError("未配置每日一句接口地址")
    token = s.get("token") or ""
    headers = {}
    if token:
        if provider == "jinrishici":
            headers["X-User-Token"] = token
        elif provider == "custom":
            headers["Authorization"] = "Bearer " + token
        elif provider == "hitokoto":
            headers["Authorization"] = "Bearer " + token

    if provider == "hitokoto":
        params = [("encode", "json")]
        if source == "hitokoto":
            hit_cats = [c for c in (cats or []) if c in HITOKOTO_CATEGORIES]
            if not hit_cats:
                hit_cats = ["a", "c", "h", "j"]
        else:
            hit_cats = list(s.get("categories") or [])
        for c in hit_cats:
            params.append(("c", c))
        if s.get("minLength"):
            params.append(("min_length", str(s["minLength"])))
        if s.get("maxLength"):
            params.append(("max_length", str(s["maxLength"])))
        url = _append_query(endpoint, params)
        data = http_get_json(url, headers=headers, timeout=timeout)
        text = str(data.get("hitokoto") or "").strip()
        if not text:
            raise ValueError("接口未返回 hitokoto 文本")
        stype = str(data.get("type") or "g")
        if stype not in HITOKOTO_CATEGORIES:
            stype = "g"
        sentence = {
            "text": text[:300],
            "from": str(data.get("from") or "")[:120],
            "author": str(data.get("from_who") or "")[:80],
            "type": stype,
            "categoryLabel": HITOKOTO_CATEGORIES.get(stype, "其他"),
            "source": "hitokoto",
            "uuid": str(data.get("uuid") or "")[:80],
        }
    elif provider == "jinrishici":
        data = http_get_json(endpoint, headers=headers, timeout=timeout)
        root = data.get("data") if isinstance(data.get("data"), dict) else {}
        text = str(root.get("content") or "").strip()
        if not text:
            raise ValueError("今日诗词接口未返回 content")
        origin = root.get("origin") if isinstance(root.get("origin"), dict) else {}
        sentence = {
            "text": text[:300],
            "from": str(origin.get("title") or "")[:120],
            "author": str(origin.get("author") or "")[:80],
            "type": "i",
            "categoryLabel": HITOKOTO_CATEGORIES["i"],
            "source": "jinrishici",
            "uuid": "",
        }
    else:  # custom
        data = http_get_json(endpoint, headers=headers, timeout=timeout)
        text = dig(data, s.get("textPath") or "text")
        if not isinstance(text, (str, int, float)) or not str(text).strip():
            raise ValueError("自定义接口未在指定路径找到文本")
        raw_type = dig(data, s.get("typePath") or "type")
        stype = str(raw_type) if raw_type in HITOKOTO_CATEGORIES else "g"
        sentence = {
            "text": str(text).strip()[:300],
            "from": str(dig(data, s.get("fromPath") or "from") or "")[:120],
            "author": str(dig(data, s.get("authorPath") or "from_who") or "")[:80],
            "type": stype,
            "categoryLabel": HITOKOTO_CATEGORIES.get(stype, "其他"),
            "source": "custom",
            "uuid": "",
        }
    return {"ok": True, "provider": provider, "sentence": sentence}


BING_LOCK = threading.Lock()
BING_CACHE = {"at": 0, "data": None}


def fetch_bing_wallpaper():
    with BING_LOCK:
        if BING_CACHE["data"] and time.time() - BING_CACHE["at"] < 3600:
            return BING_CACHE["data"]
        data = http_get_json(
            "https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=1&mkt=zh-CN",
            timeout=8,
        )
        images = data.get("images") if isinstance(data, dict) else None
        if not isinstance(images, list) or not images:
            raise ValueError("Bing 壁纸接口无返回")
        img = images[0]
        url = str(img.get("url") or "")
        if not url and img.get("urlbase"):
            url = str(img.get("urlbase")) + "_1920x1080.jpg"
        if url.startswith("/"):
            url = "https://www.bing.com" + url
        if not url.startswith("https://"):
            raise ValueError("Bing 壁纸地址无效")
        out = {
            "ok": True,
            "url": url,
            "title": str(img.get("title") or "Bing 每日壁纸")[:120],
            "copyright": str(img.get("copyright") or "")[:300],
        }
        BING_CACHE["at"] = time.time()
        BING_CACHE["data"] = out
        return out


# ---------- 语料（ChinesePoetryLibrary 整理结果） ----------

CORPUS_LOCK = threading.Lock()
CORPUS_CACHE = {"mtime": None, "data": [], "meta": {}}


def load_corpus():
    try:
        mtime = CORPUS_PATH.stat().st_mtime
    except OSError:
        return []
    with CORPUS_LOCK:
        if CORPUS_CACHE["mtime"] != mtime:
            try:
                raw = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
                poems = raw.get("poems") if isinstance(raw, dict) else raw
                CORPUS_CACHE["data"] = [p for p in (poems or []) if isinstance(p, dict) and p.get("q")]
                CORPUS_CACHE["meta"] = raw.get("meta", {}) if isinstance(raw, dict) else {}
                CORPUS_CACHE["mtime"] = mtime
            except Exception:
                CORPUS_CACHE["data"] = []
        return CORPUS_CACHE["data"]


def corpus_count():
    return len(load_corpus())


# ---------- 用户自选壁纸来源（服务端代理 + 缓存，密钥不写日志） ----------

WALLPAPER_LOCK = threading.Lock()
WALLPAPER_CACHE = {}  # key -> (expires, data)
WALLPAPER_TTL = 300
IMG_SIG_KEY = secrets.token_bytes(32)
IMG_MAX_BYTES = 15 * 1024 * 1024


def _img_sig(url):
    return hmac.new(IMG_SIG_KEY, url.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _with_proxy(out):
    """给壁纸结果加同源代理地址：部分图源带 CORP/防盗链响应头，浏览器直连会被拦截。"""
    url = out.get("url") if isinstance(out, dict) else None
    if _is_http_url(url):
        out["proxyUrl"] = "/api/nav/wallpaper/img?url=" + urllib.parse.quote(url, safe="") + "&sig=" + _img_sig(url)
    return out


def _cache_get(cache_key):
    with WALLPAPER_LOCK:
        item = WALLPAPER_CACHE.get(cache_key)
        if item and item[0] > time.time():
            return item[1]
        if item:
            WALLPAPER_CACHE.pop(cache_key, None)
    return None


def _cache_put(cache_key, value, ttl=WALLPAPER_TTL):
    with WALLPAPER_LOCK:
        if len(WALLPAPER_CACHE) > 400:
            now = time.time()
            for k in [k for k, v in WALLPAPER_CACHE.items() if v[0] <= now]:
                WALLPAPER_CACHE.pop(k, None)
            while len(WALLPAPER_CACHE) > 350:
                WALLPAPER_CACHE.pop(next(iter(WALLPAPER_CACHE)))
        WALLPAPER_CACHE[cache_key] = (time.time() + ttl, value)


def _clean_api_key(value, max_len=120):
    v = str(value or "").strip()
    if not v:
        return ""
    if not re.match(r"^[A-Za-z0-9_.\-]{1,%d}$" % max_len, v):
        raise ValueError("API 密钥格式不正确")
    return v


def _host_is_public(host, port):
    """阻止自定义接口访问本机/内网地址（SSRF 防护）。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def _public_http_url(value, max_len=800):
    v = str(value or "").strip()
    if not v or len(v) > max_len:
        raise ValueError("接口地址无效")
    p = urllib.parse.urlsplit(v)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("接口地址必须以 http:// 或 https:// 开头")
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        raise ValueError("接口端口无效")
    if not _host_is_public(p.hostname, port):
        raise ValueError("接口地址不能指向本机或内网")
    return v


def _redact_for_cache(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]


def fetch_wallhaven_wallpaper(query, key="", cat="all", nonce=""):
    key = _clean_api_key(key, 80)
    q = re.sub(r"\s+", " ", str(query or "")).strip()[:64]
    if not q:
        q = "landscape"
    cats = {"anime": "010", "general": "100", "all": "111"}.get(str(cat), "111")
    cache_key = "wallhaven|" + _redact_for_cache(f"{q}|{cats}|{key}|{str(nonce or '')[:64]}")
    hit = _cache_get(cache_key)
    if hit:
        return hit
    params = [
        ("q", q), ("categories", cats), ("purity", "100"), ("sorting", "random"),
        ("atleast", "1920x1080"), ("ratios", "16x9"), ("page", "1"),
    ]
    if key:
        params.append(("apikey", key))
    url = "https://wallhaven.cc/api/v1/search?" + urllib.parse.urlencode(params)
    data = http_get_json(url, timeout=8, max_bytes=2 * 1024 * 1024)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("Wallhaven 未返回壁纸")
    first = next((x for x in items if isinstance(x, dict) and _is_http_url(x.get("path"))), None)
    if not first:
        raise ValueError("Wallhaven 返回中没有可用图片")
    wid = str(first.get("id") or "")
    out = {
        "ok": True,
        "url": first.get("path"),
        "source": "wallhaven",
        "title": ("Wallhaven #" + wid) if wid else "Wallhaven 壁纸",
        "page": ("https://wallhaven.cc/w/" + wid) if wid else "",
        "resolution": str(first.get("resolution") or ""),
    }
    out = _with_proxy(out)
    _cache_put(cache_key, out)
    return out


NEKOS_CATEGORIES = ("neko", "waifu", "husbando", "kitsune")


def fetch_nekos_wallpaper(category="neko"):
    cat = str(category or "neko").lower()
    if cat not in NEKOS_CATEGORIES:
        raise ValueError("不支持的 nekos.best 分类")
    data = http_get_json("https://nekos.best/api/v2/%s?amount=1" % cat, timeout=8, max_bytes=512 * 1024)
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        raise ValueError("nekos.best 未返回图片")
    first = results[0] if isinstance(results[0], dict) else {}
    url = first.get("url")
    if not _is_http_url(url):
        raise ValueError("nekos.best 返回的图片地址无效")
    return _with_proxy({
        "ok": True,
        "url": url,
        "source": "nekos",
        "title": "nekos.best · " + cat,
        "credit": str(first.get("artist_name") or "")[:80],
        "page": str(first.get("source_url") or "")[:300],
    })


def _is_http_url(value):
    if not isinstance(value, str):
        return False
    try:
        p = urllib.parse.urlsplit(value)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def fetch_custom_wallpaper(url, key="", nonce=""):
    target = _public_http_url(url)
    key = _clean_api_key(key, 200)
    cache_key = "custom|" + _redact_for_cache(f"{target}|{key}|{str(nonce or '')[:64]}")
    hit = _cache_get(cache_key)
    if hit:
        return hit
    headers = {"Authorization": "Bearer " + key} if key else {}
    data = http_get_json(target, headers=headers, timeout=8, max_bytes=512 * 1024)
    candidates = [
        dig(data, "url"), dig(data, "data.url"), dig(data, "data.0.url"), dig(data, "results.0.url"),
        dig(data, "image"), dig(data, "img"), dig(data, "src"), dig(data, "data.0.image"), dig(data, "data.0.src"),
    ]
    if isinstance(data, dict) and _is_http_url(data.get("url")):
        candidates.insert(0, data.get("url"))
    img = next((c for c in candidates if _is_http_url(c)), None)
    if not img:
        raise ValueError("自定义壁纸接口未返回图片地址（需包含 url、data.url 或 results[0].url）")
    out = {
        "ok": True,
        "url": img,
        "source": "custom",
        "title": str(dig(data, "title") or dig(data, "data.title") or dig(data, "data.0.title") or "自定义壁纸")[:120],
        "page": str(dig(data, "page") or dig(data, "data.0.page") or "")[:300],
    }
    out = _with_proxy(out)
    _cache_put(cache_key, out, ttl=120)
    return out


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _public_http_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_wallpaper_image(url, sig):
    """同源图片代理：只允许带有效签名的公网图片地址，防止被当作任意代理。"""
    if not hmac.compare_digest(str(sig or ""), _img_sig(str(url or ""))):
        raise ValueError("图片签名无效")
    target = _public_http_url(url)
    handlers = [_PublicRedirectHandler()]
    if OUTBOUND_PROXY:
        handlers.insert(0, urllib.request.ProxyHandler({"http": OUTBOUND_PROXY, "https": OUTBOUND_PROXY}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(target, headers={
        "User-Agent": "GuideNav/3.0 (https://guide.szjmhxd.online)",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    })
    with opener.open(req, timeout=15) as resp:
        ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if not ct.startswith("image/"):
            raise ValueError("上游返回的不是图片")
        data = resp.read(IMG_MAX_BYTES + 1)
        if len(data) > IMG_MAX_BYTES:
            raise ValueError("图片过大（超过 15MB）")
        if not data:
            raise ValueError("图片内容为空")
        return data, ct


# ---------- CLI ----------

def cmd_add_user(args):
    validate_username(args.username)
    password = read_new_password()
    if len(password) < 8:
        raise SystemExit("密码至少 8 位")
    init_db(args.db)
    salt, pw_hash, iterations = hash_password(password)
    role = "admin" if getattr(args, "admin", False) else "user"
    con = connect_db(args.db)
    try:
        con.execute(
            "INSERT INTO users(username, pw_salt, pw_hash, iterations, created_at, role) VALUES (?,?,?,?,?,?)",
            (args.username, salt, pw_hash, iterations, now_ms(), role),
        )
        con.commit()
    except sqlite3.IntegrityError:
        raise SystemExit("用户已存在，可用 set-password 修改密码")
    finally:
        con.close()
    print(f"已创建{'管理员' if role == 'admin' else '用户'}：{args.username}")


def cmd_set_password(args):
    validate_username(args.username)
    password = read_new_password()
    if len(password) < 8:
        raise SystemExit("密码至少 8 位")
    init_db(args.db)
    salt, pw_hash, iterations = hash_password(password)
    con = connect_db(args.db)
    try:
        cur = con.execute(
            "UPDATE users SET pw_salt=?, pw_hash=?, iterations=? WHERE username=?",
            (salt, pw_hash, iterations, args.username),
        )
        if cur.rowcount == 0:
            raise SystemExit("用户不存在")
        con.execute(
            "DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)",
            (args.username,),
        )
        # 静态密码重置后改用静态密码登录（需每日密码时重新执行 set-daily-password）
        con.execute("DELETE FROM daily_passwords WHERE username=?", (args.username.strip().lower(),))
        con.commit()
    finally:
        con.close()
    print(f"已更新密码并注销该用户的旧会话：{args.username}")


def cmd_set_daily_password(args):
    validate_username(args.username)
    if args.days < 1 or args.days > 3660:
        raise SystemExit("days 需在 1~3660 之间")
    init_db(args.db)
    con = connect_db(args.db)
    try:
        row = con.execute("SELECT username, role FROM users WHERE lower(username)=?", (args.username.strip().lower(),)).fetchone()
        if not row:
            raise SystemExit("用户不存在")
        if row["role"] != "admin":
            raise SystemExit("只有管理员账号可以启用每日轮换密码")
        actual_username = row["username"]
        cfg = load_config(con)
        dp = cfg.get("dailyPassword") or {}
        rule = dp.get("rule") or DAILY_RULE_DEFAULT
        project = dp.get("project") or DAILY_PROJECT_DEFAULT
        seed = read_daily_seed(daily_rule_requires_seed(rule))
        total = regenerate_daily_calendars(con, rule, seed, [actual_username], args.days, project)
        con.execute(
            "DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE lower(username)=?)",
            (args.username.strip().lower(),),
        )
        con.commit()
    finally:
        con.close()
    today = datetime.datetime.now(CST).date()
    last_day = (today + datetime.timedelta(days=args.days - 1)).isoformat()
    print(f"已为管理员 {args.username} 生成 {total} 天的每日密码哈希（今天 {today} 至 {last_day}，UTC+8）。当前项目：{project}，规则：{rule}")
    if daily_rule_requires_seed(rule):
        print("服务器只保存哈希，不保存密钥；登录请打开 /api/nav/passgen 填入项目、密钥和用户名按当前规则生成当天密码。")
    else:
        print("当前规则不需要密钥；登录请打开 /api/nav/passgen 填入项目、密钥和用户名按当前规则生成当天密码。")


def cmd_daily_password(args):
    validate_username(args.username)
    day = args.day or cst_day()
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        raise SystemExit("日期格式应为 YYYY-MM-DD")
    init_db(args.db)
    con = connect_db(args.db)
    try:
        cfg = load_config(con)
        dp = cfg.get("dailyPassword") or {}
        rule = dp.get("rule") or DAILY_RULE_DEFAULT
        project = dp.get("project") or DAILY_PROJECT_DEFAULT
    finally:
        con.close()
    seed = read_daily_seed(daily_rule_requires_seed(rule))
    print(f"{args.username.strip().lower()} {day} 的每日密码：{render_daily_password(rule, args.username, seed, day, project)}")


def cmd_clear_daily_password(args):
    validate_username(args.username)
    init_db(args.db)
    con = connect_db(args.db)
    try:
        cur = con.execute("DELETE FROM daily_passwords WHERE username=?", (args.username.strip().lower(),))
        con.commit()
    finally:
        con.close()
    print(f"已关闭 {args.username} 的每日轮换密码（删除 {cur.rowcount} 条记录），之后使用静态密码登录。")


def cmd_list_users(args):
    init_db(args.db)
    con = connect_db(args.db)
    try:
        rows = con.execute(
            "SELECT u.username, u.role, u.disabled, u.created_at, "
            "(SELECT COUNT(*) FROM prefs p WHERE p.user_id=u.id) AS has_prefs "
            "FROM users u ORDER BY u.id"
        ).fetchall()
    finally:
        con.close()
    if not rows:
        print("暂无用户")
        return
    for row in rows:
        created = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["created_at"] / 1000))
        role = "管理员" if row["role"] == "admin" else "用户"
        state = "已停用" if row["disabled"] else ("已有配置" if row["has_prefs"] else "尚未同步")
        print(f"{row['username']}\t{role}\t{created}\t{state}")


def cmd_set_role(args):
    validate_username(args.username)
    if args.role not in ("admin", "user"):
        raise SystemExit("角色只能是 admin 或 user")
    init_db(args.db)
    con = connect_db(args.db)
    try:
        cur = con.execute("UPDATE users SET role=? WHERE username=?", (args.role, args.username))
        if cur.rowcount == 0:
            raise SystemExit("用户不存在")
        con.commit()
    finally:
        con.close()
    print(f"已将 {args.username} 设为{'管理员' if args.role == 'admin' else '普通用户'}")


# ---------- HTTP 服务 ----------

class SyncServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, db_path, static_dir=None, force_secure_cookie=False):
        super().__init__(addr, SyncHandler)
        self.db_path = str(db_path)
        CONFIG_DB_PATH[0] = self.db_path
        self.static_dir = Path(static_dir).resolve() if static_dir else None
        self.force_secure_cookie = bool(force_secure_cookie)
        init_db(self.db_path)


class SyncHandler(BaseHTTPRequestHandler):
    server_version = "nav-sync/3.0"

    def log_message(self, fmt, *args):
        msg = fmt % args
        # 不记录查询参数，避免 Wallhaven/自定义接口的密钥进入日志
        msg = re.sub(r"\?[^\s\"]*", "?…", msg)
        sys.stderr.write("[nav-sync] %s %s\n" % (self.address_string(), msg))

    # ---------- helpers ----------
    def _origin(self):
        return self.headers.get("Origin", "")

    def _origin_allowed(self):
        origin = self._origin()
        return bool(origin and ORIGIN_RE.match(origin))

    def _send_cors(self):
        origin = self._origin()
        if self._origin_allowed():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _origin_ok_for_write(self):
        origin = self._origin()
        return (not origin) or self._origin_allowed()

    def _is_https(self):
        return self.server.force_secure_cookie or self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _cookie_value(self, name):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
            morsel = jar.get(name)
            return morsel.value if morsel else None
        except Exception:
            return None

    def _session_cookie(self, token, max_age):
        parts = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _client_ip(self):
        return (
            self.headers.get("X-Real-IP")
            or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            or self.client_address[0]
        )

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "bad length"
        if length < 0:
            return None, "bad length"
        if length > MAX_BODY:
            return None, "too large"
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, "invalid json"
        if not isinstance(data, dict):
            return None, "invalid json"
        return data, None

    def _send_json(self, status, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._send_cors()
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, status, code, extra_headers=None):
        self._send_json(status, {"ok": False, "error": code}, extra_headers)

    def _send_redirect(self, location, extra_headers=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send_admin_html(self):
        self._send_html_file(ADMIN_HTML_PATH, "admin_page_missing")

    def _send_passgen_html(self):
        self._send_html_file(PASSGEN_HTML_PATH, "passgen_page_missing")

    def _send_html_file(self, path, missing_code):
        try:
            html = path.read_text(encoding="utf-8")
        except OSError:
            self._send_error_json(404, missing_code)
            return
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authenticate(self):
        token = self._cookie_value(COOKIE_NAME)
        if not token:
            return None
        con = connect_db(self.server.db_path)
        try:
            row = con.execute(
                "SELECT s.token_hash, s.method AS auth_method, s.expires_at, "
                "u.id AS user_id, u.username, u.role, u.disabled, "
                "u.github_id, u.github_login, u.github_avatar, u.github_linked_at "
                "FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                (token_hash(token),),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] <= now_ms():
                con.execute("DELETE FROM sessions WHERE token_hash=?", (row["token_hash"],))
                con.commit()
                return None
            if row["disabled"]:
                return None
            return {
                "user_id": row["user_id"],
                "username": row["username"],
                "role": row["role"],
                "auth_method": row["auth_method"] or "password",
                "github_id": row["github_id"],
                "github_login": row["github_login"],
                "token_hash": row["token_hash"],
            }
        finally:
            con.close()

    def _require_admin(self):
        user = self._authenticate()
        if not user:
            self._send_error_json(401, "unauthorized")
            return None
        if user.get("role") != "admin":
            self._send_error_json(403, "admin_required")
            return None
        return user

    def _load_prefs(self, user_id):
        con = connect_db(self.server.db_path)
        try:
            row = con.execute(
                "SELECT payload, updated_at FROM prefs WHERE user_id=?", (user_id,)
            ).fetchone()
            if not row:
                return None, 0
            try:
                payload = json.loads(row["payload"])
            except Exception:
                payload = None
            return payload, int(row["updated_at"])
        finally:
            con.close()

    def _load_config(self):
        con = connect_db(self.server.db_path)
        try:
            return load_config(con)
        finally:
            con.close()

    def _create_session(self, user_id, method="password"):
        token = secrets.token_urlsafe(32)
        con = connect_db(self.server.db_path)
        try:
            now = now_ms()
            con.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            con.execute(
                "INSERT INTO sessions(token_hash, user_id, expires_at, created_at, method) VALUES (?,?,?,?,?)",
                (token_hash(token), user_id, now + SESSION_SECONDS * 1000, now, method),
            )
            con.commit()
        finally:
            con.close()
        return token

    @staticmethod
    def _user_json(row):
        is_admin = row["role"] == "admin"
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        github_login = row["github_login"] if "github_login" in keys else None
        github_id = row["github_id"] if "github_id" in keys else None
        auth_method = row["auth_method"] if "auth_method" in keys else "password"
        return {
            "username": row["username"],
            "role": row["role"],
            "isAdmin": is_admin,
            "githubLinked": bool(github_id),
            "githubLogin": github_login or "",
            "authMethod": auth_method or "password",
        }

    # ---------- HTTP methods ----------
    def do_OPTIONS(self):
        if self._origin():
            if not self._origin_allowed():
                self._send_error_json(403, "origin_not_allowed")
                return
        self.send_response(204)
        self._send_cors()
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        api = "/api/nav"
        if path == api + "/status":
            con = connect_db(self.server.db_path)
            try:
                count = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            finally:
                con.close()
            self._send_json(200, {"ok": True, "service": "nav-sync", "hasUsers": count > 0})
            return
        if path == api + "/config":
            self._send_json(200, {"ok": True, "config": public_config(self._load_config())})
            return
        if path == api + "/sentence":
            cfg = self._load_config()
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            nonce = (qs.get("nonce") or [""])[0][:64]
            source = (qs.get("source") or [""])[0].strip().lower()
            if source not in ("poem", "hitokoto"):
                source = None
            scope = (qs.get("scope") or [""])[0].strip().lower()
            if scope not in ("all", "matched"):
                scope = None
            cats = [c.strip() for c in (qs.get("cats") or [""])[0].split(",") if c.strip()]
            cats = [c for c in cats if c in HITOKOTO_CATEGORIES][:12]
            try:
                out = fetch_sentence(cfg, nonce=nonce, source=source, scope=scope, cats=cats)
                self._send_json(200, out)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": "upstream_failed", "detail": str(exc)[:200]})
            return
        if path == api + "/wallpaper/img":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                data, ct = fetch_wallpaper_image((qs.get("url") or [""])[0], (qs.get("sig") or [""])[0])
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": "upstream_failed", "detail": str(exc)[:120]})
                return
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:
                pass
            return
        if path == api + "/wallpaper/bing":
            try:
                self._send_json(200, fetch_bing_wallpaper())
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": "upstream_failed", "detail": str(exc)[:200]})
            return
        if path in (api + "/wallpaper/wallhaven", api + "/wallpaper/nekos", api + "/wallpaper/custom"):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            q1 = lambda k, n=200: (qs.get(k) or [""])[0].strip()[:n]
            try:
                if path.endswith("/wallhaven"):
                    out = fetch_wallhaven_wallpaper(q1("q", 64), q1("key", 80), q1("cat", 12), q1("nonce", 64))
                elif path.endswith("/nekos"):
                    out = fetch_nekos_wallpaper(q1("category", 20))
                else:
                    out = fetch_custom_wallpaper(q1("url", 800), q1("key", 200), q1("nonce", 64))
                self._send_json(200, out)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": "upstream_failed", "detail": str(exc)[:200]})
            return
        if path == api + "/auth/github/start":
            self._github_start()
            return
        if path == api + "/auth/github/callback":
            self._github_callback()
            return
        if path == api + "/me":
            user = self._authenticate()
            if not user:
                self._send_error_json(401, "unauthorized")
                return
            payload, updated_at = self._load_prefs(user["user_id"])
            self._send_json(
                200,
                {
                    "ok": True,
                    "user": self._user_json(user),
                    "prefs": payload,
                    "updatedAt": updated_at,
                },
            )
            return
        if path == api + "/admin":
            self._send_admin_html()
            return
        if path == api + "/passgen":
            self._send_passgen_html()
            return
        if path == api + "/passgen/rule":
            cfg = self._load_config()
            dp = cfg.get("dailyPassword") or {}
            rule = dp.get("rule") or DAILY_RULE_DEFAULT
            self._send_json(200, {
                "ok": True,
                "rule": rule,
                "project": dp.get("project") or DAILY_PROJECT_DEFAULT,
                "requiresSeed": daily_rule_requires_seed(rule),
                "variables": DAILY_RULE_VARS,
            })
            return
        if path == api + "/admin/me":
            user = self._require_admin()
            if not user:
                return
            self._send_json(200, {"ok": True, "user": self._user_json(user)})
            return
        if path == api + "/admin/config":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "config": admin_config(self._load_config()), "corpusCount": corpus_count()})
            return
        if path == api + "/admin/users":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "users": self._list_admin_users()})
            return
        if path.startswith(api + "/admin/"):
            self._send_error_json(404, "not_found")
            return
        if path.startswith(api + "/"):
            self._send_error_json(404, "not_found")
            return
        self._serve_static(path)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if not self._origin_ok_for_write():
            self._send_error_json(403, "origin_not_allowed")
            return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        api = "/api/nav"
        if path == api + "/login":
            self._handle_login()
            return
        if path == api + "/logout":
            self._handle_logout()
            return
        if path == api + "/password":
            self._handle_password_change()
            return
        if path == api + "/admin/users":
            self._admin_create_user()
            return
        if path == api + "/admin/sentence/test":
            self._admin_test_sentence()
            return
        if path == api + "/internal/password":
            self._internal_set_password()
            return
        self._send_error_json(404, "not_found")

    def do_PUT(self):
        if not self._origin_ok_for_write():
            self._send_error_json(403, "origin_not_allowed")
            return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/api/nav/prefs":
            self._handle_put_prefs()
            return
        if path == "/api/nav/admin/config":
            self._admin_put_config()
            return
        m = re.match(r"^/api/nav/admin/users/(\d+)$", path)
        if m:
            self._admin_update_user(int(m.group(1)))
            return
        self._send_error_json(404, "not_found")

    def do_DELETE(self):
        if not self._origin_ok_for_write():
            self._send_error_json(403, "origin_not_allowed")
            return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        m = re.match(r"^/api/nav/admin/users/(\d+)$", path)
        if m:
            self._admin_delete_user(int(m.group(1)))
            return
        self._send_error_json(404, "not_found")

    # ---------- business ----------
    @staticmethod
    def _url_with_query(path, key, value):
        parts = urllib.parse.urlsplit(path)
        q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        q = [(k, v) for k, v in q if k != key]
        q.append((key, value))
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), parts.fragment))

    def _github_start(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        mode = "bind" if (qs.get("mode") or [""])[0] == "bind" else "login"
        default_next = "/api/nav/admin" if mode == "bind" else "/"
        next_path = _safe_next_path((qs.get("next") or [default_next])[0], default_next)
        cfg = self._load_config()
        settings = github_oauth_settings(cfg)
        if not settings["ready"]:
            self._send_redirect(self._url_with_query(next_path, "github_error", "not_configured"))
            return
        user_id = None
        if mode == "bind":
            user = self._authenticate()
            if not user:
                self._send_redirect(self._url_with_query("/api/nav/admin", "github_error", "unauthorized"))
                return
            user_id = user["user_id"]
        state = secrets.token_urlsafe(32)
        con = connect_db(self.server.db_path)
        try:
            cutoff = now_ms() - 10 * 60 * 1000
            con.execute("DELETE FROM oauth_states WHERE created_at<?", (cutoff,))
            con.execute(
                "INSERT INTO oauth_states(state, mode, user_id, next_path, created_at) VALUES (?,?,?,?,?)",
                (state, mode, user_id, next_path, now_ms()),
            )
            con.commit()
        finally:
            con.close()
        params = urllib.parse.urlencode({
            "client_id": settings["clientId"],
            "redirect_uri": settings["callbackUrl"],
            "scope": "read:user",
            "state": state,
            "allow_signup": "false",
        })
        self._send_redirect("https://github.com/login/oauth/authorize?" + params)

    def _github_callback(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        state = (qs.get("state") or [""])[0]
        code = (qs.get("code") or [""])[0]
        gh_error = (qs.get("error") or [""])[0]
        con = connect_db(self.server.db_path)
        try:
            row = con.execute(
                "SELECT state, mode, user_id, next_path, created_at FROM oauth_states WHERE state=?",
                (state,),
            ).fetchone() if state else None
            if row:
                con.execute("DELETE FROM oauth_states WHERE state=?", (state,))
                con.commit()
        finally:
            con.close()
        default_next = "/api/nav/admin" if (row and row["mode"] == "bind") else "/"
        next_path = _safe_next_path(row["next_path"] if row else default_next, default_next)
        if not row or row["created_at"] < now_ms() - 10 * 60 * 1000:
            self._send_redirect(self._url_with_query("/", "github_error", "invalid_state"))
            return
        if gh_error or not code:
            self._send_redirect(self._url_with_query(next_path, "github_error", "access_denied"))
            return
        settings = github_oauth_settings(self._load_config())
        if not settings["ready"]:
            self._send_redirect(self._url_with_query(next_path, "github_error", "not_configured"))
            return
        try:
            access_token = github_exchange_code(settings, code)
            gh_user = github_fetch_user(access_token)
        except Exception:
            self._send_redirect(self._url_with_query(next_path, "github_error", "github_failed"))
            return

        if row["mode"] == "bind":
            current = self._authenticate()
            if not current or str(current["user_id"]) != str(row["user_id"]):
                self._send_redirect(self._url_with_query("/api/nav/admin", "github_error", "unauthorized"))
                return
            con = connect_db(self.server.db_path)
            try:
                clash = con.execute(
                    "SELECT id FROM users WHERE github_id=? AND id<>?", (gh_user["id"], current["user_id"])
                ).fetchone()
                if clash:
                    self._send_redirect(self._url_with_query(next_path, "github_error", "github_already_linked"))
                    return
                con.execute(
                    "UPDATE users SET github_id=?, github_login=?, github_avatar=?, github_linked_at=? WHERE id=?",
                    (gh_user["id"], gh_user["login"], gh_user["avatar"], now_ms(), current["user_id"]),
                )
                con.commit()
            finally:
                con.close()
            self._send_redirect(self._url_with_query(next_path, "github", "bound"))
            return

        con = connect_db(self.server.db_path)
        try:
            user = con.execute(
                "SELECT id, username, role, disabled, github_id, github_login FROM users WHERE github_id=?",
                (gh_user["id"],),
            ).fetchone()
            if not user:
                self._send_redirect(self._url_with_query(next_path, "github_error", "not_linked"))
                return
            if user["disabled"]:
                self._send_redirect(self._url_with_query(next_path, "github_error", "account_disabled"))
                return
            if user["github_login"] != gh_user["login"] or user["github_id"] != gh_user["id"]:
                con.execute(
                    "UPDATE users SET github_login=?, github_avatar=? WHERE id=?",
                    (gh_user["login"], gh_user["avatar"], user["id"]),
                )
                con.commit()
        finally:
            con.close()
        token = self._create_session(user["id"], "github")
        self._send_redirect(
            next_path,
            {"Set-Cookie": self._session_cookie(token, SESSION_SECONDS)},
        )

    def _handle_password_change(self):
        user = self._authenticate()
        if not user:
            self._send_error_json(401, "unauthorized")
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        new_password = str(data.get("password") or "")
        if len(new_password) < 8 or len(new_password) > 256:
            self._send_json(400, {"ok": False, "error": "password_too_short"})
            return
        con = connect_db(self.server.db_path)
        try:
            row = con.execute(
                "SELECT id, username, role, pw_salt, pw_hash, iterations FROM users WHERE id=?",
                (user["user_id"],),
            ).fetchone()
            if not row:
                self._send_error_json(404, "user_not_found")
                return
            if user.get("auth_method") != "github":
                current = str(data.get("currentPassword") or "")
                if not current:
                    self._send_json(400, {"ok": False, "error": "current_password_required"})
                    return
                ok = verify_password(current, row["pw_salt"], row["pw_hash"], row["iterations"])
                if not ok and row["role"] == "admin":
                    daily = con.execute(
                        "SELECT pw_salt, pw_hash, iterations FROM daily_passwords WHERE username=? AND day=?",
                        (row["username"].strip().lower(), cst_day()),
                    ).fetchone()
                    if daily:
                        ok = verify_password(current, daily["pw_salt"], daily["pw_hash"], daily["iterations"])
                if not ok:
                    self._send_json(403, {"ok": False, "error": "invalid_current_password"})
                    return
            salt, pw_hash, iterations = hash_password(new_password)
            con.execute(
                "UPDATE users SET pw_salt=?, pw_hash=?, iterations=? WHERE id=?",
                (salt, pw_hash, iterations, row["id"]),
            )
            current_hash = user.get("token_hash")
            if current_hash:
                con.execute(
                    "DELETE FROM sessions WHERE user_id=? AND token_hash<>?",
                    (row["id"], current_hash),
                )
            else:
                con.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
            con.commit()
        finally:
            con.close()
        self._send_json(200, {"ok": True, "changed": True})

    def _handle_login(self):
        ip = self._client_ip()
        now = time.time()
        with LOGIN_LOCK:
            fails = [t for t in LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW]
            if len(fails) >= LOGIN_MAX_FAILS:
                LOGIN_FAILS[ip] = fails
                self._send_error_json(429, "too_many_attempts", {"Retry-After": "60"})
                return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": err})
            return
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        if not username or not password:
            self._send_error_json(400, "missing_credentials")
            return
        con = connect_db(self.server.db_path)
        try:
            row = con.execute(
                "SELECT id, username, pw_salt, pw_hash, iterations, role, disabled, "
                "github_id, github_login, github_avatar FROM users WHERE username=?",
                (username,),
            ).fetchone()
            has_daily = False
            daily_row = None
            if row and row["role"] == "admin":
                has_daily = con.execute(
                    "SELECT 1 FROM daily_passwords WHERE username=? LIMIT 1",
                    (row["username"].strip().lower(),),
                ).fetchone() is not None
                if has_daily:
                    daily_row = con.execute(
                        "SELECT pw_salt, pw_hash, iterations FROM daily_passwords WHERE username=? AND day=?",
                        (row["username"].strip().lower(), cst_day()),
                    ).fetchone()
        finally:
            con.close()
        ok = False
        if row:
            if has_daily:
                if daily_row:
                    ok = verify_password(password, daily_row["pw_salt"], daily_row["pw_hash"], daily_row["iterations"])
            else:
                ok = verify_password(password, row["pw_salt"], row["pw_hash"], row["iterations"])
        if row and not ok:
            hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"nav-sync-dummy", PBKDF2_ITERATIONS)
        elif not row:
            hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"nav-sync-dummy", PBKDF2_ITERATIONS)
        if not ok:
            with LOGIN_LOCK:
                LOGIN_FAILS.setdefault(ip, []).append(now)
            self._send_error_json(401, "invalid_credentials")
            return
        if row["disabled"]:
            self._send_error_json(403, "account_disabled")
            return
        with LOGIN_LOCK:
            LOGIN_FAILS.pop(ip, None)
        token = self._create_session(row["id"])
        payload, updated_at = self._load_prefs(row["id"])
        self._send_json(
            200,
            {
                "ok": True,
                "user": self._user_json(row),
                "prefs": payload,
                "updatedAt": updated_at,
            },
            {"Set-Cookie": self._session_cookie(token, SESSION_SECONDS)},
        )

    def _handle_logout(self):
        token = self._cookie_value(COOKIE_NAME)
        if token:
            con = connect_db(self.server.db_path)
            try:
                con.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
                con.commit()
            finally:
                con.close()
        self._send_json(
            200,
            {"ok": True},
            {"Set-Cookie": self._session_cookie("", 0)},
        )

    def _handle_put_prefs(self):
        user = self._authenticate()
        if not user:
            self._send_error_json(401, "unauthorized")
            return
        data, err = self._read_json()
        if err == "too large":
            self._send_json(413, {"ok": False, "error": "too_large"})
            return
        if err or not isinstance(data.get("prefs"), dict):
            self._send_json(400, {"ok": False, "error": "invalid_prefs"})
            return
        payload = json.dumps(data["prefs"], ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_BODY - 4096:
            self._send_json(413, {"ok": False, "error": "too_large"})
            return
        updated_at = now_ms()
        con = connect_db(self.server.db_path)
        try:
            con.execute(
                "INSERT INTO prefs(user_id, payload, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
                (user["user_id"], payload, updated_at),
            )
            con.commit()
        finally:
            con.close()
        self._send_json(200, {"ok": True, "updatedAt": updated_at})

    # ---------- admin: config ----------
    def _admin_put_config(self):
        if not self._require_admin():
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        existing = self._load_config()
        try:
            cfg = normalize_config(data.get("config"), existing, strict=True)
        except ValueError as exc:
            detail = str(exc)[:160]
            code = "invalid_github_oauth" if "GitHub" in detail else "invalid_daily_rule"
            self._send_json(400, {"ok": False, "error": code, "detail": detail})
            return
        if cfg["sentence"]["provider"] not in ("builtin", "corpus") and not cfg["sentence"]["endpoint"]:
            self._send_json(400, {"ok": False, "error": "invalid_endpoint"})
            return
        daily_seed = str(data.get("dailySeed") or "").strip()[:200]
        if daily_seed and len(daily_seed) < 8:
            self._send_json(400, {"ok": False, "error": "daily_seed_too_short", "detail": "密钥至少 8 位"})
            return
        old_dp = existing.get("dailyPassword") or {}
        old_rule = old_dp.get("rule") or DAILY_RULE_DEFAULT
        old_project = old_dp.get("project") or DAILY_PROJECT_DEFAULT
        new_rule = cfg["dailyPassword"]["rule"]
        new_project = cfg["dailyPassword"]["project"]
        rule_changed = old_rule != new_rule
        project_changed = old_project != new_project
        con = connect_db(self.server.db_path)
        try:
            daily_users = [r["username"] for r in con.execute(
                "SELECT DISTINCT u.username FROM users u JOIN daily_passwords d "
                "ON d.username=lower(u.username) WHERE u.role='admin'"
            ).fetchall()]
            regen_needed = bool(daily_users) and (rule_changed or project_changed or bool(daily_seed))
            regenerated = 0
            if regen_needed:
                if daily_rule_requires_seed(new_rule) and not daily_seed:
                    self._send_json(400, {
                        "ok": False,
                        "error": "daily_seed_required",
                        "detail": "新规则包含 {key}/{seed}/{hash}，更新已启用的每日密码需要填写密钥",
                    })
                    return
                try:
                    regenerated = regenerate_daily_calendars(
                        con, new_rule, daily_seed, daily_users, cfg["dailyPassword"]["days"], new_project
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "invalid_daily_rule", "detail": str(exc)[:160]})
                    return
            save_config(con, cfg)
        finally:
            con.close()
        self._send_json(200, {
            "ok": True,
            "config": admin_config(cfg),
            "corpusCount": corpus_count(),
            "dailyRegenerated": regenerated,
        })

    def _internal_set_password(self):
        """供本机密码管理器调用：使用 NAV_SYNC_MANAGE_TOKEN 修改指定账号静态密码。"""
        expected = os.environ.get("NAV_SYNC_MANAGE_TOKEN", "").strip()
        if not expected:
            self._send_error_json(404, "not_found")
            return
        real_ip = (self.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            try:
                if not ipaddress.ip_address(real_ip).is_loopback:
                    self._send_error_json(403, "forbidden")
                    return
            except ValueError:
                self._send_error_json(403, "forbidden")
                return
        provided = self.headers.get("X-Nav-Manage-Token", "")
        if not provided:
            auth_header = self.headers.get("Authorization", "")
            if auth_header.lower().startswith("bearer "):
                provided = auth_header[7:].strip()
        if not hmac.compare_digest(provided, expected):
            self._send_error_json(401, "unauthorized")
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        if not username or len(password) < 8 or len(password) > 256:
            self._send_json(400, {"ok": False, "error": "invalid_credentials"})
            return
        salt, pw_hash, iterations = hash_password(password)
        con = connect_db(self.server.db_path)
        try:
            row = con.execute("SELECT id, username FROM users WHERE username=?", (username,)).fetchone()
            if not row:
                self._send_error_json(404, "user_not_found")
                return
            con.execute(
                "UPDATE users SET pw_salt=?, pw_hash=?, iterations=? WHERE id=?",
                (salt, pw_hash, iterations, row["id"]),
            )
            con.execute("DELETE FROM daily_passwords WHERE username=?", (row["username"].strip().lower(),))
            con.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
            con.commit()
        finally:
            con.close()
        self._send_json(200, {"ok": True, "username": username})

    def _admin_test_sentence(self):
        if not self._require_admin():
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        existing = self._load_config()
        cfg = normalize_config(data.get("config"), existing)
        if cfg["sentence"]["provider"] == "builtin":
            self._send_json(200, {"ok": True, "provider": "builtin", "sentence": None, "message": "当前使用内置古诗词库，无需测试接口"})
            return
        try:
            out = fetch_sentence(cfg, timeout=8, nonce="test")
            self._send_json(200, out)
        except Exception as exc:
            self._send_json(502, {"ok": False, "error": "upstream_failed", "detail": str(exc)[:200]})

    # ---------- admin: users ----------
    def _list_admin_users(self):
        con = connect_db(self.server.db_path)
        try:
            rows = con.execute(
                "SELECT u.id, u.username, u.role, u.disabled, u.created_at, "
                "u.github_id, u.github_login, "
                "p.updated_at AS prefs_updated_at, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id AND s.expires_at>?) AS sessions, "
                "(SELECT COUNT(*) FROM daily_passwords d WHERE d.username=lower(u.username) AND d.day>=?) AS daily_days "
                "FROM users u LEFT JOIN prefs p ON p.user_id=u.id ORDER BY u.id",
                (now_ms(), cst_day()),
            ).fetchall()
        finally:
            con.close()
        return [{
            "id": r["id"],
            "username": r["username"],
            "role": r["role"],
            "disabled": bool(r["disabled"]),
            "createdAt": r["created_at"],
            "prefsUpdatedAt": r["prefs_updated_at"] or 0,
            "sessions": r["sessions"],
            "dailyPassword": bool(r["daily_days"]),
            "githubLinked": bool(r["github_id"]),
            "githubLogin": r["github_login"] or "",
        } for r in rows]

    def _admin_create_user(self):
        if not self._require_admin():
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        role = "admin" if data.get("role") == "admin" else "user"
        if not USERNAME_RE.match(username):
            self._send_json(400, {"ok": False, "error": "invalid_username"})
            return
        if len(password) < 8:
            self._send_json(400, {"ok": False, "error": "password_too_short"})
            return
        salt, pw_hash, iterations = hash_password(password)
        con = connect_db(self.server.db_path)
        try:
            cur = con.execute(
                "INSERT INTO users(username, pw_salt, pw_hash, iterations, created_at, role) VALUES (?,?,?,?,?,?)",
                (username, salt, pw_hash, iterations, now_ms(), role),
            )
            con.commit()
            uid = cur.lastrowid
        except sqlite3.IntegrityError:
            self._send_json(409, {"ok": False, "error": "user_exists"})
            return
        finally:
            con.close()
        self._send_json(201, {"ok": True, "user": {"id": uid, "username": username, "role": role, "disabled": False}})

    def _admin_update_user(self, uid):
        admin = self._require_admin()
        if not admin:
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        con = connect_db(self.server.db_path)
        try:
            row = con.execute("SELECT id, username, role, disabled FROM users WHERE id=?", (uid,)).fetchone()
            if not row:
                self._send_error_json(404, "user_not_found")
                return
            new_role = row["role"]
            new_disabled = bool(row["disabled"])
            if "role" in data:
                if data["role"] not in ("admin", "user"):
                    self._send_json(400, {"ok": False, "error": "invalid_role"})
                    return
                new_role = data["role"]
            if "disabled" in data:
                new_disabled = bool(data["disabled"])
            if uid == admin["user_id"] and new_disabled:
                self._send_json(400, {"ok": False, "error": "cannot_disable_self"})
                return
            if uid == admin["user_id"] and new_role != "admin":
                self._send_json(400, {"ok": False, "error": "cannot_demote_self"})
                return
            removing_admin = row["role"] == "admin" and not row["disabled"] and (new_role != "admin" or new_disabled)
            if removing_admin:
                others = con.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0 AND id<>?", (uid,)
                ).fetchone()["n"]
                if others == 0:
                    self._send_json(400, {"ok": False, "error": "last_admin"})
                    return
            sets = ["role=?", "disabled=?"]
            vals = [new_role, 1 if new_disabled else 0]
            if isinstance(data.get("password"), str) and data.get("password"):
                pw = data["password"]
                if len(pw) < 8:
                    self._send_json(400, {"ok": False, "error": "password_too_short"})
                    return
                salt, pw_hash, iterations = hash_password(pw)
                sets += ["pw_salt=?", "pw_hash=?", "iterations=?"]
                vals += [salt, pw_hash, iterations]
            if data.get("unbindGithub"):
                sets += ["github_id=?", "github_login=?", "github_avatar=?", "github_linked_at=?"]
                vals += [None, None, None, None]
            vals.append(uid)
            con.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)
            if new_role != "admin" or (isinstance(data.get("password"), str) and data.get("password")):
                con.execute("DELETE FROM daily_passwords WHERE username=?", (row["username"].strip().lower(),))
            revoke = bool(data.get("revokeSessions")) or bool(isinstance(data.get("password"), str) and data.get("password"))
            if revoke and uid != admin["user_id"]:
                con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            con.commit()
        finally:
            con.close()
        self._send_json(200, {"ok": True, "users": self._list_admin_users()})

    def _admin_delete_user(self, uid):
        admin = self._require_admin()
        if not admin:
            return
        if uid == admin["user_id"]:
            self._send_json(400, {"ok": False, "error": "cannot_delete_self"})
            return
        con = connect_db(self.server.db_path)
        try:
            row = con.execute("SELECT id, role, disabled FROM users WHERE id=?", (uid,)).fetchone()
            if not row:
                self._send_error_json(404, "user_not_found")
                return
            if row["role"] == "admin" and not row["disabled"]:
                others = con.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0 AND id<>?", (uid,)
                ).fetchone()["n"]
                if others == 0:
                    self._send_json(400, {"ok": False, "error": "last_admin"})
                    return
            con.execute("DELETE FROM users WHERE id=?", (uid,))
            con.commit()
        finally:
            con.close()
        self._send_json(200, {"ok": True, "users": self._list_admin_users()})

    # ---------- local preview static files ----------
    def _serve_static(self, raw_path):
        static_dir = self.server.static_dir
        if not static_dir:
            self._send_error_json(404, "not_found")
            return
        rel = urllib.parse.unquote(raw_path)
        if rel == "/":
            rel = "/index.html"
        try:
            target = (static_dir / rel.lstrip("/")).resolve()
            target.relative_to(static_dir)
        except Exception:
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def cmd_serve(args):
    static_dir = args.static_dir
    if static_dir and not Path(static_dir).is_dir():
        raise SystemExit("静态目录不存在：" + static_dir)
    server = SyncServer(
        (args.host, args.port),
        args.db,
        static_dir=static_dir,
        force_secure_cookie=args.secure_cookie,
    )
    print(
        f"nav-sync 已启动：http://{args.host}:{args.port}  db={args.db}"
        + (f"  static={static_dir}" if static_dir else ""),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def build_parser():
    parser = argparse.ArgumentParser(description="导航页账户、配置同步与管理员后台服务")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="启动 HTTP 服务")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18960)
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--static-dir", help="本地预览时同时托管静态文件（生产由 OpenResty 托管）")
    p.add_argument("--secure-cookie", action="store_true", help="强制 Cookie 带 Secure（生产反代 https 时使用）")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("add-user", help="创建用户")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.add_argument("--admin", action="store_true", help="设为管理员")
    p.set_defaults(func=cmd_add_user)

    p = sub.add_parser("set-password", help="修改密码并注销旧会话")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.set_defaults(func=cmd_set_password)

    p = sub.add_parser("set-role", help="设置管理员/普通用户")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.add_argument("--role", required=True, choices=["admin", "user"])
    p.set_defaults(func=cmd_set_role)

    p = sub.add_parser("set-daily-password", help="为管理员启用每日轮换密码（预生成 N 天哈希）")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.add_argument("--days", type=int, default=365, help="预生成天数，默认 365，可设 1~3660")
    p.set_defaults(func=cmd_set_daily_password)

    p = sub.add_parser("daily-password", help="按当前规则输出某天的每日密码（应急核对用）")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.add_argument("--day", default="", help="YYYY-MM-DD，默认北京时间今天")
    p.set_defaults(func=cmd_daily_password)

    p = sub.add_parser("clear-daily-password", help="关闭管理员的每日轮换密码，改回静态密码")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--username", required=True)
    p.set_defaults(func=cmd_clear_daily_password)

    p = sub.add_parser("list-users", help="列出用户")
    p.add_argument("--db", default=DEFAULT_DB)
    p.set_defaults(func=cmd_list_users)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()