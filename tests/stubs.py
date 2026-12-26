"""نسخ وهمية للمكتبات الخارجية حتى تشتغل الاختبارات بدون تثبيتها وبدون شبكة."""
import os
import sys
import tempfile
import types
from unittest.mock import MagicMock

os.environ.update(BOT_TOKEN="123:SECRETTOKEN", ADMIN_CHAT_ID="999", MONGO_URI="mongodb://x", NOTIFY_CHANNEL_ID="")
os.environ["DOWNLOAD_DIR"] = tempfile.mkdtemp(prefix="bot_tests_")


def _module(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


class DuplicateKeyError(Exception):
    pass


class NetworkError(Exception):
    pass


class BadRequest(NetworkError):  # مثل مكتبة python-telegram-bot الحقيقية
    pass


class TimedOut(NetworkError):
    pass


_module("pymongo", MongoClient=MagicMock(), ASCENDING=1)
_module("pymongo.errors", DuplicateKeyError=DuplicateKeyError)
for _name in ("telegram", "telegram.constants", "telegram.ext"):
    sys.modules[_name] = MagicMock()
_module("telegram.error", NetworkError=NetworkError, BadRequest=BadRequest, TimedOut=TimedOut)
for _name in ("yt_dlp", "flask", "requests"):
    try:
        __import__(_name)
    except Exception:
        sys.modules[_name] = MagicMock()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
