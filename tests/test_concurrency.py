"""اختبارات التوازي (الدفعة 4). تشغيل:  python tests/test_concurrency.py"""
import asyncio
import contextlib
import io
import os
import sys
import threading
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import stubs  # noqa: F401  (لازم قبل استيراد app)
from app import bot, config, db, downloader, jobs, payments, wallet, limits

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


# ---- قاعدة وهمية على مستوى الدوال ----
db.get_message = lambda key, lang="ar", **kw: f"<{key}>"
db.get_user_language = lambda uid: "ar"
db.get_setting = lambda k, d=False: d
db.is_banned = lambda uid: False
db.is_x_bypassed = lambda uid: False
db.is_platform_disabled = lambda p: False
db.log_link = lambda *a: None
db.get_user_pref = lambda uid, key, default=None: default
bot._notify_admin_if_new = AsyncMock()
bot._clear_awaiting_states = lambda uid: None
bot._set_link_reaction = AsyncMock()


def ctx():
    c = MagicMock()
    c.bot.send_message = AsyncMock(side_effect=lambda *a, **k: MagicMock(delete=AsyncMock(), edit_text=AsyncMock()))
    c.bot.send_chat_action = AsyncMock()
    return c


def user(uid):
    u = MagicMock()
    u.id = uid
    u.username = f"u{uid}"
    return u


# ================= jobs =================
async def t_jobs():
    jobs.reset()
    order = []

    async def job(uid, tag, delay):
        async with jobs.user_job(uid):
            order.append(f"start {tag}")
            await asyncio.sleep(delay)
            order.append(f"end {tag}")

    await asyncio.gather(job(1, "a", 0.05), job(1, "b", 0.01))
    check("same user: jobs run one after another", order == ["start a", "end a", "start b", "end b"])
    order.clear()
    await asyncio.gather(job(1, "a", 0.05), job(2, "b", 0.01))
    check("different users: jobs run in parallel", order[:2] == ["start a", "start b"])
    check("no leftover locks/counters", jobs._user_locks == {} and jobs._user_jobs == {})

    async def nested():
        async with jobs.user_job(5, 1), jobs.download_slot():
            async with jobs.user_job(5, 1), jobs.download_slot():
                return True

    config.MAX_PARALLEL_DOWNLOADS = 1
    jobs.reset()
    check("re-entry in the same task does not deadlock", await asyncio.wait_for(nested(), 1) is True)

    # cancel a waiter / crash a holder: slot and counters must be released
    async def hold(uid, seconds):
        async with jobs.user_job(uid), jobs.download_slot():
            await asyncio.sleep(seconds)

    jobs.reset()
    a = asyncio.create_task(hold(1, 0.05))
    await asyncio.sleep(0.01)
    b = asyncio.create_task(hold(2, 1))
    await asyncio.sleep(0.01)
    b.cancel()
    await asyncio.gather(a, b, return_exceptions=True)
    check("cancelled waiter leaks nothing", not jobs._slots.locked() and jobs._waiting == 0 and jobs._user_jobs == {})
    try:
        async with jobs.user_job(1), jobs.download_slot():
            raise ValueError("boom")
    except ValueError:
        pass
    check("exception inside a job releases the slot", not jobs._slots.locked() and jobs._user_jobs == {})
    config.MAX_PARALLEL_DOWNLOADS = 2


asyncio.run(t_jobs())


# ================= credit double-spend =================
async def run_paid_downloads(users, balance):
    """يشغل محاولات بديلة مدفوعة بنفس الوقت ويرجع (عدد التحميلات، عدد الخصومات، اقصى توازي)."""
    jobs.reset()
    state = {"downloads": 0, "consumed": 0, "running": 0, "peak": 0, "balance": dict(balance)}
    lock = threading.Lock()

    def slow_download(platform, url):
        with lock:
            state["downloads"] += 1
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
        time.sleep(0.08)
        with lock:
            state["running"] -= 1
        path = os.path.join(config.DOWNLOAD_DIR, f"{time.time_ns()}.mp4")
        open(path, "wb").write(b"x")
        return path, {}

    def consume(uid, platform, url=""):
        state["consumed"] += 1
        state["balance"][uid] -= 1

    wallet.availability = lambda uid, p: {"can_use": state["balance"][uid] > 0, "free_left": 0, "paid": state["balance"][uid]}
    wallet.consume = consume
    bot._fallback_download = slow_download
    bot._show_fallback_prompt = AsyncMock()
    bot._show_upload_sticker = AsyncMock()
    bot._resolve_upload_sticker_success = AsyncMock()
    bot._send_file = AsyncMock()
    for name in ("_send_post_info", "_report_success_to_dev", "_maybe_low_balance_hint", "_check_tikhub_balance",
                 "_report_error_to_dev"):
        setattr(bot, name, AsyncMock())
    bot._check_size_ok = lambda files: True
    bot._size_limit_allows = lambda uid, size: True
    bot._maybe_trigger_size_limit = lambda uid, size: None
    bot._record_download_success = lambda p: None
    c = ctx()
    await asyncio.gather(*(
        bot._run_fallback_download(MagicMock(), c, user(uid), uid, f"https://v.douyin.com/{i}", "douyin")
        for i, uid in enumerate(users)
    ))
    state["queue_msgs"] = sum("queue_busy" in str(call) for call in c.bot.send_message.call_args_list)
    return state


