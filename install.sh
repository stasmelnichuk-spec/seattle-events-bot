#!/bin/bash
# Seattle Events Bot installer for Unraid.
# Run it from the Unraid terminal:
#   bash /mnt/user/Media/seattle-events-bot/install.sh
# Safe to run again later: it updates the bot and keeps your events and settings.

set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/mnt/user/appdata/seattle-events-bot
NAME=seattle-events-bot

say()  { echo; echo "==> $*"; }
fail() { echo; echo "XX  $*"; echo; exit 1; }

# ---- settings ---------------------------------------------------------
if [ -f "$SRC/settings.txt" ]; then
    SETTINGS="$SRC/settings.txt"
elif [ -f "$DEST/settings.txt" ]; then
    SETTINGS="$DEST/settings.txt"
else
    fail "settings.txt not found. Copy settings.example.txt to settings.txt, fill it in, and put it next to install.sh."
fi

# Clean up things Mac text editors add: Windows line ends, curly quotes, spaces around '='
TMP="$(mktemp)"
sed -e 's/\r$//' -e "s/[“”‘’\"']//g" -e 's/^[[:space:]]*//' -e 's/[[:space:]]*=[[:space:]]*/=/' \
    "$SETTINGS" > "$TMP"

get() { grep -E "^$1=" "$TMP" | tail -1 | cut -d= -f2- | tr -d '[:space:]'; }
TOKEN="$(get TELEGRAM_BOT_TOKEN)"; ADMIN="$(get ADMIN_ID)"; KEY="$(get ANTHROPIC_API_KEY)"

[[ "$TOKEN" == *:* ]]          || fail "TELEGRAM_BOT_TOKEN looks wrong. It should look like 1234567890:AAH... (from @BotFather)."
[[ "$ADMIN" =~ ^[0-9]+$ ]]     || fail "ADMIN_ID must be only digits (from @userinfobot), not your @username."
[[ "$KEY" == sk-ant-* ]]       || fail "ANTHROPIC_API_KEY should start with sk-ant- (from platform.claude.com)."
say "Settings look good."

# ---- copy files into appdata -----------------------------------------
say "Copying the bot into $DEST"
mkdir -p "$DEST/data" "$DEST/config"
cp -r "$SRC/app" "$SRC/Dockerfile" "$SRC/requirements.txt" "$DEST/"
rm -rf "$DEST/default-config" && cp -r "$SRC/config" "$DEST/default-config"
# The source and zone lists come from this package, so updates take effect.
# (Places you add with /addsource in Telegram are stored separately and are kept.)
cp "$SRC/config/sources.yaml" "$SRC/config/zones.yaml" "$DEST/config/"
cp "$TMP" "$DEST/settings.txt" && chmod 600 "$DEST/settings.txt"
rm -f "$TMP"

# ---- build and start --------------------------------------------------
say "Building the bot (first time takes 1-3 minutes)..."
cd "$DEST"
cat > .dockerbuild <<'EOF'
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=America/Los_Angeles
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
COPY default-config/ ./default-config/
CMD ["python", "-m", "app.main"]
EOF
docker build -q -t "$NAME" -f .dockerbuild . > /dev/null

say "Starting the bot..."
docker rm -f "$NAME" > /dev/null 2>&1 || true
docker run -d --name "$NAME" --restart unless-stopped \
    --env-file "$DEST/settings.txt" \
    -v "$DEST/data:/data" -v "$DEST/config:/config" \
    "$NAME" > /dev/null

# Watchdog: Unraid checks the bot every 5 minutes and messages you only if it goes offline.
cp "$SRC/watchdog.sh" "$DEST/watchdog.sh"
echo "*/5 * * * * bash $DEST/watchdog.sh > /dev/null 2>&1" > /boot/config/plugins/dynamix/seattle-events-bot-watchdog.cron
update_cron 2>/dev/null || true

# Your keys are now stored safely in appdata; remove the copy from the shared folder.
if [ "$SETTINGS" = "$SRC/settings.txt" ]; then
    rm -f "$SRC/settings.txt"
    echo "    (Removed settings.txt from the shared folder; it's kept in appdata.)"
fi

sleep 12
say "Last lines from the bot:"
docker logs --tail 15 "$NAME" 2>&1
echo
if docker logs "$NAME" 2>&1 | grep -q "Bot started"; then
    echo "=========================================================="
    echo "  DONE! Open Telegram, find your bot, and send /start"
    echo "=========================================================="
else
    echo "The bot did not say 'Bot started'. Copy the lines above and send them to Claude."
fi
