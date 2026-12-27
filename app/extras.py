"""أدوات مساعدة: تتبع رسالة الرياكشن الأصلية، جواب واحد للزر، مهمة الصيانة الدورية، /health والنسخ الاحتياطي."""
import asyncio
import contextlib
import contextvars
import io
import json
import logging
import os
import shutil
import time
from collections import OrderedDict

from . import config, db, downloader, jobs

logger = logging.getLogger("extras")

# ---------- رسالة المستخدم الأصلية للرياكشن ----------
_target: contextvars.ContextVar = contextvars.ContextVar("reaction_target", default=(None, None))
_failed_links: "OrderedDict[tuple, set]" = OrderedDict()


def current_message():
    return _target.get()[0]


def set_target(message, url):
    _target.set((message, url))


@contextlib.contextmanager
def reaction_target(message, url):
    token = _target.set((message, url))
    try:
        yield
    finally:
        _target.reset(token)


def resolve_reaction(message, kind: str):
    """يرجع (الرسالة اللي ينحط عليها الرياكشن، النوع). رسالة فيها عدة روابط تبقى 'فشل' لين
    كل الروابط الفاشلة تنجح، بدل ما آخر رابط يغطي على اللي قبله."""
    original, url = _target.get()
    message = original or message
    if message is None or url is None or kind not in ("success", "failure"):
        return message, kind
    key = (message.chat_id, message.message_id)
    failed = _failed_links.setdefault(key, set())
    if kind == "failure":
        failed.add(url)
    else:
        failed.discard(url)
        if failed:
            kind = "failure"
    while len(_failed_links) > 500:
        _failed_links.popitem(last=False)
    return message, kind


# ---------- تليگرام يقبل جواب واحد لكل ضغطة زر ----------
class DeferredAnswer:
    """يغلف CallbackQuery: اول answer() هو اللي ينرسل (فيظهر التنبيه)، والباقي يتجاهل."""

    def __init__(self, query):
        self._query = query
        self.answered = False

    def __getattr__(self, name):
        return getattr(self._query, name)

    async def answer(self, *args, **kwargs):
        if self.answered:
            return None
        self.answered = True
        return await self._query.answer(*args, **kwargs)


# ---------- مهام خلفية ----------
_background: set = set()


def spawn(coro):
    """create_task مع الاحتفاظ بمرجع، حتى ما ينحذف الـ task قبل لا يخلص."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def prune(dicts, keep: int = 2000):
    """قواميس الطلبات المعلقة كانت تكبر للأبد: نخلي الأحدث فقط."""
    for d in dicts:
        for key in list(d)[: max(len(d) - keep, 0)]:
            d.pop(key, None)


async def send_backup(bot) -> int:
    """يرسل نسخة JSON من المدفوعات والأرصدة للأدمن. يرجع عدد سجلات المدفوعات."""
    data = await asyncio.to_thread(db.export_money_data)
    raw = json.dumps(data, ensure_ascii=False, default=str, indent=1).encode("utf-8")
    name = f"bot_backup_{time.strftime('%Y-%m-%d')}.json"
    await bot.send_document(
        config.ADMIN_CHAT_ID, io.BytesIO(raw), filename=name,
        caption=f"💾 نسخة احتياطية: {len(data['transactions'])} عملية، {len(data['wallets'])} محفظة",
    )
    return len(data["transactions"])


async def maintenance_tick(bot, pending_dicts):
    prune(pending_dicts)
    if not config.ADMIN_CHAT_ID:
        return
    if downloader.consume_cookie_alert():
        await bot.send_message(
            config.ADMIN_CHAT_ID,
            "🍪 X رفض الكوكيز (Could not authenticate you). البوت يكمل بدونها هسه، "
            "بس المحتوى اللي يحتاج تسجيل دخول راح يفشل. جدّد X_COOKIES_DATA بـ Render.",
        )
    days = config.BACKUP_INTERVAL_DAYS
    if days > 0 and db.is_connected():
        now = time.time()
        if now - float(db.get_setting("last_backup_ts", 0) or 0) >= days * 86400:
            data = await asyncio.to_thread(db.export_money_data)
            if data["transactions"] or data["wallets"]:
                await send_backup(bot)
            db.set_setting("last_backup_ts", now)


async def maintenance_loop(bot, pending_dicts, interval: int = 60):
    while True:
        await asyncio.sleep(interval)
        try:
            await maintenance_tick(bot, pending_dicts)
        except Exception:
            logger.exception("maintenance tick failed")


# ---------- /health ----------
def _read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _dir_mb(path: str) -> float:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, name))
    return total / 1048576


def health_report() -> str:
    used = _read_int("/sys/fs/cgroup/memory.current")
    limit = _read_int("/sys/fs/cgroup/memory.max")
    ram = "غير متاح"
    if used is not None:
        ram = f"{used / 1048576:.0f} ميكا" + (f" من {limit / 1048576:.0f}" if limit else "")
    disk = shutil.disk_usage(config.DOWNLOAD_DIR)
    try:
        from yt_dlp.version import __version__ as ytdlp
    except Exception:
        ytdlp = "?"
    return "\n".join([
        "🩺 حالة البوت",
        f"الرام: {ram}",
        f"القرص الفارغ: {disk.free / 1048576:.0f} ميكا",
        f"ملفات التحميل المؤقتة: {_dir_mb(config.DOWNLOAD_DIR):.1f} ميكا",
        f"ملفات Local Bot API: {_dir_mb('/srv/tg-api-data'):.1f} ميكا",
        f"طلبات شغالة/منتظرة: {sum(jobs._user_jobs.values())} (بالطابور: {jobs._waiting})",
        f"قاعدة البيانات: {'متصلة' if db.is_connected() else 'غير متصلة'}",
        f"yt-dlp: {ytdlp}",
        f"كوكيز X: {downloader.x_cookie_status()}",
    ])
