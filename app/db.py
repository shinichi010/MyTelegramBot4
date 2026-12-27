"""
طبقة قاعدة البيانات (MongoDB) - تخزن فقط بيانات نصية:
- مستخدمين (يوزر/اسم/آيدي)
- رسائل قابلة للتعديل (بداية، جودة، أخطاء، انتظار...)
- سجل روابط
- قائمة محظورين
- منصات موقوفة مؤقتاً
- إحصائيات

ملاحظة: لا تُخزَّن أي فيديوهات أو صور هنا إطلاقاً - القاعدة نصوص فقط.
"""
import copy
import logging
import threading
import time
from datetime import datetime, timezone, timedelta

from pymongo import MongoClient, ASCENDING

from . import config

logger = logging.getLogger("db")

_client = None
_db = None

# ---------- كاش بالذاكرة للقراءات المتكررة ----------
# كل رسالة/زر كان يسوي عدة استعلامات لـ Atlas (رسالة، إعداد، لغة، حظر...)، وكل استعلام شبكة
# (عشرات الميلي ثانية) يجمّد حلقة البوت. هنا نخزن النتائج بالذاكرة؛ أي تعديل يمر عبر دوال هذا الملف
# يمسح المدخل المعني فوراً (البوت عملية وحدة)، و DB_CACHE_TTL_SECONDS فقط شبكة أمان. 0 = بدون كاش.
_cache: dict = {}
_cache_lock = threading.Lock()
_CACHE_MISS = object()      # "ما لقينا بالكاش"
_ABSENT = object()          # "القاعدة ما فيها هالقيمة" (نخزنه حتى الغياب ما يعيد الاستعلام)
_CACHE_MAX_ENTRIES = 20000
_now = time.monotonic


def _cache_get(key):
    ttl = config.DB_CACHE_TTL_SECONDS
    if ttl <= 0:
        return _CACHE_MISS
    with _cache_lock:
        item = _cache.get(key)
        if item is None:
            return _CACHE_MISS
        stored_at, value = item
        if _now() - stored_at > ttl:
            _cache.pop(key, None)
            return _CACHE_MISS
        return value


def _cache_put(key, value):
    if config.DB_CACHE_TTL_SECONDS <= 0:
        return
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX_ENTRIES:
            _cache.clear()  # صمام أمان: ما نخلي الكاش يكبر بلا حد
        _cache[key] = (_now(), value)


def _cache_drop(*keys):
    with _cache_lock:
        for key in keys:
            _cache.pop(key, None)


def cache_clear():
    with _cache_lock:
        _cache.clear()
    _known_users.clear()
    _failures_zero.clear()


def _cached(key, loader):
    value = _cache_get(key)
    if value is _CACHE_MISS:
        value = loader()
        _cache_put(key, value)
    return value


# مستخدمين شفناهم (user_id -> (username, full_name)): نتجنب upsert لكل رسالة، ونحدّث اليوزر لو تغيّر
_known_users: dict = {}
# منصات عدّادها صفر اصلاً: نتجنب كتابة reset_failures بكل تحميل ناجح
_failures_zero: set = set()

