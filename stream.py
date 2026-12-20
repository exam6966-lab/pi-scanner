import io
import json
import os
import secrets
import socket
import subprocess
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse
from flask import Flask, Response, g, jsonify, request, send_from_directory
from libcamera import controls
from picamera2 import Picamera2
from picamera2.encoders import JpegEncoder
from picamera2.outputs import FileOutput

import auth
import health

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CAPTURES_DIR = os.path.realpath(os.path.join(APP_DIR, "captures"))
os.makedirs(CAPTURES_DIR, exist_ok=True)
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")

# إعدادات التركيز
AF_STABLE_HITS = 3
AF_LENS_TOLERANCE = 0.08
AF_TIMEOUT_SEC = 5.0

# حدود التشغيل (تُضبط من /etc/pi-scanner/config.env)
MAX_STREAMS = int(os.environ.get("MAX_STREAMS", "3"))
PORT = int(os.environ.get("PORT", "5000"))
HEAVY_PRESETS = ("10mp", "12mp", "14mp", "16mp")
MIN_MEM_MB_HEAVY = int(os.environ.get("MIN_MEM_MB_HEAVY", "150"))

COOKIE_SECURE_MODE = os.environ.get("COOKIE_SECURE", "auto").strip().lower()
ON_DEMAND_STREAM = os.environ.get("ON_DEMAND_STREAM", "false").strip().lower() in ("1", "true", "yes", "on")
IDLE_STOP_SEC = float(os.environ.get("IDLE_STOP_SEC", "25.0"))
CAMERA_START_TIMEOUT_SEC = float(os.environ.get("CAMERA_START_TIMEOUT_SEC", "12.0"))
BATTERY_POLL_SEC = float(os.environ.get("BATTERY_POLL_SEC", "10.0"))
STREAM_SLOT_TTL_SEC = float(os.environ.get("STREAM_SLOT_TTL_SEC", "15.0"))


def _resolve_cookie_secure(req):
    if COOKIE_SECURE_MODE in ("1", "true", "yes", "on"):
        return True
    if COOKIE_SECURE_MODE in ("0", "false", "no", "off"):
        return False
    # auto: آمن مع http://IP:5000 ويعمل مع HTTPS خلف tailscale serve
    proto = (req.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return bool(req.is_secure or proto == "https")


def _client_ip(req):
    # مصدر واحد للحقيقة: auth.client_ip (يتحقق من الصيغة ويدعم ::1)
    return auth.client_ip(req)


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data):
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def doc_lens_default():
    val = load_settings().get("doc_lens")
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


STREAM_PRESETS = {
    "360": (640, 360),
    "480": (854, 480),
    "720": (1280, 720),
    "1080": (1920, 1080),
}

