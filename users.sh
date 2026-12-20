#!/usr/bin/env bash
# إدارة الحسابات عبر النسخة المملوكة لـ root فقط: ./users.sh list | add NAME ROLE | remove NAME | reset NAME
set -euo pipefail
ROOT_LIB="/usr/local/lib/pi-scanner"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "$(id -u)" -ne 0 ]; then exec sudo "$0" "$@"; fi
[ -f /etc/pi-scanner/config.env ] && { set -a; . /etc/pi-scanner/config.env; set +a; }
if [ -f "$ROOT_LIB/manage_users.py" ]; then
  cd "$ROOT_LIB"
  PYTHONPATH="$ROOT_LIB" PI_SCANNER_CONFIG=/etc/pi-scanner exec python3 "$ROOT_LIB/manage_users.py" "$@"
fi
cd "$APP_DIR"
PI_SCANNER_CONFIG=/etc/pi-scanner exec python3 manage_users.py "$@"
