"""الحرارة والجهد والذاكرة وسجل الأحداث وإشعارات systemd (watchdog) مع Hysteresis."""
import os
import socket
import subprocess
import threading
import time
from collections import deque

TEMP_WARN = float(os.environ.get("TEMP_WARN", "70"))
TEMP_CRIT = float(os.environ.get("TEMP_CRIT", "78"))       # دخول الحالة الحرجة (قبل throttling ~80م)
TEMP_CRIT_EXIT = float(os.environ.get("TEMP_CRIT_EXIT", "72"))  # خروج من الحالة الحرجة (Hysteresis)
CACHE_SEC = 5.0

# أعلام vcgencmd get_throttled (الحالية: 0-3، السابقة منذ الإقلاع: 16-19)
_FLAGS = {0: "جهد منخفض", 1: "تردد مخفَّض", 2: "throttling", 3: "حد حرارة ناعم"}

_cache = {"t": 0.0, "data": None}
_state = {"level": "ok"}
_mu = threading.Lock()


def read_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        return None


def read_throttled():
    try:
        out = subprocess.check_output(
            ["vcgencmd", "get_throttled"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        ).strip()
        return int(out.split("=")[1], 16)
    except Exception:
        return None


def read_mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return round(int(line.split()[1]) / 1024)
    except Exception:
        pass
    return None


def _compute_level(temp, thr, now_f):
    prev = _state["level"]
    is_crit_now = (temp is not None and temp >= TEMP_CRIT) or (thr is not None and bool(thr & 0b100))
    if is_crit_now:
        level = "critical"
    elif prev == "critical":
        # البقاء في الحالة الحرجة حتى تهبط الحرارة دون حد الخروج (Hysteresis)
        if temp is None or temp > TEMP_CRIT_EXIT:
            level = "critical"
        else:
            level = "warn" if (temp >= TEMP_WARN or now_f) else "ok"
    elif (temp is not None and temp >= TEMP_WARN) or now_f:
        level = "warn"
    else:
        level = "ok"
    _state["level"] = level
    return level


def _build():
    temp = read_temp_c()
    thr = read_throttled()
    now_f = [n for b, n in _FLAGS.items() if thr is not None and thr & (1 << b)]
    past_f = [n for b, n in _FLAGS.items() if thr is not None and thr & (1 << (b + 16))]
    level = _compute_level(temp, thr, now_f)
    try:
        load1 = round(os.getloadavg()[0], 2)
    except Exception:
        load1 = None
    return {
        "temp_c": temp,
        "level": level,
        "throttled_now": now_f,
        "throttled_past": past_f,
        "mem_available_mb": read_mem_available_mb(),
        "load1": load1,
    }


def snapshot():
    """قراءة مخزَّنة 5 ثوانٍ؛ لا تحجب الطلبات إن كانت قراءة أخرى جارية."""
    now = time.monotonic()
    if _cache["data"] is not None and now - _cache["t"] < CACHE_SEC:
        return _cache["data"]
    if not _mu.acquire(blocking=False):
        return _cache["data"] or {
            "temp_c": None,
            "level": "ok",
            "throttled_now": [],
            "throttled_past": [],
            "mem_available_mb": None,
            "load1": None,
        }
    try:
        _cache.update(t=now, data=_build())
    finally:
        _mu.release()
    return _cache["data"]


# سجل أحداث في الذاكرة (آخر 60) + نسخة في journald
_events = deque(maxlen=60)


def log_event(user, action, detail=""):
    _events.appendleft({"t": time.strftime("%H:%M:%S"), "user": user, "action": action, "detail": detail})
    # نسخة دائمة في journald (stdout الخدمة) تبقى بعد إعادة التشغيل؛ لا كتابة مباشرة على SD
    clean = " ".join(str(x).replace("\n", " ").replace("\r", " ") for x in (user, action, detail))
    print(f"[event] {clean}", flush=True)


def events():
    return list(_events)


def sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    try:
        if addr.startswith("@"):
            addr = "\0" + addr[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except Exception:
        pass