# --- الرسائل الافتراضية (تُستخدم أول مرة فقط، بعدها تنقرأ وتتعدل من القاعدة) ---
# كل مفتاح فيه نسختين: ar (عربي) و en (إنكليزي)
DEFAULT_MESSAGES = {
    "welcome": {
        "ar": (
            "هلا والف هلا بيك 👋\n\n"
            "ارسلي رابط فيديو من X ( تويتر )، دويين ( التيك توك الصيني )، ويشات ( WeChat )، "
            "RedNote ( شياوخونغشو )، Bilibili، او Alipay وراح أنزلك المحتوى.\n\n"
            "💠 روابط X، RedNote، وBilibili: راح تطلع الك خيارات جودة (مع الحجم) تختار منها.\n"
            "💠 روابط دويين وويشات وAlipay: يتنزل تلقائياً بأعلى جودة متوفرة (فيديو او صور).\n\n"
            "📊 ارسل /stats حتى تشوف إحصائياتك وتتحكم بإعداداتك الشخصية "
            "(معلومات المنشور، التحقق من الرابط، المعاينة السريعة)."
        ),
        "en": (
            "Hey there 👋\n\n"
            "Send me a video link from X (Twitter), Douyin (Chinese TikTok), WeChat Channels, "
            "RedNote (Xiaohongshu), Bilibili, or Alipay and I'll download it for you.\n\n"
            "💠 X, RedNote, and Bilibili links: you'll get quality options (with size) to choose from.\n"
            "💠 Douyin, WeChat and Alipay links: downloaded automatically at the best available quality (video or photos).\n\n"
            "📊 Send /stats to see your stats and control your personal settings "
            "(post info, link verification, quick preview)."
        ),
    },
    "unsupported_link": {
        "ar": "بس روابط X، دويين، ويشات، RedNote، Bilibili، او Alipay مدعومة حالياً 🙏",
        "en": "Only X, Douyin, WeChat, RedNote, Bilibili, or Alipay links are supported right now 🙏",
    },
    "fetching_qualities": {
        "ar": "🔍 اجيب خيارات الجودة...",
        "en": "🔍 Fetching quality options...",
    },
    "choose_quality": {
        "ar": "اختار الجودة اللي تريدها 👇",
        "en": "Choose the quality you want 👇",
    },
    "downloading": {
        "ar": "⬇️ جاري التحميل...",
        "en": "⬇️ Downloading...",
    },
    "downloading_douyin": {
        "ar": "⬇️ جاري التحميل بأعلى جودة...",
        "en": "⬇️ Downloading at the best quality...",
    },
    "download_error": {
        "ar": "صار خطأ بالتحميل ❌\nجرب مرة ثانية، وإذا استمرت المشكلة اضغط الزر تحت للإبلاغ.",
        "en": "A download error occurred ❌\nTry again, and if it keeps happening tap the button below to report it.",
    },
    "post_info_error": {
        "ar": "صار خطأ بجلب معلومات المنشور ❌",
        "en": "Failed to fetch post info ❌",
    },
    "post_info_template": {
        "ar": (
            "ℹ️ *معلومات المنشور*\n"
            "👤 الاسم: {uploader}\n"
            "🔗 اليوزر: {handle}\n"
            "📝 الوصف: {description}\n"
            "{count_line}"
        ),
        "en": (
            "ℹ️ *Post Info*\n"
            "👤 Name: {uploader}\n"
            "🔗 Handle: {handle}\n"
            "📝 Description: {description}\n"
            "{count_line}"
        ),
    },
    "quality_fetch_error": {
        "ar": "ما گدرت اجيب معلومات الرابط ❌\nجرب مرة ثانية، وإذا استمرت المشكلة اضغط الزر تحت للإبلاغ.",
        "en": "Couldn't fetch link info ❌\nTry again, and if it keeps happening tap the button below to report it.",
    },
    "expired_request": {
        "ar": "انتهت صلاحية هذا الطلب، ارسل الرابط مرة اخرى 🔄",
        "en": "This request has expired, please send the link again 🔄",
    },
    "platform_disabled": {
        "ar": "التحميل من هذه المنصة متوقف حالياً 🚫",
        "en": "Downloads from this platform are currently disabled 🚫",
    },
    "user_banned": {
        "ar": "ما تكدر تستخدم البوت حالياً 🚫",
        "en": "You can't use this bot right now 🚫",
    },
    "maintenance_mode": {
        "ar": "🛠️ البوت تحت الصيانة حالياً، رجاءً حاول بعد شوي.",
        "en": "🛠️ The bot is under maintenance right now, please try again shortly.",
    },
    "file_too_large": {
        "ar": "الملف حجمه اكبر من {max_size} ميكا، ما يگدر البوت يرسله ❌",
        "en": "The file is larger than {max_size} MB, the bot can't send it ❌",
    },
    "queue_wait": {
        "ar": (
            "⏳ حالياً اكو تحميل ثقيل شغال. انت رقمك {position} بالطابور.\n"
            "راح يبدأ تحميلك تلقائياً بعد ما يخلص اللي گبلك."
        ),
        "en": (
            "⏳ A heavy download is currently running. You're number {position} in the queue.\n"
            "Your download will start automatically once the one before you finishes."
        ),
    },
    "fallback_retrying": {
        "ar": "🔄 جاري إعادة المحاولة بطريقة بديلة...",
        "en": "🔄 Retrying with an alternative method...",
    },
    "fallback_failed": {
        "ar": "❌ فشلت المحاولة البديلة بعد.\nما انخصم شي من رصيدك ✅\nجرب مرة ثانية، وإذا استمرت المشكلة اضغط الزر تحت للإبلاغ.",
        "en": "❌ The alternative method also failed.\nNothing was deducted from your balance ✅\nTry again, and if it keeps happening tap the button below to report it.",
    },
    "fallback_limit_reached": {
        "ar": (
            "وصلت لحد المحاولات البديلة المسموحة هذا الأسبوع ({limit}). "
            "حاول مرة اخرى الأسبوع الجاي 🔁"
        ),
        "en": (
            "You've reached this week's alternative-attempt limit ({limit}). "
            "Try again next week 🔁"
        ),
    },
    "link_verify_failed": {
        "ar": "هذا الرابط ما يشتغل او غير متاح ❌\n{url}",
        "en": "This link doesn't work or isn't available ❌\n{url}",
    },
    "fallback_confirm": {
        "ar": (
            "🔀 *المحاولة البديلة* ({platform})\n\n"
            "هذي الطريقة تشتغل 100% وتنزل الفيديو من مصدر بديل.\n\n"
            "🎁 مجانية متبقية هذا الأسبوع: {free_left}\n"
            "💎 رصيدك المدفوع: {paid_balance}\n\n"
            "راح تُستهلك من المجانية أولاً، وبعدها من رصيدك المدفوع.\n"
            "ما ينخصم شي إلا بعد ما يوصلك الفيديو ✅"
        ),
        "en": (
            "🔀 *Alternative method* ({platform})\n\n"
            "This method works 100% and downloads the video from a backup source.\n\n"
            "🎁 Free attempts left this week: {free_left}\n"
            "💎 Your paid balance: {paid_balance}\n\n"
            "Free attempts are used first, then your paid balance.\n"
            "Nothing is deducted until the video is delivered ✅"
        ),
    },
    "fallback_no_credit": {
        "ar": (
            "🔀 *المحاولة البديلة* ({platform})\n\n"
            "خلصت محاولاتك المجانية لهذا الأسبوع وما عندك رصيد بـ{platform}.\n"
            "تقدر تشتري تحميلات بالنجوم ⭐ وتكمل، وراح ينزل هذا الفيديو تلقائياً بعد الدفع:"
        ),
        "en": (
            "🔀 *Alternative method* ({platform})\n\n"
            "You've used your free attempts this week and have no {platform} balance.\n"
            "You can buy downloads with Stars ⭐ - this video will download automatically after payment:"
        ),
    },
    "paysupport": {
        "ar": (
            "🛟 *دعم المدفوعات*\n\n"
            "لو صارت مشكلة بأي عملية دفع (نجوم انخصمت وما وصلك رصيد، او تريد استرجاع)، "
            "تواصل وياي مباشرة: @snh_1\n\n"
            "ابعث آيدي حسابك وصورة الفاتورة إن أمكن."
        ),
        "en": (
            "🛟 *Payment support*\n\n"
            "If anything goes wrong with a payment (Stars charged but no credit, or you want a refund), "
            "contact me directly: @snh_1\n\n"
            "Please include your account ID and a screenshot of the invoice if possible."
        ),
    },
    "wechat_disabled": {
        "ar": "تحميل ويشات مو مفعّل حالياً 🙏",
        "en": "WeChat downloads aren't enabled right now 🙏",
    },
    # ============ المرحلة الثانية: نصوص كانت مدفونة بالكود ============
    "help": {
        "ar": (
            "📖 *الأوامر المتوفرة*\n\n"
            "/start — رسالة الترحيب وشرح المنصات المدعومة\n"
            "/stats — إحصائياتك الشخصية + رصيدك + إعداداتك\n"
            "/buy — شراء تحميلات بالنجوم ⭐\n"
            "/help — هذي الرسالة\n\n"
            "📎 *شلون تستخدم البوت*\n"
            "بس ارسل رابط من X، دويين، ويشات، RedNote، Bilibili، او Alipay — تقدر ترسل عدة "
            "روابط بنفس الرسالة وراح انزلهن وحدة وحدة بالترتيب.\n\n"
            "▪️ روابط X، RedNote، وBilibili: تطلع الك خيارات جودة مع الحجم تختار منها.\n"
            "▪️ روابط دويين وويشات وAlipay: تتنزل تلقائياً بأعلى جودة متوفرة.\n"
            "▪️ اي فيديو تكدر تحمل الصوت بس منه (MP3) بزر منفصل."
        ),
        "en": (
            "📖 *Available commands*\n\n"
            "/start — Welcome message and supported platforms\n"
            "/stats — Your personal stats + balance + settings\n"
            "/buy — Buy downloads with Stars ⭐\n"
            "/help — This message\n\n"
            "📎 *How to use the bot*\n"
            "Just send a link from X, Douyin, WeChat, RedNote, Bilibili, or Alipay — you can send several "
            "links in one message and I'll download them one by one in order.\n\n"
            "▪️ X, RedNote and Bilibili links: you get quality options with sizes to choose from.\n"
            "▪️ Douyin, WeChat and Alipay links: downloaded automatically in the best available quality.\n"
            "▪️ For any video you can download the audio only (MP3) with a separate button."
        ),
    },
    "help_admin": {
        "ar": "\n\n🛠️ انت أدمن - استخدم /admin لفتح لوحة التحكم.\nلو صارت عالق بمنتصف تعديل رسالة/ستيكر/حد رقمي وتريد تلغيه، استخدم /cancel.",
        "en": "\n\n🛠️ You're an admin - use /admin to open the control panel.\nIf you get stuck in the middle of editing a message/sticker/limit, use /cancel.",
    },
    "deeplink_invalid": {
        "ar": "رابط الـ Deep Link غير صالح، جرب ترسل الرابط مباشرة ❌",
        "en": "The deep link is invalid, try sending the link directly ❌",
    },
    "cancel_done": {
        "ar": "✅ تم إلغاء العملية المعلقة.",
        "en": "✅ Pending operation cancelled.",
    },
    "cancel_none": {
        "ar": "ماكو عملية معلقة حالياً.",
        "en": "There's no pending operation.",
    },
    "multi_links": {
        "ar": "📋 لقيت {count} روابط بالرسالة، راح انزلهن وحدة وحدة بالترتيب.",
        "en": "📋 Found {count} links in the message, I'll download them one by one in order.",
    },
    "queue_busy": {
        "ar": "⏳ اكو تحميلات شغالة هسه، دورك رقم {position}. راح يبدأ تلقائياً 🙏",
        "en": "⏳ Other downloads are running, you're number {position} in line. It will start automatically 🙏",
    },
    "user_busy": {
        "ar": "⏳ عندك طلبات شغالة بعد. انتظر تخلص وبعدين ابعث الرابط مرة ثانية 🙏",
        "en": "⏳ You still have requests running. Wait for them to finish, then send the link again 🙏",
    },
    "unexpected_error": {
        "ar": "😕 صار خطأ غير متوقع، جرب مرة ثانية بعد شوي.",
        "en": "😕 Something unexpected went wrong, please try again in a moment.",
    },
    "too_many_links": {
        "ar": "⚠️ الرسالة فيها روابط كثيرة. راح انزل أول {max} روابط بس، وتجاهلت {skipped}. ابعث الباقي بعد ما أخلص 🙏",
        "en": "⚠️ Too many links in one message. I'll process the first {max} only and skipped {skipped}. Send the rest after I finish 🙏",
    },
    "verifying_link": {
        "ar": "🔎 جاري التحقق من الرابط...",
        "en": "🔎 Verifying the link...",
    },
    "retrying": {
        "ar": "🔄 جاري إعادة المحاولة...",
        "en": "🔄 Retrying...",
    },
    "downloading_audio": {
        "ar": "🎵 جاري تحميل الصوت...",
        "en": "🎵 Downloading audio...",
    },
    "invalid_request": {
        "ar": "طلب غير صالح ❌",
        "en": "Invalid request ❌",
    },
    "no_files": {
        "ar": "ما گدرت انزل هذا المنشور",
        "en": "Couldn't download this post",
    },
    "post_info_disabled": {
        "ar": "معلومات المنشور موقفة عام من الأدمن حالياً 🚫",
        "en": "Post info is disabled globally by the admin right now 🚫",
    },
    "preview_disabled": {
        "ar": "المعاينة السريعة موقفة عام من الأدمن حالياً 🚫",
        "en": "Quick preview is disabled globally by the admin right now 🚫",
    },
    "fallback_disabled": {
        "ar": "المحاولة البديلة موقفة حالياً 🚫",
        "en": "The alternative method is disabled right now 🚫",
    },
    "fallback_admin": {
        "ar": "🔀 *المحاولة البديلة*\n\nأنت أدمن: مجاني وما ينخصم منك شي ✅",
        "en": "🔀 *Alternative method*\n\nYou're an admin: free, nothing is deducted ✅",
    },
    "low_balance_one": {
        "ar": "ℹ️ باقي لك تحميل واحد بالمحاولة البديلة ({platform}).",
        "en": "ℹ️ You have 1 alternative-method download left ({platform}).",
    },
    "low_balance_zero": {
        "ar": "ℹ️ خلص رصيدك بالمحاولة البديلة ({platform}). تكدر تشتري تحميلات بـ /buy ⭐",
        "en": "ℹ️ You're out of alternative-method downloads ({platform}). Use /buy to top up ⭐",
    },
    "stats_title": {
        "ar": "📊 *إحصائياتك بالبوت*\n",
        "en": "📊 *Your stats*\n",
    },
    "stats_no_downloads": {
        "ar": "\nما عندك تحميلات مسجلة لحد هسه 📭",
        "en": "\nNo downloads recorded yet 📭",
    },
    "stats_balance_title": {
        "ar": "\n💼 *رصيد المحاولة البديلة*",
        "en": "\n💼 *Alternative-method balance*",
    },
    "stats_balance_line": {
        "ar": "  • {platform}: 🎁 {free} مجانية | 💎 {paid} مدفوعة",
        "en": "  • {platform}: 🎁 {free} free | 💎 {paid} paid",
    },
    "shop_title": {
        "ar": "🛒 *شراء تحميلات بالنجوم ⭐*",
        "en": "🛒 *Buy downloads with Stars ⭐*",
    },
    "shop_pick_platform": {
        "ar": "اختار المنصة 👇",
        "en": "Choose a platform 👇",
    },
    "shop_platform_title": {
        "ar": "📦 *باقات {platform}*",
        "en": "📦 *{platform} packages*",
    },
    "shop_pick_package": {
        "ar": "اختار الباقة 👇",
        "en": "Choose a package 👇",
    },
    "shop_disabled": {
        "ar": "🚫 الشراء متوقف حالياً.",
        "en": "🚫 Purchases are currently disabled.",
    },
    "shop_invoice_error": {
        "ar": "⚠️ تعذر إنشاء الفاتورة",
        "en": "⚠️ Could not create invoice",
    },
    "invoice_title": {
        "ar": "{credits} تحميل - {platform}",
        "en": "{credits} downloads - {platform}",
    },
    "invoice_desc": {
        "ar": "رصيد دائم: {credits} تحميل بالمحاولة البديلة لمنصة {platform}.",
        "en": "Permanent credit: {credits} alternative-method downloads for {platform}.",
    },
    "pay_invalid_invoice": {
        "ar": "فاتورة غير صالحة.",
        "en": "Invalid invoice.",
    },
    "pay_platform_disabled": {
        "ar": "الشراء متوقف حالياً لهذه المنصة.",
        "en": "Purchases are disabled for this platform.",
    },
    "pay_price_changed": {
        "ar": "تغير السعر، افتح المتجر من جديد.",
        "en": "The price changed, please reopen the shop.",
    },
    "pay_unavailable": {
        "ar": "الخدمة غير متاحة حالياً، حاول بعد شوي.",
        "en": "Service unavailable, try again shortly.",
    },
    "pay_error": {
        "ar": "صار خطأ، حاول مرة ثانية.",
        "en": "Something went wrong, please try again.",
    },
    "pay_success": {
        "ar": "✅ تم الدفع!\nأُضيف {credits} تحميل لرصيد {platform}.\n💎 رصيدك الحالي: {balance}",
        "en": "✅ Payment successful!\n{credits} downloads added to your {platform} balance.\n💎 Current balance: {balance}",
    },
    "pay_unknown_payload": {
        "ar": "تم استلام دفعتك، وراح نتواصل وياك لإضافة الرصيد. 🙏",
        "en": "Payment received, we'll contact you to add your credit. 🙏",
    },
    "refund_user_notice": {
        "ar": "💸 تم استرجاع نجومك لعملية شراء. لأي استفسار: /paysupport",
        "en": "💸 Your Stars for a purchase were refunded. Questions: /paysupport",
    },
    "gift_user_notice": {
        "ar": "🎁 وصلتك هدية: {credits} تحميل بالمحاولة البديلة ({platform})!",
        "en": "🎁 You received a gift: {credits} alternative-method downloads ({platform})!",
    },
    # أزرار (تنعدل من الأدمن مثل باقي الرسائل)
    "btn_close": {"ar": "❌ إغلاق", "en": "❌ Close"},
    "btn_back": {"ar": "⬅️ رجوع", "en": "⬅️ Back"},
    "btn_cancel": {"ar": "❌ إلغاء", "en": "❌ Cancel"},
    "btn_cancel_op": {"ar": "❌ إلغاء العملية", "en": "❌ Cancel operation"},
    "btn_retry": {"ar": "🔄 أعد المحاولة", "en": "🔄 Retry"},
    "btn_fallback": {"ar": "🔀 محاولة بديلة", "en": "🔀 Alternative method"},
    "btn_use_fallback": {"ar": "✅ استخدم المحاولة", "en": "✅ Use this method"},
    "btn_buy_platform": {"ar": "🛒 اشتري تحميلات {platform}", "en": "🛒 Buy {platform} downloads"},
    "btn_buy": {"ar": "🛒 اشتري تحميلات ⭐", "en": "🛒 Buy downloads ⭐"},
    "btn_package": {"ar": "{credits} تحميل — {stars} ⭐", "en": "{credits} downloads — {stars} ⭐"},
    "btn_audio": {"ar": "🎵 حمل الصوت بس (MP3)", "en": "🎵 Audio only (MP3)"},
    "btn_audio_only": {"ar": "🎵 صوت فقط (MP3)", "en": "🎵 Audio only (MP3)"},
    "btn_done": {"ar": "✅ تم", "en": "✅ Done"},
    "btn_post_info": {"ar": "ℹ️ معلومات المنشور", "en": "ℹ️ Post info"},
    "btn_verify_link": {"ar": "🔎 التحقق من الرابط", "en": "🔎 Link verification"},
    "btn_preview": {"ar": "👁️ معاينة سريعة قبل التحميل", "en": "👁️ Quick preview"},
    "state_on_f": {"ar": "🟢 مفعّلة", "en": "🟢 On"},
    "state_off_f": {"ar": "🔴 موقفة", "en": "🔴 Off"},
    "state_on_m": {"ar": "🟢 مفعّل", "en": "🟢 On"},
    "state_off_m": {"ar": "🔴 موقف", "en": "🔴 Off"},
    "best_quality": {"ar": "أفضل جودة متوفرة", "en": "Best available quality"},
    "size_unit": {"ar": "ميكا", "en": "MB"},
    "post_multi_extra": {"ar": " (المنشور فيه {count} مقاطع/صور، راح تنزل كلهن)", "en": " (this post has {count} items, all will be downloaded)"},
    "member_since": {"ar": "📅 عضو منذ", "en": "📅 Member since"},
    "total_downloads": {"ar": "🔗 مجموع التحميلات", "en": "🔗 Total downloads"},
    "platform_x": {"ar": "X (تويتر)", "en": "X (Twitter)"},
    "platform_douyin": {"ar": "دويين", "en": "Douyin"},
    "platform_wechat": {"ar": "ويشات", "en": "WeChat"},
    "platform_rednote": {"ar": "RedNote", "en": "RedNote"},
    "platform_bilibili": {"ar": "Bilibili", "en": "Bilibili"},
    "platform_alipay": {"ar": "Alipay", "en": "Alipay"},
    "post_unknown": {"ar": "غير معروف", "en": "Unknown"},
    "post_no_handle": {"ar": "بدون يوزر", "en": "no handle"},
    "post_no_desc": {"ar": "بدون وصف", "en": "no description"},
    "post_count_line": {"ar": "🎞️ عدد المقاطع/الصور: {count}", "en": "🎞️ Number of items: {count}"},
    "dev_error_report": {
        "ar": (
            "🚨 *خطأ - {kind}*\n\n"
            "👤 المستخدم: `{user_id}` {username}\n"
            "🌐 المنصة: {platform}\n"
            "🔗 الرابط: {url}\n\n"
            "❗️ *الخطأ:*\n`{error}`"
        ),
        "en": (
            "🚨 *Error - {kind}*\n\n"
            "👤 User: `{user_id}` {username}\n"
            "🌐 Platform: {platform}\n"
            "🔗 URL: {url}\n\n"
            "❗️ *Error:*\n`{error}`"
        ),
    },
    "dev_success_report": {
        "ar": (
            "✅ *تم التنزيل - {kind}*\n\n"
            "👤 المستخدم: `{user_id}` {username}\n"
            "🌐 المنصة: {platform}\n"
            "🔗 الرابط: {url}\n\n"
            "📦 الطريقة: {method}\n"
            "🎞️ الملفات: {files} • الحجم: {size} MB"
        ),
        "en": (
            "✅ *Downloaded - {kind}*\n\n"
            "👤 User: `{user_id}` {username}\n"
            "🌐 Platform: {platform}\n"
            "🔗 URL: {url}\n\n"
            "📦 Method: {method}\n"
            "🎞️ Files: {files} • Size: {size} MB"
        ),
    },
    "btn_report_problem": {"ar": "🚨 أبلغ عن المشكلة", "en": "🚨 Report the problem"},
    "btn_seen": {"ar": "✅ شفتها", "en": "✅ Seen"},
    "report_ask": {
        "ar": "✍️ اكتب المشكلة اللي صارت وياك هسه، وراح ارسلها للفريق مباشرة.",
        "en": "✍️ Write the problem you're facing now, and I'll send it straight to the team.",
    },
    "report_sent": {
        "ar": "✅ توصلت شكواك، شكراً الك. راح نراجعها بأقرب وقت 🙏",
        "en": "✅ Your report was received, thank you. We'll review it soon 🙏",
    },
    "user_report": {
        "ar": (
            "🚨 *بلاغ مشكلة من مستخدم*\n\n"
            "👤 المستخدم: `{user_id}` {username}\n"
            "🌐 السياق: {platform} — {url}\n"
            "❗️ الخطأ الأصلي: `{error}`\n\n"
            "💬 *رسالة المستخدم:*\n{message}"
        ),
        "en": (
            "🚨 *User problem report*\n\n"
            "👤 User: `{user_id}` {username}\n"
            "🌐 Context: {platform} — {url}\n"
            "❗️ Original error: `{error}`\n\n"
            "💬 *User's message:*\n{message}"
        ),
    },
    "size_limit_active": {
        "ar": (
            "⏳ وصلت لحد تحميل {big_mb} ميكا، لإجراء تحميل كبير مرة أخرى حاول بعد {hours} ساعة.\n"
            "لكن يمكنك الاستمتاع بتحميل مقاطع صغيرة (أقل من {small_mb} ميكا) لحين انتهاء فترة اللمت."
        ),
        "en": (
            "⏳ You've reached the {big_mb} MB download limit — try a large download again in {hours} hours.\n"
            "But you can still enjoy downloading smaller clips (under {small_mb} MB) until the limit period ends."
        ),
    },
    "direct_link_prompt": {
        "ar": (
            "📦 الملف أكبر من {max_size} ميكا، الحد المسموح رفعه بتليگرام.\n"
            "اضغط الزر تحت 👇 حتى يفتح الفيديو بمتصفحك، وبعدها اضغط ضغطة مطولة "
            "على الفيديو نفسه وراح يطلعلك خيار حفظ/تحميل الفيديو لجهازك."
        ),
        "en": (
            "📦 The file is larger than {max_size} MB, the limit Telegram allows uploading.\n"
            "Tap the button below 👇 to open the video in your browser, then long-press "
            "on the video itself and a save/download option will appear."
        ),
    },
    "btn_direct_download": {
        "ar": "📥 حمل من المتصفح",
        "en": "📥 Download from browser",
    },
    "free_failed_offer": {
        "ar": (
            "❌ فشل التحميل المجاني.\n"
            "يمكنك التحميل بطريقة أخرى مدفوعة 👇\n\n"
            "🎁 عندك {free_left} من {free_limit} محاولات مجانية هذا الأسبوع\n"
            "💎 رصيدك المدفوع: {paid_balance}\n\n"
            "راح تُستهلك من المجانية أولاً، وبعدها من رصيدك المدفوع.\n"
            "ما ينخصم شي إلا بعد ما يوصلك الفيديو ✅"
        ),
        "en": (
            "❌ The free download failed.\n"
            "You can download another way (paid) 👇\n\n"
            "🎁 You have {free_left} of {free_limit} free attempts this week\n"
            "💎 Your paid balance: {paid_balance}\n\n"
            "Free attempts are used first, then your paid balance.\n"
            "Nothing is deducted until the video is delivered ✅"
        ),
    },
    "free_failed_no_credit": {
        "ar": (
            "❌ فشل التحميل المجاني.\n"
            "يمكنك التحميل بطريقة أخرى مدفوعة 👇\n\n"
            "🎁 عندك 0 من {free_limit} محاولات مجانية هذا الأسبوع\n"
            "💎 رصيدك المدفوع: 0\n\n"
            "اشترِ تحميلات بالنجوم ⭐ وراح ينزل هذا الفيديو تلقائياً بعد الدفع."
        ),
        "en": (
            "❌ The free download failed.\n"
            "You can download another way (paid) 👇\n\n"
            "🎁 You have 0 of {free_limit} free attempts this week\n"
            "💎 Your paid balance: 0\n\n"
            "Buy downloads with Stars ⭐ and this video will download automatically after payment."
        ),
    },
    # --- Alipay ---
    "alipay_start": {
        "ar": "🔗 رابط Alipay، جاري البدء...",
        "en": "🔗 Alipay link detected, starting...",
    },
    "alipay_slow_wait": {
        "ar": (
            "⏳ الرابط يحتاج وقت اطول من المعتاد شوي.\n"
            "لا تعيد إرسال الرابط خل البوت يكمل المعالجة واذا نجحت العملية رح يرسل المقطع تلقائياً 💃."
        ),
        "en": (
            "⏳ This link is taking a little longer than usual.\n"
            "Please don't resend it, let the bot finish processing and it will send the video automatically if it succeeds 💃."
        ),
    },
    "alipay_extracting": {
        "ar": "🔍 جاري استخراج الفيديو من Alipay...",
        "en": "🔍 Extracting the video from Alipay...",
    },
    "downloading_alipay": {
        "ar": "⬇️ جاري تحميل الفيديو...",
        "en": "⬇️ Downloading the video...",
    },
    "alipay_invalid_link": {
        "ar": "رابط Alipay غير صالح او ما گدرت اقرأ الفيديو منه ❌\nتأكد انك نسخت رابط المشاركة كامل وجرب مرة ثانية.",
        "en": "This Alipay link is invalid or the video couldn't be read from it ❌\nMake sure you copied the full share link and try again.",
    },
    "alipay_unavailable": {
        "ar": "هذا الفيديو غير متوفر على Alipay (ممكن انحذف او الرابط انتهت صلاحيته) ❌",
        "en": "This video is not available on Alipay (it may have been removed or the link expired) ❌",
    },
    "alipay_api_error": {
        "ar": "صار خطأ بالاتصال بـ Alipay ❌\nجرب مرة ثانية، وإذا استمرت المشكلة اضغط الزر تحت للإبلاغ.",
        "en": "There was an error talking to Alipay ❌\nTry again, and if it keeps happening tap the button below to report it.",
    },
    "alipay_download_failed": {
        "ar": "فشل تحميل فيديو Alipay ❌\nجرب مرة ثانية، وإذا استمرت المشكلة اضغط الزر تحت للإبلاغ.",
        "en": "Failed to download the Alipay video ❌\nTry again, and if it keeps happening tap the button below to report it.",
    },
}


