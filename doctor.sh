#!/usr/bin/env bash
# فحص تشخيصي شامل لـ Pi Scanner V2.3 مع رمز خروج غير صفري عند الفشل
set -euo pipefail

TARGET_USER="${SUDO_USER:-${USER:-}}"
FAIL=0

echo "=== Pi Scanner V2.3 Doctor ==="

echo "[1] خدمة systemd:"
if systemctl is-active --quiet pi-scanner.service; then
  echo "  OK: pi-scanner.service نشطة"
else
  echo "  FAIL: pi-scanner.service غير نشطة"
  FAIL=1
fi

echo "[2] عضوية المجموعات (video / i2c):"
if [ -n "$TARGET_USER" ]; then
  USER_GROUPS="$(id -nG "$TARGET_USER" 2>/dev/null || true)"
  if echo " $USER_GROUPS " | grep -q " video "; then
    echo "  OK: $TARGET_USER ضمن مجموعة video"
  else
    echo "  FAIL: $TARGET_USER ليس ضمن مجموعة video"
    FAIL=1
  fi
  if getent group i2c >/dev/null; then
    if echo " $USER_GROUPS " | grep -q " i2c "; then
      echo "  OK: $TARGET_USER ضمن مجموعة i2c"
    else
      echo "  WARN: $TARGET_USER ليس ضمن مجموعة i2c"
    fi
  fi
else
  echo "  WARN: تعذر تحديد اسم المستخدم"
fi

echo "[3] الكاميرا وpicamera2:"
if python3 -c "import picamera2" 2>/dev/null; then
  echo "  OK: picamera2 متاحة"
else
  echo "  FAIL: picamera2 غير متاحة"
  FAIL=1
fi

echo "[4] الحرارة وthrottling:"
if command -v vcgencmd >/dev/null 2>&1; then
  echo "  $(vcgencmd measure_temp 2>/dev/null || echo temp=unavailable)"
  echo "  $(vcgencmd get_throttled 2>/dev/null || echo throttled=unavailable)"
else
  echo "  WARN: vcgencmd غير متاح"
  FAIL=1
fi

echo "[5] الذاكرة المتاحة:"
free -m | awk 'NR==1 || NR==2 {print "  " $0}'

echo "[6] ملفات وصلاحيات /etc/pi-scanner:"
if [ -d /etc/pi-scanner ]; then
  for f in config.env secret users.json; do
    if [ -s "/etc/pi-scanner/$f" ]; then
      MODE="$(stat -c %a "/etc/pi-scanner/$f" 2>/dev/null || echo ?)"
      echo "  OK: /etc/pi-scanner/$f موجود (mode=$MODE)"
    else
      echo "  FAIL: /etc/pi-scanner/$f مفقود أو فارغ"
      FAIL=1
    fi
  done
else
  echo "  WARN: /etc/pi-scanner غير مقروء (جرّب sudo ./doctor.sh)"
fi

echo "[7] المنفذ وTailscale:"
PORT_VAL="$(awk -F= '/^PORT=/{gsub(/[[:space:]]*(#.*)?$/, "", $2); if ($2 != "") print $2}' /etc/pi-scanner/config.env 2>/dev/null | head -n1 || true)"
PORT="${PORT_VAL:-5000}"
if ss -tln 2>/dev/null | grep -q ":${PORT} "; then
  echo "  OK: المنفذ ${PORT} يستمع"
else
  echo "  WARN: المنفذ ${PORT} لا يظهر في ss -tln"
fi
if command -v tailscale >/dev/null 2>&1; then
  echo "  tailscale: $(tailscale status --peers=false 2>/dev/null | head -n1 || echo inactive)"
else
  echo "  tailscale: غير مثبت"
fi

exit "$FAIL"
