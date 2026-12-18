#!/bin/bash
set -e

if [ -z "$TG_API_ID" ] || [ -z "$TG_API_HASH" ]; then
    echo "❌ لازم تحدد TG_API_ID و TG_API_HASH (احصل عليهم من my.telegram.org)"
    exit 1
fi

API_PORT="${LOCAL_API_PORT:-8081}"

# تحديث yt-dlp عند كل تشغيل: مواقع مثل دويين وX تغيّر نظامها كثير والنسخة القديمة تخرب.
# فشل التحديث (شبكة/مهلة) ما يوقف التشغيل، يكمل بالنسخة الموجودة. YTDLP_AUTO_UPDATE=0 يعطله.
if [ "${YTDLP_AUTO_UPDATE:-1}" != "0" ]; then
    echo "🔄 تحديث yt-dlp..."
    timeout 90 python -m pip install --no-cache-dir --quiet --upgrade yt-dlp \
        && echo "✅ yt-dlp $(python -m yt_dlp --version)" \
        || echo "⚠️ فشل تحديث yt-dlp، نكمل بالنسخة الموجودة"
fi

echo "🚀 تشغيل Local Bot API Server..."
telegram-bot-api \
    --api-id="$TG_API_ID" \
    --api-hash="$TG_API_HASH" \
    --http-port="$API_PORT" \
    --local \
    --dir=/srv/tg-api-data \
    --log=/srv/tg-api.log &
API_PID=$!

# ننتظر لين السيرفر يصير جاهز فعلاً (بدل sleep ثابت). لو وقف اثناء الانتظار نطلع بخطأ مباشرة.
READY=0
for _ in $(seq 1 "${API_READY_TIMEOUT:-30}"); do
    if ! kill -0 "$API_PID" 2>/dev/null; then
        echo "❌ سيرفر Local Bot API وقف مباشرة بعد التشغيل. آخر سطور اللوغ:"
        tail -n 20 /srv/tg-api.log 2>/dev/null || true
        exit 1
    fi
    if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:${API_PORT}/"; then
        READY=1
        break
    fi
    sleep 1
done
if [ "$READY" != "1" ]; then
    echo "⚠️ سيرفر Local Bot API ما ردّ بعد ${API_READY_TIMEOUT:-30} ثانية، نكمل ونجرب على أي حال"
fi

echo "🚀 تشغيل بوت تليگرام..."
python -m app.main &
BOT_PID=$!

STOPPING=0
trap 'STOPPING=1; echo "⏹ استلمنا إشارة إيقاف"; kill -TERM "$API_PID" "$BOT_PID" 2>/dev/null' TERM INT

# اذا اي وحدة من العمليتين وقفت (مثلاً سيرفر Local Bot API انقتل بسبب نفاد الرام) لازم نوقف الباقي
# ونطلع بخطأ حتى Render يعيد تشغيل الحاوية. قبل كان البوت يكمل شغال بدون سيرفر وكل طلب يفشل.
set +e
wait -n
CODE=$?
if [ "$STOPPING" = "1" ]; then
    echo "⏹ ايقاف نظيف..."
    kill -TERM "$API_PID" "$BOT_PID" 2>/dev/null
    wait
    exit 0
fi
echo "⚠️ احدى العمليات وقفت (code=$CODE) - نوقف الباقي ونطلع حتى تنعاد الحاوية"
kill -TERM "$API_PID" "$BOT_PID" 2>/dev/null
wait
if [ "$CODE" = "0" ]; then CODE=1; fi
exit "$CODE"