# نسخ قديمة معروفة لرسائل تغير نصها بتحديث. اذا نص الرسالة المخزن بالقاعدة يطابق حرفياً واحدة منها
# (يعني الأدمن ما عدلها) نستبدله تلقائياً بالجديد عند التشغيل. اذا الأدمن عدلها بيده ما نلمسها أبداً.
LEGACY_MESSAGES = {
    "fallback_confirm": {
        "ar": [
            "🔀 *المحاولة البديلة*\n\nهذي الطريقة تشتغل 100%، بس راح تصير مدفوعة مستقبلاً.\nعندك حالياً {remaining} من {limit} محاولة مجانية متبقية هذا الأسبوع.\n\nتريد تستخدمها؟",
        ],
        "en": [
            "🔀 *Alternative Method*\n\nThis method works 100%, but it will become paid in the future.\nYou currently have {remaining} of {limit} free attempts left this week.\n\nDo you want to use it?",
        ],
    },
    "download_error": {
        "ar": ["صار خطأ بالتحميل ❌\n{error}"],
        "en": ["A download error occurred ❌\n{error}"],
    },
    "post_info_error": {
        "ar": ["صار خطأ بجلب معلومات المنشور ❌\n{error}"],
        "en": ["Failed to fetch post info ❌\n{error}"],
    },
    "quality_fetch_error": {
        "ar": ["ما گدرت اجيب معلومات الرابط ❌\n{error}"],
        "en": ["Couldn't fetch link info ❌\n{error}"],
    },
    "fallback_failed": {
        "ar": ["❌ فشلت المحاولة البديلة بعد.\n{error}"],
        "en": ["❌ The alternative method also failed.\n{error}"],
    },
    "welcome": {
        "ar": ['هلا والف هلا بيك 👋\n\nارسلي رابط فيديو من X ( تويتر )، دويين ( التيك توك الصيني )، ويشات ( WeChat )، RedNote ( شياوخونغشو )، او Bilibili وراح أنزلك المحتوى.\n\n💠 روابط X، RedNote، وBilibili: راح تطلع الك خيارات جودة (مع الحجم) تختار منها.\n💠 روابط دويين وويشات: يتنزل تلقائياً بأعلى جودة متوفرة (فيديو او صور).\n\n📊 ارسل /stats حتى تشوف إحصائياتك وتتحكم بإعداداتك الشخصية (معلومات المنشور، التحقق من الرابط، المعاينة السريعة).'],
        "en": ["Hey there 👋\n\nSend me a video link from X (Twitter), Douyin (Chinese TikTok), WeChat Channels, RedNote (Xiaohongshu), or Bilibili and I'll download it for you.\n\n💠 X, RedNote, and Bilibili links: you'll get quality options (with size) to choose from.\n💠 Douyin and WeChat links: downloaded automatically at the best available quality (video or photos).\n\n📊 Send /stats to see your stats and control your personal settings (post info, link verification, quick preview)."],
    },
    "help": {
        "ar": ['📖 *الأوامر المتوفرة*\n\n/start — رسالة الترحيب وشرح المنصات المدعومة\n/stats — إحصائياتك الشخصية + رصيدك + إعداداتك\n/buy — شراء تحميلات بالنجوم ⭐\n/help — هذي الرسالة\n\n📎 *شلون تستخدم البوت*\nبس ارسل رابط من X، دويين، ويشات، RedNote، او Bilibili — تقدر ترسل عدة روابط بنفس الرسالة وراح انزلهن وحدة وحدة بالترتيب.\n\n▪️ روابط X، RedNote، وBilibili: تطلع الك خيارات جودة مع الحجم تختار منها.\n▪️ روابط دويين وويشات: تتنزل تلقائياً بأعلى جودة متوفرة.\n▪️ اي فيديو تكدر تحمل الصوت بس منه (MP3) بزر منفصل.'],
        "en": ["📖 *Available commands*\n\n/start — Welcome message and supported platforms\n/stats — Your personal stats + balance + settings\n/buy — Buy downloads with Stars ⭐\n/help — This message\n\n📎 *How to use the bot*\nJust send a link from X, Douyin, WeChat, RedNote, or Bilibili — you can send several links in one message and I'll download them one by one in order.\n\n▪️ X, RedNote and Bilibili links: you get quality options with sizes to choose from.\n▪️ Douyin and WeChat links: downloaded automatically in the best available quality.\n▪️ For any video you can download the audio only (MP3) with a separate button."],
    },
    "unsupported_link": {
        "ar": ['بس روابط X، دويين، ويشات، RedNote، او Bilibili مدعومة حالياً 🙏'],
        "en": ['Only X, Douyin, WeChat, RedNote, or Bilibili links are supported right now 🙏'],
    },
    "alipay_slow_wait": {
        "ar": ["⏳ الرابط يحتاج وقت أطول من المعتاد شوي.\n\nلا تعيد إرسال الرابط؛ خلّ البوت يكمل المعالجة، وإذا نجحت العملية راح يرسل المقطع تلقائياً."],
        "en": ["⏳ This link is taking a little longer than usual.\n\nPlease don't resend it. Let the bot finish processing, and it will send the video automatically if successful."],
    },
}