async def t_money():
    config.MAX_PARALLEL_DOWNLOADS = 2
    s = await run_paid_downloads([7, 7, 7], {7: 1})
    check("1 credit + 3 simultaneous taps -> exactly 1 download and 1 charge", s["downloads"] == 1 and s["consumed"] == 1)
    check("balance never goes negative", s["balance"][7] == 0)

    # control: without the per-user lock the same scenario double-spends (proves the test is meaningful)
    real = jobs.user_job

    @contextlib.asynccontextmanager
    async def no_lock(uid, limit=None):
        yield

    jobs.user_job = no_lock
    s = await run_paid_downloads([7, 7, 7], {7: 1})
    jobs.user_job = real
    check("control: without the lock it WOULD over-download", s["downloads"] > 1)

    s = await run_paid_downloads([1, 2, 3, 4, 5], {i: 1 for i in range(1, 6)})
    check("5 users: all served", s["downloads"] == 5 and s["consumed"] == 5)
    check("5 users: never more than 2 downloads at once", s["peak"] == 2)
    check("waiting users were told they are queued", s["queue_msgs"] == 3)


asyncio.run(t_money())


# ================= link messages =================
def message(text, uid):
    u = MagicMock()
    u.effective_user.id = uid
    u.effective_chat.type = "private"
    u.effective_chat.id = uid
    now = datetime.now(timezone.utc)
    u.effective_message.date = now
    u.message.text = text
    u.message.reply_text = AsyncMock()
    return u


def replies(updates):
    return [str(c.args[0]) for u in updates for c in u.message.reply_text.call_args_list]


async def t_messages():
    running = {"now": 0, "peak_per_user": 0, "done": []}
    per_user = {}

    async def slow_link(update, context, u, platform, url, fail_count=0):
        uid = u.id
        per_user[uid] = per_user.get(uid, 0) + 1
        running["now"] += 1
        running["peak_per_user"] = max(running["peak_per_user"], per_user[uid])
        running["peak"] = max(running.get("peak", 0), running["now"])
        await asyncio.sleep(0.03)
        per_user[uid] -= 1
        running["now"] -= 1
        running["done"].append((uid, url))

    bot._process_single_link_locked = slow_link
    c = ctx()
    c.user_data = {}

    def mk(text, uid):
        u = message(text, uid)
        u.effective_user.username = "x"
        u.effective_user.full_name = "X"
        return u

    jobs.reset()
    batch = [mk(f"https://x.com/a/status/{i}", 11) for i in range(5)]
    await asyncio.gather(*(bot.handle_message(u, c) for u in batch))
    busy = [r for r in replies(batch) if "user_busy" in r]
    check("same user, 5 quick messages: 3 accepted, 2 told 'busy'", len(running["done"]) == 3 and len(busy) == 2)
    check("same user: links never processed in parallel", running["peak_per_user"] == 1)

    running.update(done=[], peak=0)
    jobs.reset()
    batch = [mk("https://x.com/a/status/1", uid) for uid in (21, 22, 23)]
    await asyncio.gather(*(bot.handle_message(u, c) for u in batch))
    check("different users are served at the same time", running["peak"] == 3 and len(running["done"]) == 3)

    running.update(done=[])
    jobs.reset()
    hold = [mk(f"https://x.com/a/status/{i}", 31) for i in range(3)]
    multi = mk(" ".join(f"https://x.com/a/status/9{i}" for i in range(4)), 31)
    await asyncio.gather(*(bot.handle_message(u, c) for u in hold + [multi]))
    check("multi-link message over the limit gets ONE busy reply", sum("user_busy" in r for r in replies([multi])) == 1)

    running.update(done=[])
    jobs.reset()
    batch = [mk(f"https://x.com/a/status/{i}", 999) for i in range(6)]
    await asyncio.gather(*(bot.handle_message(u, c) for u in batch))
    check("admin is not limited", len(running["done"]) == 6)


