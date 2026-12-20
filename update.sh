#!/usr/bin/env bash
# تحديث يدوي آمن: يرفض التعديلات المحلية، يدعم --ref (tag/commit) والفرع الافتراضي،
# يحدّث النسخة root-owned وملف الخدمة، ويتراجع كاملاً عند فشل التشغيل.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "شغّله بـ: sudo ./update.sh [-y] [--ref TAG]"; exit 1; }

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER="$(stat -c %U "$APP_DIR")"
ROOT_LIB="/usr/local/lib/pi-scanner"
UNIT=/etc/systemd/system/pi-scanner.service
# مستخدم الخدمة المثبّت فعلاً (حتى لا يتغير بصمت إن اختلف عن مالك المجلد)
SERVICE_USER=""
[ -f "$UNIT" ] && SERVICE_USER="$(awk -F= '/^User=/{print $2; exit}' "$UNIT")"
SERVICE_USER="${SERVICE_USER:-$OWNER}"

cd "$APP_DIR"
[ -d .git ] || { echo "هذا المجلد ليس مستودع git."; exit 1; }

AUTO_YES=0
TARGET_REF=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -y) AUTO_YES=1; shift ;;
    --ref) TARGET_REF="${2:?حدد tag أو commit}"; shift 2 ;;
    *) echo "خيار غير معروف: $1"; exit 1 ;;
  esac
done

as_owner() { runuser -u "$OWNER" -- "$@"; }

if ! as_owner git diff --quiet || ! as_owner git diff --cached --quiet; then
  echo "مرفوض: توجد تعديلات محلية غير محفوظة في المستودع."
  exit 1
fi

PREV_HEAD="$(as_owner git rev-parse HEAD)"
PREV_BRANCH="$(as_owner git symbolic-ref --quiet --short HEAD || true)"
as_owner git fetch --tags --quiet || { echo "فشل git fetch (تحقق من الشبكة)."; exit 1; }

UPSTREAM=""
if [ -n "$TARGET_REF" ]; then
  TARGET_SHA="$(as_owner git rev-parse --verify "${TARGET_REF}^{commit}")" || { echo "مرجع غير معروف: $TARGET_REF"; exit 1; }
  if [ "${UPDATE_REQUIRE_SIGNED_TAG:-0}" = "1" ]; then
    as_owner git verify-tag "$TARGET_REF"
  fi
  if [ "$TARGET_SHA" = "$PREV_HEAD" ]; then echo "لا توجد تحديثات."; exit 0; fi
  COMPARE_RANGE="${PREV_HEAD}..${TARGET_SHA}"
else
  # يعمل أيضاً من وضع detached HEAD بعد استخدام --ref سابقاً
  if as_owner git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
    UPSTREAM='@{u}'
  else
    UPSTREAM="origin/main"
  fi
  as_owner git rev-parse --verify "${UPSTREAM}^{commit}" >/dev/null || { echo "تعذر تحديد الفرع البعيد ($UPSTREAM)."; exit 1; }
  COMPARE_RANGE="HEAD..${UPSTREAM}"
fi

CHANGES="$(as_owner git log "$COMPARE_RANGE" --oneline)" || { echo "فشل قراءة سجل git."; exit 1; }
if [ -z "$CHANGES" ]; then
  if [ -n "$TARGET_REF" ]; then
    CHANGES="(انتقال إلى $TARGET_REF — إصدار أقدم أو فرع آخر)"
  else
    echo "لا توجد تحديثات."
    exit 0
  fi
fi

echo "التغييرات القادمة:"
echo "$CHANGES"
as_owner git diff --stat "$PREV_HEAD" "${TARGET_SHA:-$UPSTREAM}" || true

if [ "$AUTO_YES" -ne 1 ]; then
  read -rp "تطبيق التحديث؟ [y/N] " a
  [[ "$a" =~ ^[Yy]$ ]] || exit 0
fi

post_checkout() {
  as_owner "$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
  mkdir -p "$ROOT_LIB"
  install -o root -g root -m 644 "$APP_DIR/auth.py" "$ROOT_LIB/auth.py"
  install -o root -g root -m 755 "$APP_DIR/manage_users.py" "$ROOT_LIB/manage_users.py"
  sed -e "s|__USER__|$SERVICE_USER|g" -e "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/pi-scanner.service" > "$UNIT"
  systemctl daemon-reload
}

if [ -n "$TARGET_REF" ]; then
  as_owner git checkout --detach "$TARGET_SHA"
elif [ -n "$PREV_BRANCH" ]; then
  as_owner git merge --ff-only "$UPSTREAM"
else
  as_owner git checkout --detach "$UPSTREAM"
fi

if post_checkout && systemctl restart pi-scanner.service && sleep 4 && systemctl is-active --quiet pi-scanner.service; then
  echo "تم التحديث بنجاح إلى: $(as_owner git rev-parse --short HEAD)"
else
  echo "فشل التحديث أو تشغيل الخدمة؛ جاري التراجع إلى $PREV_HEAD ..."
  if [ -n "$PREV_BRANCH" ]; then
    as_owner git checkout --quiet "$PREV_BRANCH"
    as_owner git reset --hard --quiet "$PREV_HEAD"
  else
    as_owner git checkout --quiet --detach "$PREV_HEAD"
  fi
  post_checkout || true
  systemctl restart pi-scanner.service || true
  exit 1
fi
