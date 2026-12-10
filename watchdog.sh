#!/bin/bash
# Seattle Events Bot watchdog. Unraid runs this every 5 minutes (installed by install.sh).
# If the bot is stopped or frozen for ~10 minutes, it sends you ONE Telegram message,
# and one more when the bot is back. Otherwise it stays quiet.
DEST=/mnt/user/appdata/seattle-events-bot
NAME=seattle-events-bot
STATE="$DEST/data/.watchdog"
get() { grep -E "^$1=" "$DEST/settings.txt" | head -1 | cut -d= -f2- | tr -d '"'"'"'\r '; }
TOKEN="$(get TELEGRAM_BOT_TOKEN)"; CHAT="$(get ADMIN_ID)"
[ -n "$TOKEN" ] && [ -n "$CHAT" ] || exit 0
send() { curl -s -m 20 "https://api.telegram.org/bot$TOKEN/sendMessage" \
          --data-urlencode "chat_id=$CHAT" --data-urlencode "text=$1" > /dev/null; }

problem=""
if [ "$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" != "true" ]; then
    problem="the bot container is not running"
else
    beat="$DEST/data/heartbeat"
    if [ ! -f "$beat" ] || [ $(( $(date +%s) - $(stat -c %Y "$beat") )) -gt 600 ]; then
        problem="the bot is running but not responding"
    fi
fi

prev="$(cat "$STATE" 2>/dev/null || echo ok)"
if [ -n "$problem" ]; then
    case "$prev" in
        ok)       echo "strike1" > "$STATE" ;;   # wait for a second check (updates restart the bot)
        strike1)  send "⚠️ Seattle Events Bot is OFFLINE: $problem. Try restarting it in the Unraid Docker tab, or tell Claude."
                  echo "alerted" > "$STATE" ;;
    esac
else
    [ "$prev" = "alerted" ] && send "✅ Seattle Events Bot is back online."
    echo "ok" > "$STATE"
fi
