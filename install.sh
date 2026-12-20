#!/usr/bin/env bash
# تثبيت Pi Scanner V2.4.1 (حصر chown على مجلدات العمل، نسخة root-owned، تحقق sudoers)
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "شغّله بـ: sudo ./install.sh"; exit 1; }

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(stat -c %U "$APP_DIR")}"
CONF=/etc/pi-scanner
ROOT_LIB=/usr/local/lib/pi-scanner
id "$RUN_USER" >/dev/null
[ "$RUN_USER" != "root" ] || { echo "تعذر تحديد مستخدم الخدمة؛ شغّل عبر sudo من حسابك العادي وليس من root مباشرة."; exit 1; }

apt_retry() {
  local tries=3 n=1
  until "$@"; do
    if [ "$n" -ge "$tries" ]; then
      echo "فشل أمر apt بعد $tries محاولات"
      return 1
    fi
    n=$((n + 1))
    sleep 3
  done
}

echo "==> تثبيت حزم النظام"
apt_retry apt-get update
apt_retry apt-get install -y --no-install-recommends python3-venv python3-picamera2 python3-pil i2c-tools qrencode git libjpeg-turbo-progs

echo "==> إعداد مجلدات العمل وبيئة Python"
mkdir -p "$APP_DIR/captures"
chown "$RUN_USER:$RUN_USER" "$APP_DIR/captures"
[ -d "$APP_DIR/venv" ] && chown -R "$RUN_USER:$RUN_USER" "$APP_DIR/venv"
runuser -u "$RUN_USER" -- python3 -m venv --system-site-packages "$APP_DIR/venv"
runuser -u "$RUN_USER" -- "$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

echo "==> صلاحيات الكاميرا والـ I2C"
usermod -aG video "$RUN_USER"
getent group i2c >/dev/null && usermod -aG i2c "$RUN_USER" || true

echo "==> تثبيت نسخة root-owned لـ auth.py وmanage_users.py"
mkdir -p "$ROOT_LIB"
install -o root -g root -m 644 "$APP_DIR/auth.py" "$ROOT_LIB/auth.py"
install -o root -g root -m 755 "$APP_DIR/manage_users.py" "$ROOT_LIB/manage_users.py"

echo "==> الإعداد في $CONF"
mkdir -p "$CONF"
chown "root:$RUN_USER" "$CONF"; chmod 750 "$CONF"
if [ ! -f "$CONF/config.env" ]; then
  cp "$APP_DIR/config.env.example" "$CONF/config.env"
fi
if [ ! -s "$CONF/secret" ]; then
  ( umask 077 && python3 -c "import secrets; print(secrets.token_hex(32))" > "$CONF/secret" )
fi
chown "root:$RUN_USER" "$CONF/secret" "$CONF/config.env"; chmod 640 "$CONF/secret" "$CONF/config.env"

PORT_VAL="$(awk -F= '/^PORT=/{gsub(/[[:space:]]*(#.*)?$/, "", $2); if ($2 != "") print $2}' "$CONF/config.env" | head -n1)"
PORT="${PORT_VAL:-5000}"

echo "==> التحقق من قاعدة sudoers قبل التفعيل"
POWEROFF_BIN="/sbin/poweroff"
[ -x /usr/sbin/poweroff ] && POWEROFF_BIN="/usr/sbin/poweroff"
TMP_SUDOERS="$(mktemp)"
echo "$RUN_USER ALL=(root) NOPASSWD: $POWEROFF_BIN" > "$TMP_SUDOERS"
chmod 440 "$TMP_SUDOERS"
visudo -cf "$TMP_SUDOERS" >/dev/null
mv "$TMP_SUDOERS" /etc/sudoers.d/pi-scanner
chmod 440 /etc/sudoers.d/pi-scanner

echo "==> الحسابات"
PYTHONPATH="$ROOT_LIB" PI_SCANNER_CONFIG="$CONF" PORT="$PORT" python3 "$ROOT_LIB/manage_users.py" bootstrap
if [ -f "$CONF/users.json" ]; then
  chown "root:$RUN_USER" "$CONF/users.json"
  chmod 640 "$CONF/users.json"
fi

echo "==> خدمة systemd"
sed -e "s|__USER__|$RUN_USER|g" -e "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/pi-scanner.service"   > /etc/systemd/system/pi-scanner.service
systemctl daemon-reload
systemctl enable pi-scanner.service
systemctl restart pi-scanner.service
sleep 4
systemctl --no-pager --lines=5 status pi-scanner.service || true
echo
echo "تم. افتح: http://$(hostname -I | awk '{print $1}'):$PORT"