asyncio.run(t_messages())


# ================= payments stay responsive =================
async def t_payment_not_blocked():
    jobs.reset()
    config.MAX_PARALLEL_DOWNLOADS = 1

    async def long_download():
        async with jobs.user_job(1), jobs.download_slot():
            await asyncio.sleep(0.3)

    tasks = [asyncio.create_task(long_download()) for _ in range(3)]
    await asyncio.sleep(0.02)
    wallet.get_packages = lambda p: [{"credits": 10, "stars": 3}]
    wallet.payments_enabled = lambda *a: True
    db.is_connected = lambda: True
    q = MagicMock()
    q.from_user.id = 1
    q.answer = AsyncMock()
    q.invoice_payload = "buy:douyin:0:1:abc"
    q.currency = "XTR"
    q.total_amount = 3
    u = MagicMock()
    u.pre_checkout_query = q
    start = time.monotonic()
    await asyncio.wait_for(payments.handle_pre_checkout(u, ctx()), 1)
    check("pre_checkout answered immediately while downloads are queued",
          time.monotonic() - start < 0.1 and q.answer.called)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    config.MAX_PARALLEL_DOWNLOADS = 2


asyncio.run(t_payment_not_blocked())


# ================= buttons =================
async def t_buttons():
    jobs.reset()
    calls = []

    async def slow(update, context):
        calls.append(1)
        await asyncio.sleep(0.05)

    wrapped = bot._once_per_message(slow)

    def press():
        u = MagicMock()
        u.callback_query.message.chat_id = 1
        u.callback_query.message.message_id = 10
        u.callback_query.answer = AsyncMock()
        return u

    a, b = press(), press()
    await asyncio.gather(wrapped(a, None), wrapped(b, None))
    check("double tap on the same button runs once", len(calls) == 1 and b.callback_query.answer.called)
    await wrapped(press(), None)
    check("the button works again after the first run finished", len(calls) == 2)

    # the real quality handler still behaves (size abort on douyin)
    bot.PENDING["r1"] = ("https://v.douyin.com/a", "douyin")
    downloader.download_video = AsyncMock(side_effect=limits.FileTooLargeError(10, 5))
    q = MagicMock()
    q.data = "dl:r1:0"
    q.from_user.id = 6
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    q.message.chat_id = 6
    u = MagicMock()
    u.callback_query = q
    await bot.handle_quality_choice(u, ctx())
    check("quality handler works inside the job wrapper",
          any("file_too_large" in str(c) for c in q.edit_message_text.call_args_list))
    check("quality handler releases its slot", jobs._user_jobs == {} and not (jobs._slots and jobs._slots.locked()))


asyncio.run(t_buttons())


# ================= heavy queue cancellation =================
async def t_heavy():
    bot._heavy_lock = asyncio.Lock()
    bot._queue_waiters.clear()
    await bot._heavy_lock.acquire()
    c = ctx()
    u = MagicMock()
    u.effective_user.id = 1
    waiter = asyncio.create_task(bot._acquire_heavy_slot(u, c, 1))
    await asyncio.sleep(0.02)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    check("cancelled heavy-queue waiter is removed from the queue", bot._queue_waiters == [])


asyncio.run(t_heavy())


# ================= global error handler =================
async def t_errors():
    bot._last_error_alert.clear()

    def upd():
        u = MagicMock()
        u.effective_chat.type = "private"
        u.effective_chat.id = 5
        u.effective_user.id = 5
        u.pre_checkout_query = None
        return u

    async def run(error, update):
        c = ctx()
        c.error = error
        await bot._on_error(update, c)
        return [str(x) for x in c.bot.send_message.call_args_list]

    check("timeouts are only logged", await run(stubs.TimedOut("slow"), upd()) == [])
    check("'message is not modified' ignored", await run(stubs.BadRequest("Message is not modified"), upd()) == [])
    sent = await run(RuntimeError("bad url /bot123:SECRETTOKEN/x"), upd())
    check("real error: user gets a generic message + admin alerted",
          len(sent) == 2 and "unexpected_error" in sent[0])
    check("bot token is scrubbed from the admin alert", "SECRETTOKEN" not in sent[1] and "***" in sent[1])
    sent = await run(RuntimeError("again"), upd())
    check("admin alert is rate limited per error type", len(sent) == 1)
    bot._last_error_alert.clear()
    check("works when there is no update", len(await run(KeyError("k"), None)) == 1)


