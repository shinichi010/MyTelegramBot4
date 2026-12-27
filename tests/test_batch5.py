"""اختبارات الدفعة 5. تشغيل:  python tests/test_batch5.py"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import stubs  # noqa: F401
from app import bot, config, db, downloader, extras, jobs, payments, wallet

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


settings = {}
db.get_setting = lambda k, d=False: settings.get(k, d)
db.set_setting = lambda k, v: settings.__setitem__(k, v)
db.get_message = lambda key, lang="ar", **kw: f"<{key}>"
db.get_user_language = lambda uid: "ar"
db.get_user_pref = lambda uid, k, d=None: d
db.is_banned = lambda uid: False
db.is_platform_disabled = lambda p: False
db.log_link = lambda *a: None
db.is_connected = lambda: True
bot._notify_admin_if_new = AsyncMock()
bot._clear_awaiting_states = lambda uid: None


def ctx():
    c = MagicMock()
    for name in ("set_message_reaction", "send_message", "send_chat_action", "send_document"):
        setattr(c.bot, name, AsyncMock())
    c.user_data = {}
    return c


def reactions(c):
    return [(call.args[1], call.kwargs["reaction"][0]) for call in c.bot.set_message_reaction.call_args_list]


def message(mid, chat_type="private", text=""):
    m = MagicMock(chat_id=1, message_id=mid, text=text, reply_to_message=None)
    m.date = datetime.now(timezone.utc)
    m.reply_text = AsyncMock()
    u = MagicMock(message=m, effective_message=m)
    u.effective_chat.type = chat_type
    u.effective_chat.id = 1
    u.effective_user.id = 6
    return u


OK, BAD = bot.REACTION_DEFAULTS["success"], bot.REACTION_DEFAULTS["failure"]


async def t_reactions():
    c = ctx()
    await bot.handle_message(message(1, "supergroup", "hello"), c)
    check("group chatter gets no reaction", reactions(c) == [])
    await bot.handle_message(message(2, "private", "hello"), c)
    check("private non-link still gets the clown", reactions(c) == [(2, bot.REACTION_DEFAULTS["no_link"])])

    c = ctx()
    original, placeholder = message(10).message, message(11).message
    with extras.reaction_target(original, "u1"):
        await bot._set_link_reaction(c, original, "failure")
        kb_id_before = set(bot.RETRY_PENDING)
        bot._retry_keyboard("u1", "x")
    retry_id = (set(bot.RETRY_PENDING) - kb_id_before).pop()
    check("retry button remembers the original message", bot.RETRY_ORIGIN[retry_id] is original)
    with extras.reaction_target(bot.RETRY_ORIGIN[retry_id], "u1"):
        await bot._set_link_reaction(c, placeholder, "success")
    check("successful retry flips the ORIGINAL message to success", reactions(c)[-1] == (10, OK))

    c = ctx()
    m = message(20).message
    for url, kind in (("a", "failure"), ("b", "success")):
        with extras.reaction_target(m, url):
            await bot._set_link_reaction(c, m, kind)
    check("multi-link: a later success does not hide an earlier failure", reactions(c)[-1] == (20, BAD))
    with extras.reaction_target(m, "a"):
        await bot._set_link_reaction(c, m, "success")
    check("multi-link: success once every failed link succeeded", reactions(c)[-1] == (20, OK))

    # WeChat style: prompt without origin_msg -> fallback keeps the original and marks failure
    c = ctx()
    wechat_msg = message(30).message
    wallet.availability = lambda uid, p: {"can_use": True, "free_left": 1, "paid": 0}
    bot.tikhub.is_configured = lambda: True
    before = set(bot.FALLBACK_ORIGIN_MSG)
    with extras.reaction_target(wechat_msg, "w"):
        await bot._show_fallback_prompt(c, 1, MagicMock(id=6), "w", "wechat")
    added = set(bot.FALLBACK_ORIGIN_MSG) - before
    check("wechat paid prompt stores the original message",
          len(added) == 1 and bot.FALLBACK_ORIGIN_MSG[added.pop()] is wechat_msg)
    status = MagicMock(edit_text=AsyncMock(), delete=AsyncMock())
    c.bot.send_message = AsyncMock(return_value=status)

    def boom(platform, url):
        raise RuntimeError("x")

    bot._fallback_download = boom
    for name in ("_report_error_to_dev", "_check_tikhub_balance", "_schedule_auto_delete_seconds", "_record_download_failure"):
        setattr(bot, name, AsyncMock())
    await bot._run_fallback_download(MagicMock(), c, MagicMock(id=999), 1, "w", "wechat", origin_msg=wechat_msg)
    check("failed paid download marks the message as failed", reactions(c)[-1] == (30, BAD))


asyncio.run(t_reactions())


async def t_answers():
    q = MagicMock()
    q.answer = AsyncMock()
    q.from_user.id = 999
    q.data = "adm:reactions_toggle"
    q.edit_message_text = AsyncMock()
    u = MagicMock(callback_query=q)
    await bot.admin_callback(u, ctx())
    check("admin toggle answers exactly once, with the toast",
          q.answer.await_count == 1 and q.answer.await_args.args)

    q = MagicMock()
    q.answer = AsyncMock()
    q.from_user.id = 6
    q.data = "buy:plat:douyin"
    wallet.payments_enabled = lambda *a: False
    await payments.handle_buy_callback(MagicMock(callback_query=q), ctx())
    check("shop alert is actually shown (single answer)",
          q.answer.await_count == 1 and q.answer.await_args.kwargs.get("show_alert") is True)


asyncio.run(t_answers())


async def t_payment():
    notes, added = [], []

    async def notify(context, text, markdown=False, kind="purchase"):
        notes.append(text)
        return True

    payments.notify = notify
    payments._notify = lambda c, t, markdown=False: notify(c, t, markdown)
    payments._resume_callback = None
    wallet.get_packages = lambda p: [{"credits": 99, "stars": 3}]
    wallet.add_purchase = lambda uid, p, credits, stars, ch: (added.append(credits) or True, credits)
    u = MagicMock()
    u.effective_user.id = 6
    u.effective_user.full_name = "a_b*c"
    u.effective_user.username = "x_y"
    u.message.reply_text = AsyncMock()
    u.message.successful_payment = MagicMock(invoice_payload="buy:douyin:0:6:abc:10", total_amount=3,
                                             telegram_payment_charge_id="C1")
    await payments.handle_successful_payment(u, ctx())
    check("credits come from the invoice, not the edited package", added == [10])
    check("name is escaped in the markdown notification", any("a\\_b\\*c" in n for n in notes))
    u.message.successful_payment.invoice_payload = "buy:douyin:0:6:abc"
    await payments.handle_successful_payment(u, ctx())
    check("invoices issued before the update still work", added[-1] == 99)


asyncio.run(t_payment())

# ---- cookie fallback ----
cookie = os.path.join(config.DOWNLOAD_DIR, "xc.txt")
open(cookie, "w").write("# Netscape HTTP Cookie File\n")
config.X_COOKIES_FILE = cookie
seen = []


class FakeYDL:
    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True):
        seen.append("cookiefile" in self.opts)
        if "cookiefile" in self.opts:
            raise RuntimeError("Error(s) while querying API: Could not authenticate you")
        return {"id": url}


downloader.yt_dlp = MagicMock(YoutubeDL=FakeYDL)
info = downloader._extract_info_cached("https://x.com/a/status/1", "x")
check("rejected cookies -> retried without them and succeeds", info and seen == [True, False])
downloader._extract_info_cached("https://x.com/a/status/2", "x")
check("cookies stay disabled for later requests", seen[-1] is False and len(seen) == 3)


async def t_maintenance():
    c = ctx()
    db.export_money_data = lambda: {"transactions": [{"charge_id": "C1", "at": datetime.now(timezone.utc)}], "wallets": []}
    big = {i: i for i in range(2500)}
    settings.clear()
    await extras.maintenance_tick(c.bot, [big])
    check("pending dicts are pruned to the newest entries", len(big) == 2000 and 2499 in big and 0 not in big)
    check("admin is told the cookies were rejected", any("🍪" in str(x) for x in c.bot.send_message.call_args_list))
    check("first backup sent", c.bot.send_document.await_count == 1)
    await extras.maintenance_tick(c.bot, [big])
    check("no repeat alert / backup on the next tick",
          c.bot.send_document.await_count == 1 and c.bot.send_message.await_count == 1)
    report = extras.health_report()
    check("health report builds", "yt-dlp" in report and "مرفوضة" in report)


asyncio.run(t_maintenance())

# ---- links glued to Chinese text ----
check("douyin link stops at Chinese text",
      downloader.extract_url("7.4 复制 https://v.douyin.com/abc12/复制此链接，打开", "douyin") == "https://v.douyin.com/abc12/")
check("x link with query keeps it", downloader.extract_url("https://x.com/a/status/1?s=20&t=a_b", "x")
      == "https://x.com/a/status/1?s=20&t=a_b")

print("\nFAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