def _migrate_legacy_messages() -> int:
    """يستبدل النصوص القديمة غير المعدلة بالجديدة. يرجع عدد الرسائل اللي تحدثت."""
    updated = 0
    for key, langs in LEGACY_MESSAGES.items():
        for lang, old_texts in langs.items():
            new_text = DEFAULT_MESSAGES.get(key, {}).get(lang)
            if not new_text:
                continue
            res = _db.messages.update_one(
                {"key": f"{key}_{lang}", "text": {"$in": old_texts}},
                {"$set": {"text": new_text}},
            )
            updated += res.modified_count
    return updated


def _create_extra_indexes():
    """فهارس تسرّع الاستعلامات وتمنع تكرار السجلات (upsert متزامن). كل فهرس لحاله: لو فشل فهرس
    unique (غالباً بسبب سجلات مكررة قديمة) نسجل تحذير ونكمل بدل ما نوقف تشغيل البوت."""
    specs = [
        ("settings", [("key", ASCENDING)], {"unique": True}),
        ("fallback_usage", [("user_id", ASCENDING), ("platform", ASCENDING), ("week", ASCENDING)], {"unique": True}),
        ("failure_tracking", [("platform", ASCENDING)], {"unique": True}),
        ("size_limit_hits", [("user_id", ASCENDING)], {"unique": True}),
        ("size_limit_bypass", [("user_id", ASCENDING)], {"unique": True}),
        ("x_link_bypass", [("user_id", ASCENDING)], {"unique": True}),
        ("links", [("user_id", ASCENDING)], {}),
    ]
    for coll_name, keys, options in specs:
        try:
            _db[coll_name].create_index(keys, **options)
        except Exception as e:
            logger.warning(
                "index on %s %s failed (%s) - for unique indexes this usually means duplicate "
                "documents exist; clean them up and restart", coll_name, [k for k, _ in keys], e
            )


