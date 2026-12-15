import os
import json
import asyncio
from datetime import datetime
from pathlib import Path

import requests
from playwright.async_api import async_playwright
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "/data/browser-profile"))
BASE_URL = "https://contentrewards.com"

# Your five fixed buckets — keywords that should match campaign titles/descriptions
BUCKETS = [
    {"name": "Side Eye Gaming", "keywords": ["side eye", "gaming", "game"]},
    {"name": "Lizzyland", "keywords": ["lizzyland", "motivation", "health", "wellness"]},
    {"name": "Toy Box", "keywords": ["toy box", "toys", "kids", "children"]},
    {"name": "Boxabl", "keywords": ["boxabl"]},
    {"name": "Kim Constable", "keywords": ["kim constable", "kimconstable"]},
]

def send_telegram(text: str, parse_mode: str = "Markdown"):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram not configured — printing instead:")
        print(text)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text[:4000],  # Telegram limit
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        if not r.ok:
            print("Telegram error:", r.text)
    except Exception as e:
        print("Telegram send failed:", e)

async def extract_campaigns(page):
    """Best-effort extraction from Discover and joined campaigns. Adjust selectors if the site changes."""
    campaigns = []
    try:
        # Public Discover board
        await page.goto(f"{BASE_URL}/c/discover", wait_until="networkidle", timeout=45000)
        await page.wait_for_timeout(3000)

        # Try common card/list selectors — update if needed after first run
        cards = await page.query_selector_all("a[href*='/c/'], [data-testid*='campaign'], .campaign-card, article")
        seen = set()
        for card in cards[:40]:  # limit for first version
            try:
                title = (await card.inner_text())[:200].strip()
                href = await card.get_attribute("href") or ""
                if not href or href in seen:
                    continue
                seen.add(href)
                full_url = href if href.startswith("http") else BASE_URL + href
                campaigns.append({
                    "title": title.split("\n")[0][:120],
                    "url": full_url,
                    "source": "discover",
                    "raw_text": title,
                })
            except Exception:
                continue
    except Exception as e:
        print("Discover scan error:", e)

    # Also try the user's joined / my campaigns page if logged in
    try:
        await page.goto(f"{BASE_URL}/dashboard", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        # Look for joined campaigns
        joined_links = await page.query_selector_all("a[href*='/c/']")
        for link in joined_links[:20]:
            try:
                href = await link.get_attribute("href") or ""
                title = (await link.inner_text())[:120].strip()
                if href and title and href not in seen:
                    seen.add(href)
                    full_url = href if href.startswith("http") else BASE_URL + href
                    campaigns.append({
                        "title": title,
                        "url": full_url,
                        "source": "joined",
                        "raw_text": title,
                    })
            except Exception:
                continue
    except Exception as e:
        print("Joined scan error (may not be logged in yet):", e)

    return campaigns

def match_buckets(campaign):
    text = (campaign.get("title", "") + " " + campaign.get("raw_text", "")).lower()
    matched = []
    for bucket in BUCKETS:
        if any(kw.lower() in text for kw in bucket["keywords"]):
            matched.append(bucket["name"])
    return matched

async def main():
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")

    async with async_playwright() as p:
        browser = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            viewport={"width": 1280, "height": 800},
        )
        page = await browser.new_page()

        # Optional: if you drop cookies.json into the volume it can be loaded here
        # For first run, the persistent profile starts empty — log in once via Railway shell or inject cookies.

        campaigns = await extract_campaigns(page)
        await browser.close()

    for c in campaigns:
        matched = match_buckets(c)
        if matched:
            c["matched_buckets"] = matched
            results.append(c)

    if not results:
        send_telegram(f"*Content Rewards Scout* — {now}\n\nNo matching campaigns found in this run.\n(Login may still be needed — check Railway logs.)")
        print("No matches.")
        return

    # Send a summary + each match
    summary = f"*Content Rewards Scout* — {now}\n\nFound *{len(results)}* matching campaign(s):\n"
    for c in results:
        summary += f"• {c['title'][:80]} → {', '.join(c['matched_buckets'])}\n"
    send_telegram(summary)

    for c in results:
        msg = (
            f"*{c['title'][:100]}*\n"
            f"Buckets: {', '.join(c['matched_buckets'])}\n"
            f"Source: {c['source']}\n"
            f"URL: {c['url']}\n\n"
            f"_Open the URL while logged in to grab the full brief and asset links._"
        )
        send_telegram(msg)

    # Also write a JSON file for debugging / phone Hermes later
    out = Path("/data/last-scout.json")
    out.write_text(json.dumps({"scanned_at": now, "matches": results}, indent=2))
    print(f"Wrote {len(results)} matches to {out}")

if __name__ == "__main__":
    asyncio.run(main())
