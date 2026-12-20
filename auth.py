"""المصادقة: رموز فردية بأدوار (viewer < operator < admin) وجلسة موقّعة في Cookie."""
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sys
import threading
import time
from collections import OrderedDict

CONFIG_DIR = os.environ.get("PI_SCANNER_CONFIG", "/etc/pi-scanner")
USERS_PATH = os.path.join(CONFIG_DIR, "users.json")
SECRET_PATH = os.path.join(CONFIG_DIR, "secret")
COOKIE_NAME = "ps_session"
SESSION_DAYS = 30
MIN_TOKEN_LEN = 12
ROLES = {"viewer": 1, "operator": 2, "admin": 3}
ROLE_LIMITS = {"admin": 2, "operator": 2, "viewer": 1}
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def enabled():
    return os.environ.get("AUTH_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def require_secret():
    return os.environ.get("REQUIRE_SECRET", "true").strip().lower() not in ("0", "false", "no", "off")


def hash_token(token, salt):
    return hashlib.sha256((salt + token).encode("utf-8")).hexdigest()


_users_cache = {"mtime": None, "users": [], "error": None}


def load_users():
    try:
        mtime = os.stat(USERS_PATH).st_mtime
        if _users_cache["mtime"] != mtime:
            with open(USERS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            users = [
                u for u in data.get("users", [])
                if u.get("role") in ROLES and u.get("name") and u.get("hash") and u.get("salt")
            ]
            _users_cache.update(mtime=mtime, users=users, error=None)
    except Exception as exc:
        err = str(exc)
        if _users_cache.get("error") != err:
            print(f"[auth] تعذر قراءة {USERS_PATH}: {err}", file=sys.stderr)
        _users_cache.update(mtime=None, users=[], error=err)
    return _users_cache["users"]


_secret_cache = {}


def _secret():
    if "v" in _secret_cache:
        return _secret_cache["v"]
    val = b""
    try:
        with open(SECRET_PATH, "rb") as f:
            val = f.read().strip()
    except Exception as exc:
        if enabled() and require_secret():
            raise RuntimeError(f"ملف السر {SECRET_PATH} غير متاح: {exc}") from exc
    if not val:
        if enabled() and require_secret():
            raise RuntimeError(f"ملف السر {SECRET_PATH} فارغ؛ تم إيقاف التشغيل لحماية الجلسات.")
        print(f"[auth] تحذير: ملف السر {SECRET_PATH} فارغ؛ تم توليد سر مؤقت في الذاكرة.", file=sys.stderr)
        val = secrets.token_hex(32).encode()
    _secret_cache["v"] = val
    return val


def validate_secret_on_startup():
    if enabled() and require_secret():
        _secret()


def authenticate(token):
    token = (token or "").strip()
    if len(token) < MIN_TOKEN_LEN:
        return None
    found = None
    for u in load_users():
        if hmac.compare_digest(hash_token(token, u["salt"]), u["hash"]) and found is None:
            found = u
    return found


def _sign(payload):
    return hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()


def session_version(user):
    if "session_gen" in user:
        return str(int(user["session_gen"]))
    return hashlib.sha256(str(user.get("hash", "")).encode("utf-8")).hexdigest()[:16]


def make_cookie(user):
    exp = int(time.time()) + SESSION_DAYS * 86400
    ver = session_version(user)
    payload = f"{user['name']}|{exp}|v{ver}"
    return f"{payload}|{_sign(payload)}"


def cookie_options(secure=False):
    opts = {
        "httponly": True,
        "samesite": "Strict",
        "max_age": SESSION_DAYS * 86400,
        "path": "/",
    }
    if secure:
        opts["secure"] = True
    return opts


def _verify_cookie(value):
    try:
        name, exp, ver_part, sig = value.split("|")
        if not ver_part.startswith("v"):
            return None
        ver = ver_part[1:]
        if not hmac.compare_digest(_sign(f"{name}|{exp}|{ver_part}"), sig) or int(exp) < time.time():
            return None
        for u in load_users():
            if u["name"] == name and session_version(u) == ver:
                return u
    except Exception:
        pass
    return None


def current_user(req):
    if not enabled():
        return {"name": "local", "role": "admin"}
    return _verify_cookie(req.cookies.get(COOKIE_NAME, ""))


def role_at_least(user, need):
    return bool(user) and ROLES.get(user["role"], 0) >= ROLES[need]


def _valid_ip(candidate):
    if not candidate:
        return None
    clean = candidate.strip().split("%", 1)[0]
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError:
        return None


def client_ip(req):
    remote_raw = (req.remote_addr or "").strip()
    remote_ip = _valid_ip(remote_raw)
    if remote_ip in ("127.0.0.1", "::1"):
        xff = (req.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        forwarded_ip = _valid_ip(xff)
        if forwarded_ip:
            return forwarded_ip
    return remote_ip or "?"


class RateLimiter:
    """5 محاولات فاشلة ثم قفل دقيقة لكل عنوان مع TTL وLRU حقيقي."""

    def __init__(self, max_fails=5, lock_sec=60, ttl_sec=900, max_entries=2048):
        self.max, self.lock, self.ttl, self.max_entries = max_fails, lock_sec, ttl_sec, max_entries
        self.entries = OrderedDict()  # ip -> {"fails": int, "until": float, "updated": float}
        self.mu = threading.Lock()

    def _cleanup(self, now):
        expired = [
            k for k, v in self.entries.items()
            if (now - v["updated"]) > self.ttl and v["until"] <= now
        ]
        for k in expired:
            self.entries.pop(k, None)
        while len(self.entries) > self.max_entries:
            self.entries.popitem(last=False)

    def blocked(self, ip):
        ip = (_valid_ip(ip) or (ip or "?"))[:64]
        now = time.time()
        with self.mu:
            self._cleanup(now)
            rec = self.entries.get(ip)
            if not rec:
                return 0
            if rec["until"] > now:
                self.entries.move_to_end(ip, last=True)
                return max(0, int(rec["until"] - now))
            return 0

    def fail(self, ip):
        ip = (_valid_ip(ip) or (ip or "?"))[:64]
        now = time.time()
        with self.mu:
            self._cleanup(now)
            rec = self.entries.get(ip) or {"fails": 0, "until": 0.0, "updated": now}
            rec["fails"] += 1
            rec["updated"] = now
            if rec["fails"] >= self.max:
                rec["until"] = now + self.lock
                rec["fails"] = 0
            self.entries[ip] = rec
            self.entries.move_to_end(ip, last=True)

    def ok(self, ip):
        ip = (_valid_ip(ip) or (ip or "?"))[:64]
        now = time.time()
        with self.mu:
            self._cleanup(now)
            rec = self.entries.get(ip)
            if rec is not None:
                rec["fails"] = 0
                rec["until"] = 0.0
                rec["updated"] = now
                self.entries.move_to_end(ip, last=True)