def _ensure_ttl_index(coll, field: str, days: int):
    """يضمن فهرس TTL على حقل التاريخ: MongoDB يمسح السجلات الأقدم من `days` يوم تلقائياً.
    days <= 0 = بدون TTL (نحتفظ بكل شي، ونبقي فهرس عادي على الحقل).
    الفهرس العادي القديم (created_at_1) يتمسح اولاً لأن نفس الحقل ما ينفع له فهرسين بخيارات مختلفة."""
    plain_name = f"{field}_1"
    ttl_name = f"{field}_ttl"
    existing = {ix["name"]: ix for ix in coll.list_indexes()}
    if days <= 0:
        if ttl_name in existing:
            coll.drop_index(ttl_name)
        if plain_name not in existing:
            coll.create_index([(field, ASCENDING)], name=plain_name)
        return
    seconds = days * 86400
    current = existing.get(ttl_name)
    if current and current.get("expireAfterSeconds") == seconds:
        return
    if current:
        coll.drop_index(ttl_name)  # المدة تغيّرت: نعيد إنشاءه
    legacy = existing.get(plain_name)
    if legacy is not None and "expireAfterSeconds" not in legacy:
        coll.drop_index(plain_name)
    coll.create_index([(field, ASCENDING)], name=ttl_name, expireAfterSeconds=seconds)
    logger.info("TTL index on %s.%s = %s days", coll.name, field, days)


