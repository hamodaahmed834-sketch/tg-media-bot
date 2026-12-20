# Telegram media bot (Pyrogram)

بوت تيليجرام بيسحب الصور/الفيديو/الملصقات من قنواتك ويعملها ZIP أو حزم ملصقات.

## التشغيل
- Docker web service (Render) بينفذ `python bot.py`.
- الإعدادات كلها من متغيرات البيئة (Secrets): `TG_API_ID`, `TG_API_HASH`, `TG_BOT_TOKEN`, `TG_ADMIN_ID`, `TG_USER_SESSION_STRING`.
- البوت بيشتغل على منفذ `$PORT` بـ health endpoint بسيط (`/` → ok) عشان الاستضافة تفضل شغالة.

## إيقافه أو حذفه
- Render Dashboard → الخدمة → **Suspend** (إيقاف مؤقت) أو **Delete Web Service** (حذف نهائي).
- حذف الريبو من GitHub كمان بيوقف كل حاجة.

## ملاحظات
- قناة `7alb mazag` ممنوعة في الكود (hard block) ومش هتظهر في قائمة القنوات.
- الجلسة والملفات المؤقتة بتتمسح مع كل restart للخدمة.