CAPTURE_PRESETS = {
    "5mp": (2592, 1944),
    "8mp": (3264, 2448),
    "10mp": (3648, 2736),
    "12mp": (4000, 3000),
    "14mp": (4416, 3312),
    "16mp": (4608, 3456),
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024  # طلبات JSON صغيرة فقط

picam2 = Picamera2()

latest_meta = {"lens": None, "af_state": None, "exposure_us": None, "t": 0.0}
_frame_counter = 0


def _on_frame(request):
    global _frame_counter
    _frame_counter += 1
    if _frame_counter % 3:
        return
    try:
        m = request.get_metadata()
        latest_meta.update(
            lens=m.get("LensPosition"),
            af_state=m.get("AfState"),
            exposure_us=m.get("ExposureTime"),
            t=time.monotonic(),
        )
    except Exception:
        pass


picam2.post_callback = _on_frame
cam_lock = threading.Lock()
capture_event = threading.Event()
encoder = JpegEncoder(q=75)

current_stream_res = STREAM_PRESETS["480"]
camera_state = "stopped"
camera_state_since = time.monotonic()
is_streaming = False
stream_enabled = True
af_enabled = True
last_af_info = {"mode": "continuous", "lens": None, "af_state": None, "updated_at": None}

bat_lock = threading.Lock()
bat_i2c_lock = threading.Lock()
bat_history = []
_bat_cache = {"t": 0.0, "data": None}
_idle_stop_timer = None
_idle_timer_lock = threading.Lock()


def _set_camera_state(state):
    global camera_state, camera_state_since, is_streaming
    camera_state = state
    camera_state_since = time.monotonic()
    is_streaming = (state == "streaming")


class FrameBuffer(io.BufferedIOBase):
    def __init__(self):
        self.frame = None
        self.t = time.monotonic()
        self.condition = threading.Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.t = time.monotonic()
            self.condition.notify_all()


frame_buf = FrameBuffer()

activity = {"user": None, "action": None, "since": None, "mono": None}
_capture_guard = threading.Lock()

cam_fail = 0
_recovery = {"running": False, "failed": 0}


def _af_range(name):
    if not hasattr(controls, "AfRangeEnum"):
        return None
    return {
        "macro": controls.AfRangeEnum.Macro,
        "normal": controls.AfRangeEnum.Normal,
        "full": controls.AfRangeEnum.Full,
    }.get(name)


def af_controls(mode="continuous", lens_pos=None, af_range=None):
    ctrl = {}
    if mode == "continuous" and hasattr(controls, "AfModeEnum"):
        ctrl["AfMode"] = controls.AfModeEnum.Continuous
        rng = _af_range(af_range or load_settings().get("af_range", "macro"))
        if rng is not None:
            ctrl["AfRange"] = rng
        if hasattr(controls, "AfSpeedEnum"):
            ctrl["AfSpeed"] = controls.AfSpeedEnum.Fast
    elif mode == "auto" and hasattr(controls, "AfModeEnum"):
        ctrl["AfMode"] = controls.AfModeEnum.Auto
        rng = _af_range(af_range or "full")
        if rng is not None:
            ctrl["AfRange"] = rng
    else:
        ctrl["AfMode"] = controls.AfModeEnum.Manual
        if lens_pos is not None:
            ctrl["LensPosition"] = float(lens_pos)
    return ctrl


def start_stream(size=None):
    global current_stream_res
    if not stream_enabled:
        return
    if size is not None:
        current_stream_res = size
    if camera_state == "streaming":
        return

    _set_camera_state("starting")
    try:
        cfg = picam2.create_video_configuration(
            main={"size": current_stream_res, "format": "YUV420"},
            controls=af_controls("continuous" if af_enabled else "manual"),
            buffer_count=2,
        )
        picam2.configure(cfg)
        picam2.start()
        try:
            picam2.set_controls(af_controls("continuous") if af_enabled else af_controls("manual"))
        except Exception:
            pass
        picam2.start_recording(encoder, FileOutput(frame_buf))
        _set_camera_state("streaming")
    except Exception:
        _set_camera_state("failed")
        raise


def stop_stream():
    for fn in (picam2.stop_recording, picam2.stop):
        try:
            fn()
        except Exception:
            pass
    _set_camera_state("stopped")


def _lens_from(meta, current):
    lens = meta.get("LensPosition")
    return float(lens) if isinstance(lens, (int, float)) else current


def _wait_af_result(deadline):
    started = time.monotonic()
    seen_scanning = False
    lens = None
    state = None
    while time.monotonic() < deadline:
        meta = picam2.capture_metadata()
        state = meta.get("AfState")
        lens = _lens_from(meta, lens)
        if state == 1:
            seen_scanning = True
        if state in (2, 3) and (seen_scanning or time.monotonic() - started > 0.6):
            return state, lens
        time.sleep(0.03)
    return None, lens


def _wait_lens_stable(deadline, lens):
    hits = 0
    prev = None
    while time.monotonic() < deadline:
        meta = picam2.capture_metadata()
        cur = meta.get("LensPosition")
        if isinstance(cur, (int, float)):
            cur = float(cur)
            lens = cur
            hits = hits + 1 if (prev is not None and abs(cur - prev) <= AF_LENS_TOLERANCE) else 0
            prev = cur
            if hits >= AF_STABLE_HITS:
                return lens, True
        time.sleep(0.03)
    return lens, False


def trigger_autofocus_cycle(timeout_sec=6.0):
    global last_af_info
    info = {
        "mode": "auto-cycle",
        "lens": None,
        "af_state": None,
        "success": False,
        "fallback_used": False,
        "stable": False,
        "range": None,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    t0 = time.monotonic()
    deadline = t0 + float(timeout_sec)
    try:
        for rng, share in (("full", 0.6), ("macro", 1.0)):
            if time.monotonic() >= deadline - 0.5:
                break
            ctrl = af_controls("auto", af_range=rng)
            if hasattr(controls, "AfTriggerEnum"):
                ctrl["AfTrigger"] = controls.AfTriggerEnum.Start
            picam2.set_controls(ctrl)
            info["range"] = rng

            state, lens = _wait_af_result(t0 + (deadline - t0) * share)
            info["af_state"] = state
            if lens is not None:
                info["lens"] = lens
            if state == 2:
                lens, stable = _wait_lens_stable(deadline, lens)
                info["stable"] = stable
                if lens is not None:
                    info["lens"] = lens
                info["success"] = True
                break

        if info["success"] and info["lens"] is not None:
            picam2.set_controls(af_controls("manual", lens_pos=info["lens"]))
            time.sleep(0.25)
            info["mode"] = "auto-locked"
        else:
            fallback = doc_lens_default()
            if fallback is not None:
                picam2.set_controls(af_controls("manual", lens_pos=fallback))
                time.sleep(0.45)
                info.update({"mode": "fallback-lens", "lens": fallback, "fallback_used": True})
    except Exception as exc:
        info["error"] = str(exc)

    last_af_info = info
    return info


def note_cam_ok():
    global cam_fail
    cam_fail = 0
    _recovery["failed"] = 0


def note_cam_failure(reason):
    global cam_fail
    cam_fail += 1
    health.log_event("system", "camera_error", str(reason)[:120])
    if cam_fail >= 3:
        schedule_recovery(str(reason))


def reinit_camera():
    global picam2, cam_fail
    _set_camera_state("recovering")
    stop_stream()
    try:
        picam2.close()
    except Exception:
        pass
    picam2 = Picamera2()
    picam2.post_callback = _on_frame
    cam_fail = 0
    _set_camera_state("stopped")
    if stream_enabled and (not ON_DEMAND_STREAM or _active_stream_count() > 0):
        start_stream(current_stream_res)
    frame_buf.t = time.monotonic()


def schedule_recovery(reason):
    if _recovery["running"]:
        return
    _recovery["running"] = True

    def _run():
        try:
            if not cam_lock.acquire(timeout=15):
                _set_camera_state("failed")
                return
            try:
                health.log_event("system", "camera_recovery", reason[:120])
                reinit_camera()
                _recovery["failed"] = 0
            except Exception as exc:
                _recovery["failed"] += 1
                _set_camera_state("failed")
                health.log_event("system", "camera_recovery_failed", str(exc)[:120])
                if _recovery["failed"] >= 2:
                    os._exit(3)
            finally:
                cam_lock.release()
        finally:
            _recovery["running"] = False

    threading.Thread(target=_run, daemon=True).start()


def apply_rotation(filepath, rot_deg):
    rot = rot_deg % 360
    if rot == 0:
        return True
    jpeg_flag = {90: "90", 180: "180", 270: "270"}.get(rot)
    if jpeg_flag:
        tmp = filepath + ".rot.jpg"
        try:
            subprocess.check_call(
                ["jpegtran", "-rotate", jpeg_flag, "-copy", "all", "-outfile", tmp, filepath],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            os.replace(tmp, filepath)
            return True
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
    try:
        from PIL import Image
        with Image.open(filepath) as im:
            pil_angle = {90: -90, 180: 180, 270: 90}.get(rot)
            if pil_angle is not None:
                im.rotate(pil_angle, expand=True).save(filepath, quality=92)
                return True
    except Exception:
        return False
    return False


def i2c_read_byte(reg):
    with bat_i2c_lock:
        out = subprocess.check_output(
            ["i2cget", "-y", "1", "0x75", hex(reg)],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
    return int(out, 16)


def estimate_battery_times(pct, charging):
    if pct is None:
        return None, None
    pct = max(0, min(100, float(pct)))
    now = time.monotonic()

    measured_rate = None
    with bat_lock:
        bat_history.append((now, pct, bool(charging)))
        cutoff = now - 3600
        while bat_history and bat_history[0][0] < cutoff:
            bat_history.pop(0)

        for ts, old_pct, old_chg in bat_history:
            dt_min = (now - ts) / 60.0
            if old_chg == bool(charging) and dt_min >= 1.5:
                dp = pct - old_pct
                if charging and dp >= 2:
                    measured_rate = dp / dt_min
                    break
                if (not charging) and dp <= -2:
                    measured_rate = (-dp) / dt_min
                    break

    if charging:
        remaining_to_full = max(0.0, 100.0 - pct)
        if remaining_to_full == 0:
            eta_charge = 0
        elif measured_rate and measured_rate > 0:
            eta_charge = max(1, round(remaining_to_full / measured_rate))
        else:
            eta_charge = max(1, round(remaining_to_full * 1.35))
        return None, eta_charge

    if pct == 0:
        return 0, None
    if measured_rate and measured_rate > 0:
        remaining_run = max(1, round(pct / measured_rate))
    else:
        remaining_run = max(1, round(pct * 1.8))
    return remaining_run, None


def build_battery_payload(pct, plugged, charging, source):
    pct_int = None if pct is None else max(0, min(100, round(float(pct))))
    plugged_bool = bool(plugged)
    charging_bool = bool(charging) and plugged_bool
    remaining_min, eta_charge_min = estimate_battery_times(pct_int, charging_bool)

    if pct_int is not None and pct_int >= 100 and plugged_bool:
        status_label = "مكتمل الشحن"
        charging_bool = False
        eta_charge_min = 0
    elif charging_bool:
        status_label = "يشحن"
    elif plugged_bool:
        status_label = "موصول بالشاحن"
    else:
        status_label = "يعمل على البطارية"

    eta_minutes = eta_charge_min if charging_bool else remaining_min
    return {
        "percentage": pct_int,
        "plugged": plugged_bool,
        "charging": charging_bool,
        "status_label": status_label,
        "remaining_minutes": remaining_min,
        "eta_charge_minutes": eta_charge_min,
        "eta_minutes": eta_minutes,
        "source": source,
    }


def _parse_bool(raw):
    raw = (raw or "").lower()
    if "true" in raw:
        return True
    if "false" in raw:
        return False
    return None


def _battery_from_pisugar_server():
    with socket.create_connection(("127.0.0.1", 8423), timeout=0.8) as s:
        s.settimeout(0.8)

        def ask(cmd):
            s.sendall((cmd + "\n").encode())
            return s.recv(256).decode(errors="ignore").strip()

        pct_raw = ask("get battery")
        charging = _parse_bool(ask("get battery_charging"))
        plugged = _parse_bool(ask("get battery_power_plugged"))

    pct = None
    for tok in pct_raw.replace(":", " ").split():
        try:
            val = float(tok)
        except ValueError:
            continue
        if 0 <= val <= 100:
            pct = val
            break
    if pct is None:
        raise ValueError("no battery percentage from pisugar-server")
    if plugged is None:
        plugged = bool(charging)
    return build_battery_payload(pct, plugged, bool(charging), "pisugar-server")


def _battery_from_sysfs():
    base = "/sys/class/power_supply"
    if not os.path.isdir(base):
        raise FileNotFoundError(base)
    for name in os.listdir(base):
        cap_path = os.path.join(base, name, "capacity")
        status_path = os.path.join(base, name, "status")
        if os.path.isfile(cap_path):
            with open(cap_path) as f:
                pct = int(f.read().strip())
            status = ""
            if os.path.isfile(status_path):
                with open(status_path) as f:
                    status = f.read().strip().lower()
            charging = "charg" in status and "dis" not in status
            plugged = charging or ("full" in status)
            return build_battery_payload(pct, plugged, charging, name)
    raise FileNotFoundError("no capacity file")


def _battery_from_i2c():
    val78 = i2c_read_byte(0x78)
    val70 = i2c_read_byte(0x70)
    try:
        val71 = i2c_read_byte(0x71)
    except Exception:
        val71 = 0

    plugged = bool(val70 & 0x04)
    charging = bool((val70 & 0x18) or (val71 & 0x08))
    if val78 > 0:
        level_map = {0x00: 100, 0x80: 75, 0xC0: 50, 0xE0: 25, 0xF0: 0}
        pct = level_map.get(val78 & 0xF0)
        if pct is None:
            pct = max(0, min(100, val78))
        source = "i2c-0x75"
    else:
        try:
            raw_v = (i2c_read_byte(0x72) << 8) | i2c_read_byte(0x73)
            pct = max(0, min(100, round((raw_v - 6200) / (7600 - 6200) * 100)))
            source = "i2c-0x75-raw"
        except Exception:
            pct = None
            source = "i2c-0x75"
    return build_battery_payload(pct, plugged, charging, source)


def read_pisugar_battery():
    for reader in (_battery_from_pisugar_server, _battery_from_sysfs, _battery_from_i2c):
        try:
            return reader()
        except Exception as exc:
            app.logger.debug("battery source %s failed: %s", reader.__name__, exc)
    return build_battery_payload(None, False, False, "none")


def battery_snapshot():
    now = time.monotonic()
    with bat_lock:
        if _bat_cache["data"] is not None and (now - _bat_cache["t"]) < BATTERY_POLL_SEC:
            return _bat_cache["data"]
        return _bat_cache["data"] or build_battery_payload(None, False, False, "cache-empty")


def _battery_poller_loop():
    while True:
        payload = read_pisugar_battery()
        with bat_lock:
            _bat_cache.update(t=time.monotonic(), data=payload)
        time.sleep(BATTERY_POLL_SEC)


_streams = {}
_streams_lock = threading.Lock()


def _prune_stale_streams(now=None):
    now = time.time() if now is None else now
    empty_now = False
    with _streams_lock:
        for sid, info in list(_streams.items()):
            if now - info["last"] > STREAM_SLOT_TTL_SEC:
                _streams.pop(sid, None)
        empty_now = len(_streams) == 0
    if empty_now and ON_DEMAND_STREAM:
        _schedule_idle_stop()


def _active_stream_count():
    _prune_stale_streams()
    with _streams_lock:
        return len(_streams)


def _cancel_idle_stop():
    global _idle_stop_timer
    with _idle_timer_lock:
        if _idle_stop_timer is not None:
            _idle_stop_timer.cancel()
            _idle_stop_timer = None


def _schedule_idle_stop():
    global _idle_stop_timer
    if not ON_DEMAND_STREAM:
        return
    with _idle_timer_lock:
        if _idle_stop_timer is not None:
            _idle_stop_timer.cancel()

        def _stop_if_idle():
            if not stream_enabled or capture_event.is_set():
                return
            if _active_stream_count() > 0:
                return
            if not cam_lock.acquire(timeout=5):
                return
            try:
                if _active_stream_count() == 0 and camera_state == "streaming":
                    stop_stream()
            finally:
                cam_lock.release()

        _idle_stop_timer = threading.Timer(IDLE_STOP_SEC, _stop_if_idle)
        _idle_stop_timer.daemon = True
        _idle_stop_timer.start()


def acquire_stream_slot(user):
    now = time.time()
    with _streams_lock:
        for sid, info in list(_streams.items()):
            if info["user"] == user or now - info["last"] > STREAM_SLOT_TTL_SEC:
                _streams.pop(sid, None)
        if len(_streams) >= MAX_STREAMS:
            return None
        sid = secrets.token_hex(4)
        _streams[sid] = {"user": user, "since": now, "last": now}
    _cancel_idle_stop()
    return sid


def release_stream_slot(sid):
    with _streams_lock:
        _streams.pop(sid, None)
        empty = len(_streams) == 0
    if empty and ON_DEMAND_STREAM:
        _schedule_idle_stop()


def stream_summary(me):
    _prune_stale_streams()
    with _streams_lock:
        return {
            "count": len(_streams),
            "max": MAX_STREAMS,
            "mine": any(i["user"] == me for i in _streams.values()),
            "users": sorted({i["user"] for i in _streams.values()}),
        }


def mjpeg_generator(target_size, can_change, slot):
    try:
        if cam_lock.acquire(timeout=10):
            try:
                if stream_enabled and camera_state != "streaming":
                    start_stream(target_size if can_change else current_stream_res)
                elif can_change and target_size != current_stream_res:
                    stop_stream()
                    start_stream(target_size)
            except Exception as exc:
                note_cam_failure(exc)
            finally:
                cam_lock.release()
        last_sent_frame = None
        while True:
            with _streams_lock:
                info = _streams.get(slot)
                if info is None:
                    return
                info["last"] = time.time()
            if not stream_enabled or capture_event.is_set():
                # إرسال تعليق/نبضة خفيفة لاكتشاف انقطاع العميل وتحرير الفتحة سريعاً
                yield b": keepalive\r\n\r\n"
                time.sleep(1.0)
                continue
            with frame_buf.condition:
                frame_buf.condition.wait(timeout=2.0)
                frame = frame_buf.frame
            if not frame or frame is last_sent_frame:
                yield b": keepalive\r\n\r\n"
                continue
            last_sent_frame = frame
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                + frame + b"\r\n"
            )
    finally:
        release_stream_slot(slot)


# ---------- المصادقة والصلاحيات وCSRF ----------
_login_limiter = auth.RateLimiter()
PUBLIC_ENDPOINTS = {"index", "manifest_json", "api_login", "api_logout", "api_me"}
MIN_ROLE = {
    "video": "viewer", "api_status": "viewer", "api_battery": "viewer",
    "api_captures": "viewer", "get_capture": "viewer",
    "capture": "operator", "api_autofocus": "operator",
    "api_stream": "admin", "delete_capture": "admin", "delete_captures_batch": "admin",
    "system_poweroff": "admin", "api_events": "admin",
}


def _same_origin_request():
    origin = request.headers.get("Origin")
    if origin:
        return urlparse(origin).netloc == request.host
    referer = request.headers.get("Referer")
    if referer:
        return urlparse(referer).netloc == request.host
    return False


@app.before_request
def auth_gate():
    ep = request.endpoint
    if ep is None or ep == "static":
        return None
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if not _same_origin_request() or not request.headers.get("X-Requested-With"):
            return jsonify({"ok": False, "error": "طلب يفتقر إلى مصدر موثوق (CSRF)"}), 403
    if ep in PUBLIC_ENDPOINTS:
        return None
    user = auth.current_user(request)
    if user is None:
        return jsonify({"ok": False, "error": "يلزم تسجيل الدخول"}), 401
    need = MIN_ROLE.get(ep, "admin")
    if ep == "api_lens":
        need = "viewer" if request.method == "GET" else "admin"
    if not auth.role_at_least(user, need):
        health.log_event(user["name"], "denied", f"{request.method} {request.path}")
        return jsonify({"ok": False, "error": "ليست لديك صلاحية لهذا الإجراء"}), 403
    g.user = user
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


def _user_payload(u):
    return {"name": u["name"], "role": u["role"]}


@app.route("/api/login", methods=["POST"])
def api_login():
    ip = _client_ip(request)
    wait = _login_limiter.blocked(ip)
    if wait:
        return jsonify({"ok": False, "error": f"محاولات كثيرة، انتظر {wait} ثانية"}), 429
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "طلب JSON غير صالح"}), 400
    user = auth.authenticate(body.get("token"))
    if user is None:
        _login_limiter.fail(ip)
        health.log_event("?", "login_failed", ip)
        return jsonify({"ok": False, "error": "رمز غير صحيح"}), 401
    _login_limiter.ok(ip)
    health.log_event(user["name"], "login", ip)
    resp = jsonify({"ok": True, "user": _user_payload(user)})
    opts = auth.cookie_options(secure=_resolve_cookie_secure(request))
    resp.set_cookie(
        auth.COOKIE_NAME,
        auth.make_cookie(user),
        max_age=opts["max_age"],
        httponly=opts["httponly"],
        samesite=opts["samesite"],
        secure=bool(opts.get("secure", False)),
        path=opts["path"],
    )
    return resp


@app.route("/api/logout", methods=["POST"])
def api_logout():
    resp = jsonify({"ok": True})
    opts = auth.cookie_options(secure=_resolve_cookie_secure(request))
    resp.delete_cookie(auth.COOKIE_NAME, path=opts["path"], samesite=opts["samesite"])
    return resp


@app.route("/api/me")
def api_me():
    user = auth.current_user(request)
    if user is None:
        return jsonify({"ok": False}), 401
    return jsonify({"ok": True, "user": _user_payload(user), "max_streams": MAX_STREAMS})


@app.route("/api/events")
def api_events():
    return jsonify({"ok": True, "events": health.events()})


@app.route("/")
def index():
    return send_from_directory(APP_DIR, "index.html")


@app.route("/manifest.webmanifest")
def manifest_json():
    manifest_path = os.path.join(APP_DIR, "manifest.webmanifest")
    if os.path.isfile(manifest_path):
        return send_from_directory(APP_DIR, "manifest.webmanifest", mimetype="application/manifest+json")
    return jsonify({"ok": False}), 404


@app.route("/video")
def video():
    res_key = request.args.get("res", "480")
    target_size = STREAM_PRESETS.get(res_key, STREAM_PRESETS["480"])
    slot = acquire_stream_slot(g.user["name"])
    if slot is None:
        return jsonify({"ok": False, "error": f"اكتمل الحد الأقصى للمشاهدين ({MAX_STREAMS})"}), 429
    return Response(
        mjpeg_generator(target_size, auth.role_at_least(g.user, "admin"), slot),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@app.route("/api/stream", methods=["POST"])
def api_stream():
    global stream_enabled
    action = (request.get_json(silent=True) or {}).get("action", "toggle")
    health.log_event(g.user["name"], "stream", action)
    with cam_lock:
        if action == "start":
            stream_enabled = True
            _cancel_idle_stop()
            start_stream(current_stream_res)
        elif action == "stop":
            stream_enabled = False
            _cancel_idle_stop()
            stop_stream()
        else:
            stream_enabled = not stream_enabled
            if stream_enabled:
                _cancel_idle_stop()
                start_stream(current_stream_res)
            else:
                _cancel_idle_stop()
                stop_stream()
    return jsonify({
        "ok": True,
        "streaming": stream_enabled,
        "camera_state": camera_state,
        "af_enabled": af_enabled,
    })


def preview_autofocus(timeout_sec=4.0):
    global last_af_info
    info = {
        "mode": "preview-scan",
        "lens": None,
        "af_state": None,
        "success": False,
        "fallback_used": False,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    t0 = time.monotonic()
    try:
        ctrl = af_controls("auto", af_range="full")
        if hasattr(controls, "AfTriggerEnum"):
            ctrl["AfTrigger"] = controls.AfTriggerEnum.Start
        picam2.set_controls(ctrl)
        seen_scanning = False
        while time.monotonic() - t0 < timeout_sec:
            time.sleep(0.05)
            state = latest_meta.get("af_state")
            lens = latest_meta.get("lens")
            if isinstance(lens, (int, float)):
                info["lens"] = float(lens)
            info["af_state"] = state
            if state == 1:
                seen_scanning = True
            if state in (2, 3) and (seen_scanning or time.monotonic() - t0 > 0.6):
                info["success"] = state == 2
                break
        if af_enabled:
            picam2.set_controls(af_controls("continuous"))
        elif info["lens"] is not None:
            # التركيز العام معطّل: ثبّت العدسة على نتيجة المسح بدل العودة للمستمر
            picam2.set_controls(af_controls("manual", lens_pos=info["lens"]))
    except Exception as exc:
        info["error"] = str(exc)
    last_af_info = info
    return info


@app.route("/api/autofocus", methods=["POST"])
def api_autofocus():
    global af_enabled
    body = request.get_json(silent=True) or {}
    action = body.get("action", "trigger")
    if action in ("enable", "disable") and not auth.role_at_least(g.user, "admin"):
        health.log_event(g.user["name"], "denied", f"autofocus:{action}")
        return jsonify({"ok": False, "error": "تغيير حالة التركيز العامة للمدير فقط"}), 403
    try:
        with cam_lock:
            if action in ("enable", "disable"):
                af_enabled = action == "enable"
                if camera_state == "streaming":
                    picam2.set_controls(af_controls("continuous" if af_enabled else "manual"))
                return jsonify({"ok": True, "af_enabled": af_enabled, "autofocus": last_af_info})

            # trigger لا يغيّر الحالة العامة؛ enable/disable للمدير فقط
            if camera_state == "streaming":
                info = preview_autofocus(timeout_sec=4.0)
                return jsonify({"ok": True, "af_enabled": af_enabled, "autofocus": info})

            capture_event.set()
            try:
                picam2.configure(
                    picam2.create_still_configuration(
                        main={"size": current_stream_res},
                        controls=af_controls("auto"),
                        buffer_count=1,
                    )
                )
                picam2.start()
                info = trigger_autofocus_cycle(timeout_sec=AF_TIMEOUT_SEC)
                picam2.stop()
                _set_camera_state("stopped")
            finally:
                capture_event.clear()
            return jsonify({"ok": True, "af_enabled": af_enabled, "autofocus": info})
    except Exception as exc:
        try:
            if stream_enabled and camera_state != "streaming" and (not ON_DEMAND_STREAM or _active_stream_count() > 0):
                start_stream(current_stream_res)
        except Exception:
            pass
        return jsonify({"ok": False, "error": str(exc)}), 500


_net_cache = {"t": 0.0, "data": None}


def read_net_info():
    now = time.monotonic()
    if _net_cache["data"] is not None and now - _net_cache["t"] < 8:
        return _net_cache["data"]

    ssid = None
    try:
        ssid = subprocess.check_output(
            ["iwgetid", "-r"], stderr=subprocess.DEVNULL, text=True, timeout=1.5
        ).strip() or None
    except Exception:
        pass
    if not ssid:
        try:
            out = subprocess.check_output(
                ["nmcli", "-t", "-g", "GENERAL.CONNECTION", "device", "show", "wlan0"],
                stderr=subprocess.DEVNULL, text=True, timeout=1.5,
            ).strip()
            ssid = out if out and out != "--" else None
        except Exception:
            pass

    signal = None
    try:
        with open("/proc/net/wireless") as f:
            rows = f.read().splitlines()[2:]
        if rows:
            link = float(rows[0].split()[2].rstrip("."))
            signal = max(0, min(100, round(link / 70 * 100)))
    except Exception:
        pass

    internet = False
    for host in ("1.1.1.1", "8.8.8.8"):
        try:
            socket.create_connection((host, 53), timeout=0.8).close()
            internet = True
            break
        except OSError:
            continue

    data = {"ssid": ssid, "signal": signal, "internet": internet}
    _net_cache.update(t=now, data=data)
    return data


@app.route("/api/status")
def api_status():
    fresh = latest_meta["t"] and (time.monotonic() - latest_meta["t"]) < 2.0
    exp = latest_meta.get("exposure_us")
    try:
        with open("/proc/uptime") as f:
            uptime = int(float(f.read().split()[0]))
    except Exception:
        uptime = None
    return jsonify({
        "ok": True,
        "server_time": datetime.now().isoformat(timespec="seconds"),
        "uptime_s": uptime,
        "streaming": is_streaming,
        "camera_state": camera_state,
        "net": read_net_info(),
        "health": health.snapshot(),
        "streams": stream_summary(g.user["name"]),
        "activity": {"user": activity["user"], "action": activity["action"]},
        "focus": {
            "state": latest_meta.get("af_state") if (fresh and is_streaming) else None,
            "lens": latest_meta.get("lens") if fresh else None,
            "exposure_ms": round(exp / 1000.0, 1) if (fresh and isinstance(exp, (int, float))) else None,
        },
    })


@app.route("/api/battery")
def api_battery():
    return jsonify(battery_snapshot())


@app.route("/api/captures")
def api_captures():
    def _mtime(name):
        try:
            return os.path.getmtime(os.path.join(CAPTURES_DIR, name))
        except OSError:
            return 0.0

    files = sorted(
        [
            f for f in os.listdir(CAPTURES_DIR)
            if f.lower().endswith((".jpg", ".jpeg", ".png"))
        ],
        key=lambda n: (_mtime(n), n),
        reverse=True,
    )
    return jsonify(files[:100])


def _safe_capture_path(filename):
    safe_name = os.path.basename(filename or "")
    if not safe_name or safe_name in (".", "..") or "/" in filename or "\\" in filename:
        return None
    target = os.path.realpath(os.path.join(CAPTURES_DIR, safe_name))
    if os.path.commonpath([CAPTURES_DIR, target]) != CAPTURES_DIR:
        return None
    return safe_name, target


@app.route("/captures/<path:filename>")
def get_capture(filename):
    resolved = _safe_capture_path(filename)
    if not resolved:
        return jsonify({"ok": False, "error": "اسم ملف غير صالح"}), 400
    safe_name, target = resolved
    if not safe_name.lower().endswith((".jpg", ".jpeg", ".png")) or not os.path.isfile(target):
        return jsonify({"ok": False, "error": "الملف غير موجود"}), 404
    inline = request.args.get("inline") == "1"
    return send_from_directory(CAPTURES_DIR, safe_name, as_attachment=not inline)


IMG_EXTS = (".jpg", ".jpeg", ".png")


def remove_capture(name):
    resolved = _safe_capture_path(name)
    if not resolved:
        return False
    safe, target = resolved
    if not safe.lower().endswith(IMG_EXTS) or not os.path.isfile(target):
        return False
    os.remove(target)
    side = os.path.join(CAPTURES_DIR, os.path.splitext(safe)[0] + ".json")
    if os.path.isfile(side) and os.path.commonpath([CAPTURES_DIR, os.path.realpath(side)]) == CAPTURES_DIR:
        os.remove(side)
    return True


@app.route("/api/captures/<path:filename>", methods=["DELETE"])
def delete_capture(filename):
    resolved = _safe_capture_path(filename)
    safe_name = resolved[0] if resolved else os.path.basename(filename)
    if remove_capture(filename):
        health.log_event(g.user["name"], "delete", safe_name)
        return jsonify({"ok": True, "deleted": safe_name})
    return jsonify({"ok": False, "error": "الملف غير موجود"}), 404


@app.route("/api/captures/delete", methods=["POST"])
def delete_captures_batch():
    payload = request.get_json(silent=True) or {}
    delete_all = bool(payload.get("all", False))
    if delete_all and payload.get("confirm") is not True:
        return jsonify({"ok": False, "error": "حذف الكل يتطلب تأكيداً"}), 400
    names = payload.get("files") or []
    files = os.listdir(CAPTURES_DIR) if delete_all else [str(x) for x in names]
    deleted = [f for f in files if remove_capture(f)]
    health.log_event(g.user["name"], "delete_all" if delete_all else "delete", f"{len(deleted)} صورة")
    return jsonify({"ok": True, "deleted": deleted})


SHAKE_EXPOSURE_MS = 33.0


@app.route("/capture", methods=["POST"])
def capture():
    quality = request.args.get("quality", "8mp").lower()
    if quality not in CAPTURE_PRESETS:
        return jsonify({"ok": False, "error": "قيمة جودة غير صالحة"}), 400
    try:
        rot = int(request.args.get("rot", "0") or 0)
    except ValueError:
        return jsonify({"ok": False, "error": "قيمة تدوير غير صالحة"}), 400
    if rot not in (0, 90, 180, 270):
        return jsonify({"ok": False, "error": "التدوير يجب أن يكون 0 أو 90 أو 180 أو 270"}), 400

    use_af = request.args.get("af", "1") != "0"
    lens_param = request.args.get("lens")
    lens_val = None
    if lens_param is not None:
        try:
            lens_val = float(lens_param)
        except ValueError:
            return jsonify({"ok": False, "error": "قيمة العدسة غير صالحة"}), 400
        if not 0.0 <= lens_val <= 20.0:
            return jsonify({"ok": False, "error": "قيمة العدسة خارج النطاق المسموح"}), 400

    size = CAPTURE_PRESETS[quality]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    uid = uuid.uuid4().hex[:8]
    filename = f"scan_{quality}_{stamp}_{uid}.jpg"
    filepath = os.path.join(CAPTURES_DIR, filename)

    snap = health.snapshot()
    if quality in HEAVY_PRESETS:
        if snap["level"] == "critical":
            return jsonify({"ok": False, "error": f"الحرارة مرتفعة ({snap['temp_c']}°م) — استخدم 8MP أو أقل، أو انتظر حتى يبرد الجهاز"}), 503
        mem = snap["mem_available_mb"]
        if mem is not None and mem < MIN_MEM_MB_HEAVY:
            return jsonify({"ok": False, "error": f"الذاكرة المتاحة منخفضة ({mem}MB) — استخدم 8MP أو أقل"}), 503
    if not _capture_guard.acquire(blocking=False):
        who = activity.get("user") or "مستخدم آخر"
        return jsonify({"ok": False, "error": f"{who} يلتقط الآن، حاول بعد لحظات"}), 409
    activity.update(user=g.user["name"], action="capture", since=time.time(), mono=time.monotonic())
    health.log_event(g.user["name"], "capture", quality)

    _cancel_idle_stop()
    capture_event.set()
    af_info = {"mode": "auto-cycle", "lens": None, "af_state": None}
    shake_risk = False
    exposure_ms = None
    rotated_ok = True
    try:
        with cam_lock:
            fresh = camera_state == "streaming" and latest_meta["t"] and (time.monotonic() - latest_meta["t"]) < 1.5
            prev_lens = latest_meta.get("lens") if fresh else None
            prev_lens = float(prev_lens) if isinstance(prev_lens, (int, float)) else None
            prev_focused = bool(fresh and latest_meta.get("af_state") == 2 and prev_lens is not None)

            stop_stream()

            if lens_val is not None:
                init_controls = af_controls("manual", lens_pos=lens_val)
            elif use_af and prev_focused:
                init_controls = af_controls("manual", lens_pos=prev_lens)
            elif use_af:
                init_controls = af_controls("auto")
            else:
                init_controls = af_controls("manual", lens_pos=doc_lens_default() or prev_lens)

            if hasattr(controls, "AeExposureModeEnum"):
                init_controls["AeExposureMode"] = controls.AeExposureModeEnum.Short

            still_config = picam2.create_still_configuration(
                main={"size": size},
                controls=init_controls,
                buffer_count=1,
            )
            picam2.configure(still_config)
            picam2.start()

            if lens_val is not None:
                time.sleep(0.45)
                af_info = {"mode": "manual-override", "lens": lens_val, "af_state": None}
            elif use_af and prev_focused:
                time.sleep(0.3)
                af_info = {"mode": "preview-lock", "lens": prev_lens, "af_state": 2,
                           "success": True, "fallback_used": False}
            elif use_af:
                af_info = trigger_autofocus_cycle(timeout_sec=AF_TIMEOUT_SEC)
            else:
                time.sleep(0.35)
                af_info = {"mode": "manual", "lens": doc_lens_default() or prev_lens, "af_state": None}

            meta = picam2.capture_file(filepath)
            picam2.stop()
            _set_camera_state("stopped")

            if isinstance(meta, dict) and isinstance(meta.get("ExposureTime"), (int, float)):
                exposure_ms = round(meta["ExposureTime"] / 1000.0, 1)
                shake_risk = exposure_ms > SHAKE_EXPOSURE_MS

            rotated_ok = apply_rotation(filepath, rot)
            if stream_enabled and (not ON_DEMAND_STREAM or _active_stream_count() > 0):
                start_stream(current_stream_res)
    except Exception as exc:
        note_cam_failure(exc)
        try:
            if stream_enabled and (not ON_DEMAND_STREAM or _active_stream_count() > 0):
                start_stream(current_stream_res)
        except Exception:
            pass
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        capture_event.clear()
        activity.update(user=None, action=None, since=None, mono=None)
        _capture_guard.release()
        if ON_DEMAND_STREAM and _active_stream_count() == 0:
            _schedule_idle_stop()

    note_cam_ok()
    try:
        with open(os.path.join(CAPTURES_DIR, os.path.splitext(filename)[0] + ".json"), "w", encoding="utf-8") as f:
            json.dump({
                "file": filename,
                "time": datetime.now().isoformat(timespec="seconds"),
                "user": g.user["name"],
                "quality": quality,
                "exposure_ms": exposure_ms,
                "shake_risk": shake_risk,
                "rotated_ok": rotated_ok,
                "autofocus": af_info,
                "temp_c": snap["temp_c"],
                "throttled_now": snap["throttled_now"],
                "throttled_past": snap["throttled_past"],
            }, f, ensure_ascii=False)
    except Exception:
        pass

    return jsonify({
        "ok": True,
        "file": filename,
        "temp_c": snap["temp_c"],
        "thermal_level": snap["level"],
        "autofocus": af_info,
        "exposure_ms": exposure_ms,
        "shake_risk": shake_risk,
        "rotated_ok": rotated_ok,
    })


@app.route("/api/lens", methods=["GET", "POST"])
def api_lens():
    settings = load_settings()
    if request.method == "POST":
        p = request.get_json(silent=True) or {}
        if p.get("clear"):
            settings.pop("doc_lens", None)
        elif p.get("save_current"):
            if not last_af_info.get("success") or last_af_info.get("lens") is None:
                return jsonify({"ok": False, "error": "لا يوجد تركيز ناجح لحفظه؛ شغّل التركيز أولاً"}), 409
            settings["doc_lens"] = round(float(last_af_info["lens"]), 2)
        elif "lens" in p:
            try:
                val = float(p["lens"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "قيمة غير صالحة"}), 400
            if not 0.0 <= val <= 20.0:
                return jsonify({"ok": False, "error": "القيمة يجب أن تكون بين 0 و 20"}), 400
            settings["doc_lens"] = round(val, 2)
        else:
            return jsonify({"ok": False, "error": "طلب غير مفهوم"}), 400
        save_settings(settings)
    return jsonify({"ok": True, "doc_lens": settings.get("doc_lens"), "last_af": last_af_info})


@app.route("/system/poweroff", methods=["POST"])
def system_poweroff():
    if (request.get_json(silent=True) or {}).get("confirm") != "poweroff":
        return jsonify({"ok": False, "error": "يتطلب تأكيد الإطفاء"}), 400
    health.log_event(g.user["name"], "poweroff", "")

    def _poweroff():
        time.sleep(0.5)
        stop_stream()
        cmd = "/usr/sbin/poweroff" if os.path.exists("/usr/sbin/poweroff") else "/sbin/poweroff"
        subprocess.Popen(["sudo", "-n", cmd])

    threading.Thread(target=_poweroff, daemon=True).start()
    return jsonify({"ok": True, "message": "جاري إيقاف تشغيل Raspberry Pi..."})


def _watchdog_loop():
    while True:
        time.sleep(10)
        now = time.monotonic()
        healthy = True
        if capture_event.is_set():
            if activity.get("mono") and now - activity["mono"] > 120:
                healthy = False
        elif camera_state == "starting" and (now - camera_state_since) > CAMERA_START_TIMEOUT_SEC:
            healthy = False
            schedule_recovery("تعذّر بدء تشغيل الكاميرا ضمن المهلة")
        elif (stream_enabled and camera_state == "failed" and (now - camera_state_since) > 60
              and not _recovery["running"]):
            healthy = False
            schedule_recovery("الكاميرا بقيت في حالة فشل أكثر من 60 ثانية")
        elif stream_enabled and camera_state == "streaming" and _active_stream_count() > 0 and (now - frame_buf.t) > 20:
            healthy = False
            schedule_recovery("البث متوقف عن إنتاج الإطارات")
        if healthy:
            health.sd_notify("WATCHDOG=1")


def main():
    auth.validate_secret_on_startup()
    if auth.enabled() and not auth.load_users():
        print("تحذير: لا توجد حسابات في", auth.USERS_PATH, "- شغّل install.sh أو users.sh")
    threading.Thread(target=_battery_poller_loop, daemon=True).start()
    if not ON_DEMAND_STREAM and stream_enabled:
        with cam_lock:
            start_stream(current_stream_res)
    health.sd_notify("READY=1")
    threading.Thread(target=_watchdog_loop, daemon=True).start()
    try:
        from waitress import serve
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, threaded=True)
    else:
        serve(app, host="0.0.0.0", port=PORT, threads=MAX_STREAMS + 6,
              send_bytes=1, channel_timeout=300)


if __name__ == "__main__":
    main()