def _cleanup_old_fallback_usage(keep_weeks: int = 8):
    """عدّاد المحاولة البديلة الاسبوعي ينتهي معناه بنهاية الاسبوع، بس السجلات القديمة كانت تتراكم للأبد."""
    cutoff = datetime.now(timezone.utc) - timedelta(weeks=keep_weeks)
    iso = cutoff.isocalendar()
    cutoff_key = f"{iso[0]}-W{iso[1]:02d}"
    result = _db.fallback_usage.delete_many({"week": {"$lt": cutoff_key}})
    if getattr(result, "deleted_count", 0):
        logger.info("deleted %s old fallback_usage records", result.deleted_count)


def init():
    """تهيئة الاتصال بقاعدة البيانات، تُستدعى مرة وحدة عند تشغيل البوت."""
    global _client, _db
    if not config.MONGO_URI:
        logger.warning("MONGO_URI مو محدد - ميزات القاعدة (رسائل قابلة للتعديل، إحصائيات...) متوقفة")
        return

    client = MongoClient(config.MONGO_URI, serverSelectionTimeoutMS=8000)

    # نتأكد الاتصال شغال *قبل* ما نعيّن المتغيرات العامة. (قبل كان _db ينعيّن اولاً، فلو فشل
    # الـ ping يبقى is_connected() = True والبوت يعلّق 8 ثواني بكل استدعاء بدل ما يرجع للرسائل الافتراضية.)
    client.admin.command("ping")
    _client = client
    _db = client[config.MONGO_DB_NAME]

    try:
        _db.messages.create_index("key", unique=True)
        _db.users.create_index("user_id", unique=True)
        _db.banned_users.create_index("user_id", unique=True)
        _db.disabled_platforms.create_index("platform", unique=True)
        _db.stickers.create_index("key", unique=True)

        # نزرع الرسائل الافتراضية اذا مو موجودة (نسخة لكل لغة تحت مفتاح key_lang)
        for key, versions in DEFAULT_MESSAGES.items():
            for lang, text in versions.items():
                doc_key = f"{key}_{lang}"
                _db.messages.update_one(
                    {"key": doc_key}, {"$setOnInsert": {"key": doc_key, "text": text}}, upsert=True
                )
    except Exception:
        # تهيئة ناقصة: نعتبر القاعدة غير متصلة بدل ما نكمل بحالة نص-نص
        _client = None
        _db = None
        raise

    # فهارس اضافية + TTL لسجل الروابط + تنظيف اسابيع قديمة: كلها غير حرجة (فشلها ما يوقف البوت)
    _create_extra_indexes()
    try:
        _ensure_ttl_index(_db.links, "created_at", config.LINKS_RETENTION_DAYS)
    except Exception:
        logger.exception("links TTL index setup failed")
    try:
        _cleanup_old_fallback_usage()
    except Exception:
        logger.exception("fallback_usage cleanup failed")

    try:
        n = _migrate_legacy_messages()
        if n:
            logger.info("🔄 تم ترحيل %s رسالة قديمة للنسخة الجديدة", n)
    except Exception:
        logger.exception("legacy message migration failed")

    try:
        from . import wallet
        wallet.init_indexes()
    except Exception:
        logger.exception("failed to init wallet indexes")

    cache_clear()
    logger.info("✅ اتصال MongoDB جاهز")


def is_connected() -> bool:
    return _db is not None


# ---------- الرسائل ----------

def _stored_message_text(doc_key: str) -> str | None:
    """نص الرسالة المخزن بالقاعدة (او None لو ماكو) - مع كاش."""
    def load():
        doc = _db.messages.find_one({"key": doc_key}, {"text": 1})
        return doc["text"] if doc and doc.get("text") else None
    return _cached(("msg", doc_key), load)


def get_message(key: str, lang: str = "ar", **kwargs) -> str:
    """يجيب رسالة من القاعدة بلغة معينة (او الافتراضية اذا القاعدة غير متصلة) ويعبي المتغيرات.
    lang: 'ar' او 'en'. اذا اللغة غير مدعومة لهذا المفتاح، يرجع بالعربي كافتراضي."""
    if lang not in ("ar", "en"):
        lang = "ar"

    versions = DEFAULT_MESSAGES.get(key, {})
    text = versions.get(lang) or versions.get("ar", "")

    if is_connected():
        stored = _stored_message_text(f"{key}_{lang}")
        if stored:
            text = stored
        elif lang != "ar":
            # اذا مو موجودة نسخة بهذي اللغة بالقاعدة، نرجع للعربي كافتراضي
            stored_ar = _stored_message_text(f"{key}_ar")
            if stored_ar:
                text = stored_ar

    try:
        return text.format(**kwargs) if kwargs else text
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        # نص معدّل من الأدمن فيه قوس { او } ناقص/غلط (ValueError) او متغير مو موجود: بدل ما ينهار
        # المعالج، نجرب النص الافتراضي، واذا بعد ما ينفع نرجع النص كما هو.
        logger.warning("message %s_%s has an invalid format string - using the default text", key, lang)
        default = versions.get(lang) or versions.get("ar", "")
        if default and default != text:
            try:
                return default.format(**kwargs) if kwargs else default
            except (KeyError, IndexError, ValueError, AttributeError, TypeError):
                pass
        return text


