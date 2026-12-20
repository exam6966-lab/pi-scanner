# وثيقة مشروع `pi-scanner` V2.4.1 الكاملة

حزمة موحّدة تضم جميع ملفات المشروع المحدّثة حتى الإصدار **V2.4.1** (تفاصيل V2.4.1 في `CHANGELOG.md`).

## أبرز التحديثات في V2.4
- **`auth.py`:** التحقق من `X-Forwarded-For` عبر `ipaddress.ip_address` في `client_ip()`، واستخدام `OrderedDict` لـ LRU حقيقي في `RateLimiter` بحيث لا تطيل `blocked()` عمر العناوين غير المحظورة.
- **`stream.py`:** استدعاء `auth.validate_secret_on_startup()` عند بدء التشغيل، واستخدام `auth.client_ip()` فعلياً (V2.4.1)، واشتراط `X-Requested-With` بجانب فحص `Origin`/`Referer` على طلبات التعديل.
- **`index.html`:** إغلاق `<div class="status-group">` قبل `<div class="top-group">`, وإلغاء `hbTimer` صراحةً داخل `showLogin()`.
- **`backup-sd.sh`:** دعم `PI_BACKUP_PASSPHRASE_FILE` مع `gpg --batch --yes --pinentry-mode loopback --passphrase-file` في التشفير المتماثل.
- **ملاحظة أمنية حول `users.json`:** يحتوي `users.json` على `salt` و`hash` (وليس الرموز النصية)، وتُحصر قراءته في خدمة التشغيل ضمن `/etc/pi-scanner`.

## التشغيل والتحقق
```bash
git clone https://github.com/exam6966-lab/pi-scanner.git
cd pi-scanner
chmod +x install.sh update.sh users.sh backup-sd.sh restore-sd.sh doctor.sh manage_users.py
sudo ./install.sh
sudo ./doctor.sh
```