asyncio.run(t_errors())


# ================= token never reaches the logs =================
import logging

records = []
handler = logging.Handler()
handler.emit = lambda record: records.append(record.getMessage() + str(record.exc_info or ""))
bot.logger.addHandler(handler)


async def t_log_scrub():
    c = ctx()
    c.error = RuntimeError("bad url /bot123:SECRETTOKEN/x")
    await bot._on_error(None, c)


asyncio.run(t_log_scrub())
bot.logger.removeHandler(handler)
check("bot token is scrubbed from the logs", records and all("SECRETTOKEN" not in r for r in records))


# ================= whole path: message -> download -> send =================
async def t_end_to_end():
    import importlib
    jobs.reset()
    fresh = importlib.reload(bot)  # نرجع الدوال الأصلية بعد ما استبدلناها فوق
    fresh._notify_admin_if_new = AsyncMock()
    fresh._clear_awaiting_states = lambda uid: None
    fresh._set_link_reaction = AsyncMock()
    fresh._verify_link_enabled = lambda uid: False
    for name in ("_send_post_info", "_report_success_to_dev", "_report_error_to_dev", "_show_upload_sticker",
                 "_resolve_upload_sticker_success", "_send_file"):
        setattr(fresh, name, AsyncMock())
    fresh._check_size_ok = lambda files: True
    fresh._size_limit_allows = lambda uid, size: True
    fresh._maybe_trigger_size_limit = lambda uid, size: None
    fresh._record_download_success = lambda p: None
    fresh._record_download_failure = AsyncMock()
    path = os.path.join(config.DOWNLOAD_DIR, "e2e.mp4")
    open(path, "wb").write(b"x")
    downloader.download_video = AsyncMock(return_value=([path], {}))
    u = message("https://v.douyin.com/abc123/", 41)
    u.effective_user.username = "x"
    u.message.reply_text = AsyncMock(return_value=MagicMock(delete=AsyncMock(), edit_text=AsyncMock()))
    c = ctx()
    c.user_data = {}
    await fresh.handle_message(u, c)
    check("end to end: link message downloads and sends the file",
          downloader.download_video.await_count == 1 and fresh._send_file.await_count == 1
          and not fresh._record_download_failure.called)
    check("end to end: all locks and slots released",
          jobs._user_jobs == {} and not (jobs._slots and jobs._slots.locked()))


asyncio.run(t_end_to_end())

# ================= application wiring =================
captured = {}


class Builder:
    def __getattr__(self, name):
        def f(*a, **k):
            captured[name] = a
            return self
        return f

    def build(self):
        captured["app"] = MagicMock()
        return captured["app"]


bot.ApplicationBuilder = lambda: Builder()
bot.build_application()
check("concurrent_updates enabled", captured.get("concurrent_updates") == (256,))
check("error handler registered", captured["app"].add_error_handler.call_args.args[0] is bot._on_error)

# ================= cookie files =================
cookie = os.path.join(config.DOWNLOAD_DIR, "cookies.txt")
content = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\ta\tb\n"
open(cookie, "w", encoding="utf-8").write(content)
config.DOUYIN_COOKIES_FILE = cookie
one, two = downloader._platform_opts("douyin"), downloader._platform_opts("douyin")
check("yt-dlp gets a private in-memory copy of the cookies",
      isinstance(one["cookiefile"], io.StringIO) and one["cookiefile"] is not two["cookiefile"]
      and one["cookiefile"].getvalue() == content)
one["cookiefile"].truncate(0)
check("writing to it does not touch the real file", open(cookie, encoding="utf-8").read() == content)
config.DOUYIN_COOKIES_FILE = cookie + ".missing"
check("missing cookie file is simply omitted", "cookiefile" not in downloader._platform_opts("douyin"))
config.DOUYIN_COOKIES_FILE = cookie
check("douyin debug helper still understands the stream",
      "exists=True" in downloader._douyin_debug_cookie_file(downloader._platform_opts("douyin")["cookiefile"]))

print("\nFAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