def set_message(key: str, text: str, lang: str = "ar") -> bool:
    if not is_connected():
        return False
    if lang not in ("ar", "en"):
        lang = "ar"
    _db.messages.update_one({"key": f"{key}_{lang}"}, {"$set": {"text": text}}, upsert=True)
    _cache_drop(("msg", f"{key}_{lang}"))
    return True


def all_message_keys() -> list[str]:
    return list(DEFAULT_MESSAGES.keys())


# ---------- الستيكرات (رفع/خطأ لكل منصة) ----------

STICKER_KEYS = ["upload_x", "error_x", "upload_douyin", "error_douyin"]


def get_sticker(key: str) -> str | None:
    """يرجع file_id للستيكر المحدد، او None اذا مو محدد."""
    if not is_connected():
        return None
    def load():
        doc = _db.stickers.find_one({"key": key})
        return doc.get("file_id") if doc else None
    return _cached(("stk", key), load)


def set_sticker(key: str, file_id: str) -> bool:
    if not is_connected():
        return False
    _db.stickers.update_one({"key": key}, {"$set": {"file_id": file_id}}, upsert=True)
    _cache_drop(("stk", key))
    return True


def remove_sticker(key: str) -> bool:
    if not is_connected():
        return False
    _db.stickers.delete_one({"key": key})
    _cache_drop(("stk", key))
    return True


# ---------- إعدادات عامة (مفاتيح/قيم بسيطة) ----------

def get_setting(key: str, default=False):
    if not is_connected():
        return default
    def load():
        doc = _db.settings.find_one({"key": key})
        return doc["value"] if doc and "value" in doc else _ABSENT
    value = _cached(("set", key), load)
    if value is _ABSENT:
        return default
    # قوائم/قواميس (مثل باقات الشراء): نرجع نسخة حتى تعديل المستدعي ما يخرّب الكاش
    return copy.deepcopy(value) if isinstance(value, (list, dict)) else value


def set_setting(key: str, value):
    if not is_connected():
        return False
    _db.settings.update_one({"key": key}, {"$set": {"value": value}}, upsert=True)
    _cache_drop(("set", key))
    return True


# ---------- تتبع الفشل المتكرر (لتنبيه الأدمن) ----------

def record_failure(platform: str) -> int:
    """يسجل فشل جديد لمنصة، يرجع عدد الفشل المتتالي الحالي."""
    if not is_connected():
        return 0
    _failures_zero.discard(platform)
    doc = _db.failure_tracking.find_one_and_update(
        {"platform": platform},
        {"$inc": {"consecutive_failures": 1}},
        upsert=True,
        return_document=True,
    )
    return doc.get("consecutive_failures", 1) if doc else 1


def reset_failures(platform: str):
    if not is_connected():
        return
    if platform in _failures_zero:
        return  # العداد صفر اصلاً: ما نكتب بالقاعدة بكل تحميل ناجح
    _db.failure_tracking.update_one(
        {"platform": platform}, {"$set": {"consecutive_failures": 0}}, upsert=True
    )
    _failures_zero.add(platform)


# ---------- المستخدمين ----------

def upsert_user(user_id: int, username: str, full_name: str) -> bool:
    """يسجل المستخدم اذا جديد، يرجع True اذا كان جديد فعلاً."""
    if not is_connected():
        return False
    # شفناه قبل وبنفس اليوزر/الاسم: ما نحتاج نكتب بالقاعدة (كانت تنكتب مع كل رسالة)
    if _known_users.get(user_id) == (username, full_name):
        return False
    # $set لليوزر/الاسم حتى يتحدّثون لو تغيّروا (قبل كانوا ينحفظون مرة وحدة بالإنشاء فقط)
    result = _db.users.update_one(
        {"user_id": user_id},
        {
            "$set": {"username": username, "full_name": full_name},
            "$setOnInsert": {"user_id": user_id, "joined_at": datetime.now(timezone.utc)},
        },
        upsert=True,
    )
    if len(_known_users) >= 50000:
        _known_users.clear()
    _known_users[user_id] = (username, full_name)
    return result.upserted_id is not None


def count_users() -> int:
    if not is_connected():
        return 0
    return _db.users.count_documents({})


def get_user_info(user_id: int) -> dict | None:
    if not is_connected():
        return None
    return _db.users.find_one({"user_id": user_id})


def get_user_link_stats(user_id: int) -> dict:
    """يرجع عدد الروابط اللي أرسلها مستخدم معين، مقسّمة حسب المنصة."""
    if not is_connected():
        return {"total": 0, "by_platform": {}}
    pipeline = [
        {"$match": {"user_id": user_id}},
        {"$group": {"_id": "$platform", "count": {"$sum": 1}}},
    ]
    by_platform = {doc["_id"]: doc["count"] for doc in _db.links.aggregate(pipeline)}
    return {"total": sum(by_platform.values()), "by_platform": by_platform}


def get_top_users(limit: int = 10) -> list[dict]:
    """يرجع أكثر المستخدمين نشاطاً (أعلى عدد روابط)، كل وحدة فيها user_id, username, count."""
    if not is_connected():
        return []
    pipeline = [
        {"$group": {"_id": {"user_id": "$user_id", "username": "$username"}, "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": limit},
    ]
    results = []
    for doc in _db.links.aggregate(pipeline):
        results.append({
            "user_id": doc["_id"]["user_id"],
            "username": doc["_id"].get("username") or "",
            "count": doc["count"],
        })
    return results


# ---------- تفضيلات شخصية للمستخدم ----------

def get_user_pref(user_id: int, key: str, default=None):
    """يرجع تفضيل شخصي للمستخدم (مثل show_post_info, verify_link). None يعني ما حدده - يستخدم الافتراضي العام."""
    if not is_connected():
        return default
    def load():
        info = _db.users.find_one({"user_id": user_id}, {f"prefs.{key}": 1})
        if not info or "prefs" not in info or key not in info["prefs"]:
            return _ABSENT
        return info["prefs"][key]
    value = _cached(("pref", user_id, key), load)
    return default if value is _ABSENT else value


def set_user_pref(user_id: int, key: str, value):
    if not is_connected():
        return False
    _db.users.update_one({"user_id": user_id}, {"$set": {f"prefs.{key}": value}}, upsert=True)
    _cache_drop(("pref", user_id, key))
    return True


def get_user_language(user_id: int) -> str | None:
    """يرجع لغة المستخدم المحفوظة ('ar' او 'en')، او None اذا ما اختار لغة بعد."""
    return get_user_pref(user_id, "language", None)


def set_user_language(user_id: int, lang: str):
    if lang not in ("ar", "en"):
        lang = "ar"
    set_user_pref(user_id, "language", lang)


# ---------- الحظر ----------

def ban_user(user_id: int):
    if not is_connected():
        return
    _db.banned_users.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "banned_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    _cache_drop(("ban", user_id))


def unban_user(user_id: int):
    if not is_connected():
        return
    _db.banned_users.delete_one({"user_id": user_id})
    _cache_drop(("ban", user_id))


def is_banned(user_id: int) -> bool:
    if not is_connected():
        return False
    return _cached(("ban", user_id), lambda: _db.banned_users.find_one({"user_id": user_id}) is not None)


# ---------- لمت حجم الملفات (تقليل البندويث بعد تحميل ملف كبير) ----------

def set_size_limit_hit(user_id: int, hit_at=None):
    """يسجل إن المستخدم حمّل ملف كبير الآن - يبدأ عده فترة اللمت من هذي اللحظة."""
    if not is_connected():
        return
    _db.size_limit_hits.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "hit_at": hit_at or datetime.now(timezone.utc)}},
        upsert=True,
    )


