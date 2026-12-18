FROM python:3.11-slim

# لوغ بدون buffering (حتى آخر سطور قبل اي انهيار تظهر بـ Render) وبدون ملفات pyc
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# ffmpeg لازم يدمج الفيديو والصوت (yt-dlp)، curl لتنزيل ثنائي telegram-bot-api وفحص جاهزيته
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# --- ثنائي Local Bot API Server (linux x86_64) ---
# مصدره حساب شخصي على GitHub (مو رسمي من تليگرام) وهو يشتغل ومعاه توكن البوت، فنتحقق منه:
#  1) curl -f: لو الرابط 404 يفشل البناء (قبل كان يحفظ صفحة الخطأ كأنها البرنامج).
#  2) البصمة SHA256: اول بناء يطبعها بالـ Build Log (ابحث عن "telegram-bot-api sha256").
#     انسخها وحطها بـ TG_BOT_API_SHA256 تحت، فتصير النسخة مثبتة: لو انتغير الملف على GitHub
#     يفشل البناء بدل ما يشتغل ببوتك ملف مجهول.
#  3) ldd: يتأكد ما ناقص مكتبات للتشغيل على هالصورة.
ARG TG_BOT_API_URL=https://github.com/jakbin/telegram-bot-api-binary/releases/download/latest/telegram-bot-api
ARG TG_BOT_API_SHA256=""
RUN set -e; \
    curl -fsSL -o /usr/local/bin/telegram-bot-api "$TG_BOT_API_URL"; \
    chmod +x /usr/local/bin/telegram-bot-api; \
    ACTUAL="$(sha256sum /usr/local/bin/telegram-bot-api | cut -d' ' -f1)"; \
    echo "telegram-bot-api sha256 = $ACTUAL"; \
    if [ -n "$TG_BOT_API_SHA256" ] && [ "$ACTUAL" != "$TG_BOT_API_SHA256" ]; then \
        echo "❌ بصمة telegram-bot-api ما تطابق المثبتة (المتوقع $TG_BOT_API_SHA256)"; exit 1; \
    fi; \
    if ldd /usr/local/bin/telegram-bot-api 2>&1 | grep -q "not found"; then \
        echo "❌ مكتبات ناقصة لـ telegram-bot-api:"; ldd /usr/local/bin/telegram-bot-api; exit 1; \
    fi

WORKDIR /srv

# مجلد العمل الخاص بسيرفر Local Bot API
RUN mkdir -p /srv/tg-api-data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

EXPOSE 10000

ENTRYPOINT ["./entrypoint.sh"]
