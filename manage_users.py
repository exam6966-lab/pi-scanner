#!/usr/bin/env python3
"""إدارة حسابات Pi Scanner (يُستدعى عبر users.sh).

  list | add NAME ROLE | remove NAME | reset NAME | bootstrap
الأدوار: admin (حتى 2) / operator (حتى 2) / viewer (حتى 1). يُعرض الرمز مرة واحدة فقط.
"""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys

import auth

PORT = os.environ.get("PORT", "5000")
DEFAULTS = [("admin1", "admin"), ("admin2", "admin"), ("operator1", "operator"),
            ("operator2", "operator"), ("viewer1", "viewer")]


def load():
    """ملف غير موجود = لا حسابات. ملف موجود لكن تالف = توقّف بدون تعديل أي شيء."""
    try:
        with open(auth.USERS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        sys.exit(f"تعذر قراءة {auth.USERS_PATH}: {exc}\nلم يُعدَّل شيء. استعد الملف من نسخة احتياطية أو أصلحه يدوياً.")
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        sys.exit(f"بنية {auth.USERS_PATH} غير صالحة؛ لم يُعدَّل شيء.")
    return users


def save(users):
    os.makedirs(auth.CONFIG_DIR, exist_ok=True)
    tmp = auth.USERS_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"users": users}, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o640)
        try:
            os.chown(tmp, -1, os.stat(auth.CONFIG_DIR).st_gid)
        except Exception:
            pass
        os.replace(tmp, auth.USERS_PATH)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


def host_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("192.0.2.1", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return socket.gethostname() + ".local"


def new_user(name, role, session_gen=1):
    token = secrets.token_urlsafe(16)
    salt = secrets.token_hex(8)
    return {
        "name": name,
        "role": role,
        "salt": salt,
        "hash": auth.hash_token(token, salt),
        "session_gen": int(session_gen),
    }, token


def show(name, role, token):
    url = f"http://{host_ip()}:{PORT}/#{token}"
    print(f"\n  {name} ({role})\n  الرمز : {token}\n  رابط دخول مباشر: {url}")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", url], check=False)


def check_limits(users, name, role):
    if role not in auth.ROLES:
        sys.exit("دور غير صالح (admin | operator | viewer)")
    if not name or set(name) - auth.NAME_CHARS:
        sys.exit("الاسم: حروف إنجليزية وأرقام و _ و - فقط")
    if any(u["name"] == name for u in users):
        sys.exit("الاسم مستخدم")
    if sum(1 for u in users if u["role"] == role) >= auth.ROLE_LIMITS[role]:
        sys.exit(f"بلغ حد الدور {role}: {auth.ROLE_LIMITS[role]}")
    if len(users) >= sum(auth.ROLE_LIMITS.values()):
        sys.exit("بلغ الحد الأقصى للحسابات")


def main(argv):
    cmd = argv[0] if argv else "list"
    users = load()
    if cmd == "list":
        for u in users:
            print(f"{u['name']:12} {u['role']}")
        if not users:
            print("لا توجد حسابات")
    elif cmd == "add" and len(argv) == 3:
        check_limits(users, argv[1], argv[2])
        u, token = new_user(argv[1], argv[2], session_gen=1)
        save(users + [u])
        show(u["name"], u["role"], token)
    elif cmd == "remove" and len(argv) == 2:
        if not any(u["name"] == argv[1] for u in users):
            sys.exit("غير موجود")
        left = [u for u in users if u["name"] != argv[1]]
        if not any(u["role"] == "admin" for u in left):
            sys.exit("لا يمكن حذف آخر مدير")
        save(left)
        print("تم الحذف؛ جلسات هذا المستخدم أُبطلت.")
    elif cmd == "reset" and len(argv) == 2:
        for u in users:
            if u["name"] == argv[1]:
                next_gen = int(u.get("session_gen", 1)) + 1
                nu, token = new_user(u["name"], u["role"], session_gen=next_gen)
                users[users.index(u)] = nu
                save(users)
                show(nu["name"], nu["role"], token)
                return
        sys.exit("غير موجود")
    elif cmd == "bootstrap":
        if users:
            print("الحسابات موجودة؛ لن تُنشأ من جديد.")
            return
        out, shown = [], []
        for name, role in DEFAULTS:
            u, token = new_user(name, role, session_gen=1)
            out.append(u)
            shown.append((name, role, token))
        save(out)
        print("\nأُنشئت الحسابات الافتراضية. احفظ الرموز الآن فلن تُعرض مرة أخرى:")
        for name, role, token in shown:
            show(name, role, token)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
