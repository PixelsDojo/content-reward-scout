# Content Rewards Scout (Railway)

Small always-on (or cron) service that stays logged into Content Rewards, scans for campaigns matching your five buckets, and sends the matches to Telegram.

## What it does
- Opens contentrewards.com with a persistent browser profile (login cookies survive restarts).
- Scans the Discover board + dashboard/joined area.
- Matches titles/text against: Side Eye Gaming, Lizzyland, Toy Box, Boxabl, Kim Constable.
- Sends a Telegram message per match (title, buckets, URL).
- Writes `/data/last-scout.json` for debugging.

## Railway setup
1. Create a new Railway project from this folder (or push to GitHub and deploy from repo).
2. Attach a **Volume** and mount it at `/data`.
3. Set environment variables:
   - `TELEGRAM_BOT_TOKEN` — from @BotFather
   - `TELEGRAM_CHAT_ID` — your personal chat ID (or a group)
4. Deploy. First run will have an empty profile.
5. One-time login: use Railway shell / console to open the browser context, or inject cookies into the volume. After that the profile persists.

## Cron
`railway.toml` is set to run at 06:00, 12:00 and 18:00 UTC. Change the schedule as you like. On Free plan the service sleeps when idle; Hobby is more reliable for cron.

## Notes
- Selectors are best-effort. If the site layout changes, update the `query_selector_all` lines in `scout.py`.
- The first version sends the campaign URL. Full brief extraction can be added once the login works and you see the real page structure.
- Phone Hermes can later watch the Telegram messages or the JSON file.

## Local test (optional)
```bash
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
python scout.py
```
