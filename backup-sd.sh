#!/usr/bin/env bash
# نسخ احتياطي آمن لـ Pi Scanner (umask 077 + chmod 600 + sha256 + تشفير اختياري age/gpg)
set -euo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAMP="$(date +%F-%H%M%S)"
OUT="${1:-$HOME/pi-scanner-backup-${STAMP}.tar.gz}"
ENCRYPT_MODE="${PI_BACKUP_ENCRYPT:-none}" # none | age | gpg
RECIPIENT="${PI_BACKUP_RECIPIENT:-}"
PASSPHRASE_FILE="${PI_BACKUP_PASSPHRASE_FILE:-}"

TMP_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR"
trap 'rm -rf "$TMP_DIR"' EXIT

if [ -d /etc/pi-scanner ]; then
  tar --numeric-owner -czf "$TMP_DIR/etc-pi-scanner.tar.gz" -C /etc pi-scanner
fi
if [ -f "$APP_DIR/settings.json" ]; then
  cp -p "$APP_DIR/settings.json" "$TMP_DIR/settings.json"
fi
if [ -d "$APP_DIR/captures" ] && [ -n "$(ls -A "$APP_DIR/captures" 2>/dev/null || true)" ]; then
  tar --numeric-owner -czf "$TMP_DIR/captures.tar.gz" -C "$APP_DIR" captures
fi

ARCHIVE_PLAIN="$TMP_DIR/bundle.tar.gz"
tar --numeric-owner -czf "$ARCHIVE_PLAIN" -C "$TMP_DIR" .

FINAL_OUT="$OUT"
case "$ENCRYPT_MODE" in
  none)
    cp "$ARCHIVE_PLAIN" "$FINAL_OUT"
    ;;
  age)
    command -v age >/dev/null 2>&1 || { echo "age غير مثبت"; exit 1; }
    [ -n "$RECIPIENT" ] || { echo "حدد PI_BACKUP_RECIPIENT لمفتاح age"; exit 1; }
    FINAL_OUT="${OUT%.age}.age"
    age -r "$RECIPIENT" -o "$FINAL_OUT" "$ARCHIVE_PLAIN"
    ;;
  gpg)
    command -v gpg >/dev/null 2>&1 || { echo "gpg غير مثبت"; exit 1; }
    FINAL_OUT="${OUT%.gpg}.gpg"
    if [ -n "$RECIPIENT" ]; then
      gpg --batch --yes --encrypt -r "$RECIPIENT" -o "$FINAL_OUT" "$ARCHIVE_PLAIN"
    else
      [ -s "$PASSPHRASE_FILE" ] || { echo "حدد PI_BACKUP_PASSPHRASE_FILE للتشفير المتماثل غير التفاعلي"; exit 1; }
      gpg --batch --yes --symmetric --cipher-algo AES256 --pinentry-mode loopback --passphrase-file "$PASSPHRASE_FILE" -o "$FINAL_OUT" "$ARCHIVE_PLAIN"
    fi
    ;;
  *)
    echo "وضع تشفير غير مدعوم: $ENCRYPT_MODE"
    exit 1
    ;;
esac

chmod 600 "$FINAL_OUT"
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum "$FINAL_OUT" > "${FINAL_OUT}.sha256"
  chmod 600 "${FINAL_OUT}.sha256"
fi
echo "تم إنشاء النسخة الاحتياطية: $FINAL_OUT"
