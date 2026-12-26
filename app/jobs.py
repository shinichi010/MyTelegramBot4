"""تنظيم الشغل لما البوت يعالج عدة تحديثات بنفس الوقت (concurrent_updates).

حدّين:
  1) user_job: طلبات *نفس المستخدم* تنفذ وحدة ورا وحدة. هذا يمنع استغلال الرصيد (ضغطتين بنفس
     الوقت برصيد واحد = تحميلين وخصم واحد): الفحص -> التحميل -> الخصم كلها داخل نفس القفل.
     وحد اقصى للطلبات المنتظرة حتى مستخدم واحد ما يملي البوت.
  2) download_slot: أقصى عدد تحميلات/رفع بنفس الوقت لكل البوت (الرام والقرص محدودين).

الدفع (pre_checkout) والرسائل العادية ما تمر من هنا، فتبقى ترد فوراً حتى لو التحميلات شغالة.
القفلين يقبلون إعادة الدخول من نفس المهمة (ContextVar) حتى ما يصير deadlock لو دالة نادت دالة.
ترتيب الأخذ دائماً: المستخدم اولاً ثم الـ slot.
"""
import asyncio
import contextlib
import contextvars

from . import config


class UserBusy(Exception):
    """المستخدم عنده اكثر من الحد من الطلبات الشغالة/المنتظرة."""


_user_locks: dict[int, asyncio.Lock] = {}
_user_jobs: dict[int, int] = {}
_slots: asyncio.Semaphore | None = None
_waiting = 0

_holding_user: contextvars.ContextVar = contextvars.ContextVar("holding_user", default=None)
_holding_slot: contextvars.ContextVar = contextvars.ContextVar("holding_slot", default=False)


def reset():
    """للاختبارات."""
    global _slots, _waiting
    _user_locks.clear()
    _user_jobs.clear()
    _slots = None
    _waiting = 0


@contextlib.asynccontextmanager
async def user_job(user_id: int, limit: int | None = None):
    """limit=None: ينتظر دوره دائماً (الأزرار، الدفع). limit=N: يرفع UserBusy لو عنده N طلب."""
    if _holding_user.get() == user_id:
        yield
        return
    count = _user_jobs.get(user_id, 0)
    if limit and count >= limit:
        raise UserBusy()
    lock = _user_locks.setdefault(user_id, asyncio.Lock())
    _user_jobs[user_id] = count + 1
    try:
        async with lock:
            token = _holding_user.set(user_id)
            try:
                yield
            finally:
                _holding_user.reset(token)
    finally:
        left = _user_jobs.get(user_id, 1) - 1
        if left > 0:
            _user_jobs[user_id] = left
        else:
            _user_jobs.pop(user_id, None)
            _user_locks.pop(user_id, None)


@contextlib.asynccontextmanager
async def download_slot(on_wait=None):
    """on_wait(position) اختيارية: ترسل رسالة "انت بالطابور" وترجع الرسالة حتى تنمسح بعدين."""
    global _slots, _waiting
    if _holding_slot.get() or config.MAX_PARALLEL_DOWNLOADS <= 0:
        yield
        return
    if _slots is None:
        _slots = asyncio.Semaphore(config.MAX_PARALLEL_DOWNLOADS)
    slots = _slots
    notice = None
    if slots.locked():
        _waiting += 1
        try:
            if on_wait is not None:
                try:
                    notice = await on_wait(_waiting)
                except Exception:
                    notice = None  # فشل رسالة الانتظار ما يوقف الطلب
            await slots.acquire()
        finally:
            _waiting -= 1
    else:
        await slots.acquire()
    token = _holding_slot.set(True)
    try:
        if notice is not None:
            try:
                await notice.delete()
            except Exception:
                pass
        yield
    finally:
        _holding_slot.reset(token)
        slots.release()