def get_size_limit_hit(user_id: int):
    """يرجع وقت آخر تحميل كبير سببه دخول اللمت، او None لو ماكو لمت فعال."""
    if not is_connected():
        return None
    doc = _db.size_limit_hits.find_one({"user_id": user_id})
    return doc["hit_at"] if doc else None


def clear_size_limit_hit(user_id: int):
    if not is_connected():
        return
    _db.size_limit_hits.delete_one({"user_id": user_id})


def cleanup_expired_size_limits(older_than_hours: int):
    """يحذف سجلات اللمت المنتهية (أقدم من مدة اللمت + هامش) حتى المجموعة تبقى صغيرة دائماً."""
    if not is_connected():
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    _db.size_limit_hits.delete_many({"hit_at": {"$lt": cutoff}})


def add_size_limit_bypass(user_id: int):
    """قائمة إعفاء يدوية من الأدمن (منفصلة عن إعفاء المشتركين المدفوعين التلقائي)."""
    if not is_connected():
        return
    _db.size_limit_bypass.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "added_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    _cache_drop(("slb", user_id))


def remove_size_limit_bypass(user_id: int):
    if not is_connected():
        return
    _db.size_limit_bypass.delete_one({"user_id": user_id})
    _cache_drop(("slb", user_id))


def is_size_limit_bypassed(user_id: int) -> bool:
    if not is_connected():
        return False
    return _cached(("slb", user_id), lambda: _db.size_limit_bypass.find_one({"user_id": user_id}) is not None)


def list_size_limit_bypass(limit: int = 50) -> list[int]:
    if not is_connected():
        return []
    return [d["user_id"] for d in _db.size_limit_bypass.find().sort("added_at", -1).limit(limit)]


# ---------- إعفاء يدوي من حد الرابط المباشر لـ X (منفصل عن باقي الإعفاءات عمداً) ----------

def add_x_bypass(user_id: int):
    """قائمة إعفاء يدوية خاصة بحد الرابط المباشر لمنصة X - منفصلة عن قائمة لمت حجم
    الملفات العامة، حتى إعفاء صديق من حد X ما يعفيه تلقائياً من أنظمة أخرى."""
    if not is_connected():
        return
    _db.x_link_bypass.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "added_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    _cache_drop(("xb", user_id))


def remove_x_bypass(user_id: int):
    if not is_connected():
        return
    _db.x_link_bypass.delete_one({"user_id": user_id})
    _cache_drop(("xb", user_id))


def is_x_bypassed(user_id: int) -> bool:
    if not is_connected():
        return False
    return _cached(("xb", user_id), lambda: _db.x_link_bypass.find_one({"user_id": user_id}) is not None)


def list_x_bypass(limit: int = 50) -> list[int]:
    if not is_connected():
        return []
    return [d["user_id"] for d in _db.x_link_bypass.find().sort("added_at", -1).limit(limit)]


# ---------- توقيف منصة ----------

def disable_platform(platform: str):
    if not is_connected():
        return
    _db.disabled_platforms.update_one(
        {"platform": platform}, {"$set": {"platform": platform}}, upsert=True
    )
    _cache_drop(("pdis", platform))


def enable_platform(platform: str):
    if not is_connected():
        return
    _db.disabled_platforms.delete_one({"platform": platform})
    _cache_drop(("pdis", platform))


def is_platform_disabled(platform: str) -> bool:
    if not is_connected():
        return False
    return _cached(("pdis", platform), lambda: _db.disabled_platforms.find_one({"platform": platform}) is not None)


# ---------- استهلاك المحاولة البديلة الأسبوعي (عبر TikHub) ----------

def _current_week_key() -> str:
    """مفتاح الأسبوع الحالي بصيغة ISO (سنة-رقم أسبوع)، يستخدم لتصفير العداد تلقائياً كل أسبوع."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    iso = now.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def get_fallback_usage(user_id: int, platform: str = "douyin") -> int:
    """يرجع عدد مرات استخدام المحاولة البديلة لهذا المستخدم بالأسبوع الحالي، لمنصة معينة."""
    if not is_connected():
        return 0
    week_key = _current_week_key()
    doc = _db.fallback_usage.find_one({"user_id": user_id, "platform": platform, "week": week_key})
    return doc.get("count", 0) if doc else 0


def increment_fallback_usage(user_id: int, platform: str = "douyin") -> int:
    """يزيد عداد استخدام المحاولة البديلة لهذا المستخدم بالأسبوع الحالي لمنصة معينة، يرجع العدد الجديد."""
    if not is_connected():
        return 0
    week_key = _current_week_key()
    doc = _db.fallback_usage.find_one_and_update(
        {"user_id": user_id, "platform": platform, "week": week_key},
        {"$inc": {"count": 1}},
        upsert=True,
        return_document=True,
    )
    return doc.get("count", 1) if doc else 1


# أسماء قديمة متوافقة - تبقى تشتغل بدون تغيير باقي الكود (تستخدم دويين تلقائياً)
def get_douyin_fallback_usage(user_id: int) -> int:
    return get_fallback_usage(user_id, "douyin")


def increment_douyin_fallback_usage(user_id: int) -> int:
    return increment_fallback_usage(user_id, "douyin")


# ---------- سجل الروابط ----------

def log_link(user_id: int, username: str, platform: str, url: str):
    """يسجل رابط أرسله مستخدم. روابط الأدمن (ADMIN_CHAT_ID) ما تنسجل - يُتحقق منها قبل الاستدعاء."""
    if not is_connected():
        return
    _db.links.insert_one({
        "user_id": user_id,
        "username": username,
        "platform": platform,
        "url": url,
        "created_at": datetime.now(timezone.utc),
    })


def export_money_data() -> dict:
    """المدفوعات والأرصدة (للنسخ الاحتياطي: Atlas المجاني ما يسوي backup)."""
    if not is_connected():
        return {"transactions": [], "wallets": []}
    return {
        "transactions": list(_db.transactions.find({}, {"_id": 0})),
        "wallets": list(_db.wallets.find({}, {"_id": 0})),
    }


def export_links_text(limit: int = 2000) -> str:
    """يبني نص فيه كل الروابط المسجلة، جاهز يرسل كملف."""
    if not is_connected():
        return ""
    docs = _db.links.find().sort("created_at", -1).limit(limit)
    lines = []
    for d in docs:
        ts = d["created_at"].strftime("%Y-%m-%d %H:%M")
        uname = f"@{d['username']}" if d.get("username") else str(d["user_id"])
        lines.append(f"[{ts}] {uname} ({d['platform']}): {d['url']}")
    return "\n".join(reversed(lines))


def count_links() -> int:
    if not is_connected():
        return 0
    return _db.links.count_documents({})


# ---------- إحصائيات ----------

def get_stats() -> dict:
    return {
        "users": count_users(),
        "links": count_links(),
        "banned": _db.banned_users.count_documents({}) if is_connected() else 0,
    }


def get_storage_stats() -> dict | None:
    """يجيب حجم استهلاك MongoDB الفعلي من القاعدة نفسها (بالميكابايت)، من اصل 512 ميكا بالخطة المجانية."""
    if not is_connected():
        return None
    try:
        stats = _db.command("dbStats")
        used_mb = stats.get("dataSize", 0) / (1024 * 1024)
        storage_mb = stats.get("storageSize", 0) / (1024 * 1024)
        index_mb = stats.get("indexSize", 0) / (1024 * 1024)
        total_mb = storage_mb + index_mb
        return {
            "data_mb": round(used_mb, 2),
            "total_mb": round(total_mb, 2),
            "free_tier_limit_mb": 512,
            "percent_used": round((total_mb / 512) * 100, 1),
        }
    except Exception:
        logger.exception("failed to fetch MongoDB storage stats")
        return None
