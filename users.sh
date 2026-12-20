#!/usr/bin/env bash
# إدارة الحسابات عبر النسخة المملوكة لـ root فقط: ./users.sh list | add NAME ROLE | remove NAME | reset NAME
set -euo pipefail
ROOT_LIB="/usr/local/lib/pi-scanner"
if [ "$(id -u)" -ne 0 ]; then exec sudo "$0" "$@"; fi
[ -f /etc/pi-scanner/config.env ] && { set -a; . /etc/pi-scanner/config.env; set +a; }
# لا رجوع لنسخة المجلد (يملكها المستخدم) — تشغيلها كـ root يفتح ثغرة تصعيد صلاحيات
if [ ! -f "$ROOT_LIB/manage_users.py" ]; then
  echo "النسخة المحمية غير موجودة في $ROOT_LIB. شغّل: sudo ./install.sh أو sudo ./update.sh" >&2
  exit 1
fi
cd "$ROOT_LIB"
PYTHONPATH="$ROOT_LIB" PI_SCANNER_CONFIG=/etc/pi-scanner exec python3 "$ROOT_LIB/manage_users.py" "$@"
