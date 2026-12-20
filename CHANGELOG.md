# سجل التغييرات — `pi-scanner`

## V2.4 — توحيد المرجع والصلاحيات

### تغييرات وثائقية ومعمارية
- اعتماد حزمة V2.4 الموحّدة كمرجع وحيد بدلاً من خلط أرشيفات V2–V2.3 أو إبقاء إدخالات قديمة مثل `_gitignore` و`config_env.example`.
- فصل Fallback AP / Captive Portal (`netwatch.py`, `pi-scanner-wifi`, `setup.html`, `pi-scanner-net.service`) إلى مرحلة أو فرع مستقل بعد فحص `sudoers` و`rfkill`.
- توحيد صلاحيات `/api/autofocus`: حصر `enable`/`disable` بدور `admin` مع بقاء `trigger` متاحاً لـ `operator`.

### بنود مفتوحة قيد التحقق على العتاد
- قياس `MemAvailable` والـ `Watchdog` في اختبار 10 دقائق مع `MemoryMax=380M` و`ON_DEMAND_STREAM=false`.
- التحقق من سقوط `jpegtran` الآمن إلى `Pillow` وتسجيل `rotated_ok`.
- التحقق من تحرير فتحات `MAX_STREAMS` عند انقطاع العميل أثناء الخمول أو إيقاف البث.

---

## ملاحظات تاريخية سابقة (V2.0 – V2.3)
- سجل التطورات السابقة محفوظ في `FULL_PROJECT_DOCS.md` و`README.md` لأغراض المراجعة فقط ولا يُعدّ مرجعاً مستقلاً للإعدادات أو الصلاحيات الحالية.
