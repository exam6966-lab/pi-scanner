#!/usr/bin/env bash
# استعادة نسخة Pi Scanner: يتحقق من sha256، يفك age/gpg، ويفحص مسارات الأرشيف قبل أي كتابة.
#   sudo ./restore-sd.sh [-y] <archive.tar.gz | archive.age | archive.gpg>
# فك age يحتاج PI_BACKUP_IDENTITY=<ملف المفتاح الخاص>؛ فك gpg المتماثل يقبل PI_BACKUP_PASSPHRASE_FILE.
set -euo pipefail
umask 077
[ "$(id -u)" -eq 0 ] || { echo "شغّله بـ: sudo ./restore-sd.sh [-y] <archive>"; exit 1; }

AUTO_YES=0
if [ "${1:-}" = "-y" ]; then AUTO_YES=1; shift; fi
ARCHIVE="${1:?حدد مسار ملف النسخة الاحتياطية}"
[ -f "$ARCHIVE" ] || { echo "الملف غير موجود: $ARCHIVE"; exit 1; }

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(stat -c %U "$APP_DIR")}"
[ "$RUN_USER" != "root" ] || { echo "تعذر تحديد مستخدم الخدمة (شغّل عبر sudo من حسابك)."; exit 1; }
id "$RUN_USER" >/dev/null

TMP_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR"
trap 'rm -rf "$TMP_DIR"' EXIT

# 1) سلامة الملف
if [ -f "${ARCHIVE}.sha256" ]; then
  expected="$(awk '{print $1; exit}' "${ARCHIVE}.sha256")"
  actual="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
  [ "$expected" = "$actual" ] || { echo "مرفوض: بصمة sha256 لا تطابق الملف."; exit 1; }
  echo "تم التحقق من sha256."
else
  echo "تحذير: لا يوجد ملف ${ARCHIVE}.sha256 — لم يُتحقق من السلامة."
fi

# 2) فك التشفير إن لزم
PLAIN="$ARCHIVE"
case "$ARCHIVE" in
  *.age)
    command -v age >/dev/null 2>&1 || { echo "age غير مثبت"; exit 1; }
    [ -n "${PI_BACKUP_IDENTITY:-}" ] && [ -f "$PI_BACKUP_IDENTITY" ] || { echo "حدد PI_BACKUP_IDENTITY (ملف مفتاح age الخاص)"; exit 1; }
    PLAIN="$TMP_DIR/bundle.tar.gz"
    age -d -i "$PI_BACKUP_IDENTITY" -o "$PLAIN" "$ARCHIVE"
    ;;
  *.gpg)
    command -v gpg >/dev/null 2>&1 || { echo "gpg غير مثبت"; exit 1; }
    PLAIN="$TMP_DIR/bundle.tar.gz"
    if [ -n "${PI_BACKUP_PASSPHRASE_FILE:-}" ]; then
      gpg --batch --yes --pinentry-mode loopback --passphrase-file "$PI_BACKUP_PASSPHRASE_FILE" -o "$PLAIN" -d "$ARCHIVE"
    else
      gpg --yes -o "$PLAIN" -d "$ARCHIVE"
    fi
    ;;
esac

# 3) فحص محتوى أي أرشيف قبل فكه: لا روابط، لا مسارات مطلقة أو ..، وأسماء متوقعة فقط
validate_tar() {
  local file="$1" allow="$2" name
  if tar -tvzf "$file" | cut -c1 | grep -qE '^[lh]'; then
    echo "مرفوض: الأرشيف يحتوي روابط رمزية أو صلبة."; exit 1
  fi
  while IFS= read -r name; do
    case "$name" in
      /*|../*|*/../*|*/..|..) echo "مرفوض: مسار خطر في الأرشيف: $name"; exit 1 ;;
    esac
    [[ "$name" =~ $allow ]] || { echo "مرفوض: مسار غير متوقع في الأرشيف: $name"; exit 1; }
  done < <(tar -tzf "$file")
}

OUTER_ALLOW='^(\.|\./|(\./)?(etc-pi-scanner\.tar\.gz|settings\.json|captures\.tar\.gz))$'
validate_tar "$PLAIN" "$OUTER_ALLOW"
tar -xzf "$PLAIN" -C "$TMP_DIR" --no-same-owner

[ -f "$TMP_DIR/etc-pi-scanner.tar.gz" ] || { echo "النسخة لا تحتوي etc-pi-scanner.tar.gz؛ ليست نسخة Pi Scanner صالحة."; exit 1; }
validate_tar "$TMP_DIR/etc-pi-scanner.tar.gz" '^pi-scanner(/[^/]+)?/?$'
if [ -f "$TMP_DIR/captures.tar.gz" ]; then
  validate_tar "$TMP_DIR/captures.tar.gz" '^captures(/[^/]+)?/?$'
fi

# 4) تأكيد
echo "ستُستبدل إعدادات /etc/pi-scanner (حسابات، سر الجلسات، config.env)، وتُدمج الصور في $APP_DIR/captures."
if [ "$AUTO_YES" -ne 1 ]; then
  read -rp "متابعة الاستعادة؟ [y/N] " a
  [[ "$a" =~ ^[Yy]$ ]] || { echo "أُلغيت."; exit 0; }
fi

# 5) نسخة أمان من الحالي ثم الاستعادة
if [ -d /etc/pi-scanner ]; then
  SAFE="/etc/pi-scanner.bak-$(date +%F-%H%M%S)"
  cp -a /etc/pi-scanner "$SAFE"
  echo "نسخة أمان من الإعداد الحالي: $SAFE"
fi
mkdir -p /etc/pi-scanner
tar -xzf "$TMP_DIR/etc-pi-scanner.tar.gz" -C /etc --no-same-owner
chown -R "root:$RUN_USER" /etc/pi-scanner
chmod 750 /etc/pi-scanner
chmod 640 /etc/pi-scanner/config.env /etc/pi-scanner/secret /etc/pi-scanner/users.json 2>/dev/null || true

if [ -f "$TMP_DIR/settings.json" ]; then
  cp "$TMP_DIR/settings.json" "$APP_DIR/settings.json"
  chown "$RUN_USER:$RUN_USER" "$APP_DIR/settings.json"
fi
if [ -f "$TMP_DIR/captures.tar.gz" ]; then
  mkdir -p "$APP_DIR/captures"
  tar -xzf "$TMP_DIR/captures.tar.gz" -C "$APP_DIR" --no-same-owner
  chown -R "$RUN_USER:$RUN_USER" "$APP_DIR/captures"
fi

systemctl restart pi-scanner.service
echo "تمت الاستعادة وإعادة تشغيل الخدمة."
