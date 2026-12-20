#!/usr/bin/env bash
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "شغّله بـ: sudo ./restore-sd.sh <archive.tar.gz>"; exit 1; }
ARCHIVE="${1:?حدد مسار ملف النسخة الاحتياطية}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(stat -c %U "$APP_DIR")}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

tar -xzf "$ARCHIVE" -C "$TMP_DIR"
mkdir -p /etc/pi-scanner
tar -xzf "$TMP_DIR/etc-pi-scanner.tar.gz" -C /etc
chown -R "root:$RUN_USER" /etc/pi-scanner
chmod 750 /etc/pi-scanner
chmod 640 /etc/pi-scanner/config.env /etc/pi-scanner/secret /etc/pi-scanner/users.json 2>/dev/null || true

[ -f "$TMP_DIR/settings.json" ] && cp "$TMP_DIR/settings.json" "$APP_DIR/settings.json" && chown "$RUN_USER:$RUN_USER" "$APP_DIR/settings.json"
[ -f "$TMP_DIR/captures.tar.gz" ] && tar -xzf "$TMP_DIR/captures.tar.gz" -C "$APP_DIR" && chown -R "$RUN_USER:$RUN_USER" "$APP_DIR/captures"

systemctl restart pi-scanner.service
echo "تمت الاستعادة وإعادة تشغيل الخدمة بنجاح."
