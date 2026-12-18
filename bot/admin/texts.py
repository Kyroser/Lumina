"""Persian user-facing texts and labels for the admin bot and console."""

from __future__ import annotations

HELP_TEXT = """راهنمای دستورهای ادمین Lumina

/status — وضعیت کلی، صف و انتشار امروز
/queue — ۱۰ مورد بعدی صف
/platforms — وضعیت پلتفرم‌ها، توقف و geo-block
/skip ID [platform] — حذف مورد از صف
/now ID [platform] — انتشار در اجرای بعدی (تأیید هم می‌کند)
/preview ID [platform] — پیش‌نمایش متن پست
/edit ID متن جدید — ویرایش متن پست
/note متن — یادداشت برای برنامه‌ریز سرمقاله (یا #note متن)
/idea متن — تبدیل ایدهٔ تو به پست بازنویسی‌شده و افزودن به صف در انتظار تأیید (یا #idea متن)
/test متن — مثل /idea ولی برای آزمایش سریع مسیر تولید و تأیید (یا #test متن)
/ok ID [platform] — تأیید پست در انتظار تأیید
/reject ID [platform] — رد پست
/reschedule ID 2026-12-18 18:30 — زمان جدید (به وقت تهران)
/pin ID — اولویت بالا (بالای صف)
/report [daily|weekly] — ساخت و دریافت گزارش خلاصه (ذخیره در data/reports)
/growth platform members — ثبت تعداد اعضای کانال برای نمودار رشد (مثال: /growth telegram 120)
/verify TOOL_ID [free|vpn|sanctioned|blocked|unknown] — تأیید دسترسی ابزار در tools.json

مثال: /skip p_20261216_ab12cd bale
اگر نام پلتفرم را ننویسی، دستور روی همه‌ی پلتفرم‌های آن پست اعمال می‌شود.
شناسه‌ی پست را می‌توانی کوتاه هم بنویسی، مثلاً /preview p_20261216"""

UNKNOWN_COMMAND_FA = "❌ دستور ناشناخته است. برای دیدن راهنما /help را بفرست."

STATUS_LABELS_FA = {
    "queued": "در صف",
    "needs_image": "نیاز به عکس",
    "awaiting_approval": "در انتظار تأیید",
    "published": "منتشرشده",
    "failed": "ناموفق",
    "skipped": "حذف‌شده",
    "assisted": "آماده‌ی انتشار دستی",
    "draft": "پیش‌نویس",
}

HEALTH_LABELS_FA = {
    "ok": "سالم",
    "geo_blocked": "⛔ مسدود جغرافیایی (geo-block)",
    "auth": "خطای دسترسی یا توکن",
    "config": "خطای تنظیمات",
    "transient": "خطای موقت شبکه",
    "rate_limit": "محدودیت نرخ ارسال",
    "format": "خطای قالب پیام",
    "error": "خطا",
    "unknown": "بررسی‌نشده",
}

ACCESS_LABELS_FA = {
    "free": "آزاد (بدون فیلترشکن)",
    "vpn": "نیاز به VPN یا فیلترشکن",
    "sanctioned": "تحریم‌شده",
    "blocked": "مسدود",
    "unknown": "نامشخص",
}
