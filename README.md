# Seattle Events Bot

A personal Telegram bot that collects local Seattle events (venue calendars, web pages,
Instagram/Facebook via Apify), uses Claude to read them, and answers `/today`, `/weekend`, etc.
filtered by neighborhood and interest. Runs as one Docker container on Unraid.

- First install: fill `settings.example.txt`, save it as `settings.txt` next to `install.sh`, run `bash install.sh` on the server.
- Updates: the Unraid User Script `update-events-bot` downloads this repo and re-runs `install.sh`. Settings and events stay in `/mnt/user/appdata/seattle-events-bot`.

No keys or personal settings are stored in this repository.
