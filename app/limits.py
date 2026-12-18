"""حد حجم الملف المشترك بين كل وحدات التحميل (yt-dlp, TikHub, ويشات, Alipay).

الفكرة: بدل ما ننتظر الملف كله ينزل على قرص السيرفر (ممكن ميكات كثيرة) وبعدين نرفضه، نوقف
التحميل بدري أول ما نعرف الحجم (Content-Length) او أول ما يتجاوز الحد فعلاً اثناء النزول،
وننظف الملف الجزئي. الحد نفسه قابل للتعديل من /admin (bot.py يمرره عبر set_provider).
"""
import os
import logging

from . import config

logger = logging.getLogger("limits")


class FileTooLargeError(Exception):
    """الملف اكبر من الحد المسموح. ما نعتبره فشل تحميل (ما يتعاد ولا يتبلغ عنه)، بس نعرض رسالة 'الملف كبير'."""

    def __init__(self, size_bytes: int | None = None, limit_bytes: int | None = None):
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes
        super().__init__(f"file is larger than the limit (size={size_bytes}, limit={limit_bytes})")


_provider = None


def set_provider(fn):
    """bot.py يمرر دالة ترجع الحد الحالي بالبايت (قيمة /admin الحالية)."""
    global _provider
    _provider = fn


def get_max_bytes() -> int:
    if _provider is not None:
        try:
            value = int(_provider())
            if value > 0:
                return value
        except Exception:
            logger.exception("size limit provider failed - using the default")
    return int(config.MAX_FILE_SIZE_BYTES)


def remove_quietly(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def stream_to_file(resp, dest: str, chunk_size: int = 1024 * 256, limit: int | None = None) -> int:
    """يكتب جسم رد requests (stream=True) لملف مع فحص الحجم. يرجع عدد البايتات المكتوبة.

    - لو Content-Length أكبر من الحد: يرفع FileTooLargeError قبل ما يكتب شي.
    - لو تجاوز الحد اثناء الكتابة: يوقف.
    - عند أي خطأ يمسح الملف الجزئي. (الملف الفاضي 0 بايت يرجع 0 والمستدعي يقرر.)"""
    limit = limit or get_max_bytes()
    try:
        declared = int(resp.headers.get("Content-Length") or 0)
    except (ValueError, TypeError):
        declared = 0
    if declared > limit:
        raise FileTooLargeError(declared, limit)

    written = 0
    try:
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=chunk_size):
                if not chunk:
                    continue
                written += len(chunk)
                if written > limit:
                    raise FileTooLargeError(written, limit)
                f.write(chunk)
    except BaseException:
        remove_quietly(dest)
        raise
    return written


def make_progress_hook(limit: int | None = None):
    """progress hook لـ yt-dlp: يجمع احجام كل الملفات اللي تنزل (فيديو + صوت منفصلين قبل الدمج)
    ويوقف التحميل بدري لو المجموع تجاوز الحد. للتقدير (total_bytes_estimate بـ HLS/DASH) نسمح
    بهامش 30% لأنه مو دقيق؛ الفحص النهائي بعد التحميل (bot._check_size_ok) هو الحاسم."""
    limit = limit or get_max_bytes()
    sizes: dict[str, int] = {}

    def hook(d: dict):
        if d.get("status") not in ("downloading", "finished"):
            return
        name = d.get("filename") or d.get("tmpfilename") or "?"
        exact = d.get("total_bytes") or 0
        estimate = d.get("total_bytes_estimate") or 0
        done = d.get("downloaded_bytes") or 0
        if exact or not estimate:
            size = max(exact, done)
        else:
            size = max(done, int(estimate / 1.3))
        sizes[name] = max(size, sizes.get(name, 0))
        total = sum(sizes.values())
        if total > limit:
            raise FileTooLargeError(total, limit)

    return hook
