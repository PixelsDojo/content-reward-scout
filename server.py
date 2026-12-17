"""Content Rewards scout: small on-demand web service (Railway, app sleeping on).

Endpoints (all except /health need the SCOUT_TOKEN, as "Authorization: Bearer <token>" or ?token=):
  GET  /health            -> ok
  POST /daily             -> start the daily scan in the background (joined status + new matches)
  POST /brief             -> start a brief fetch; JSON {"campaign": "<name or url>"} or ?campaign=
  GET  /status            -> last job results
  GET  /debug?url=...     -> page text + links (for fixing selectors)
Results go to GitHub (branch DATA_BRANCH, default "data"): data/today.json and briefs/<slug>.md
"""
import base64
import hmac
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from playwright.sync_api import sync_playwright

BASE = "https://contentrewards.com"
PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "/data/browser-profile"))
STATE_DIR = Path(os.getenv("STATE_DIR", "/data"))
TOKEN = os.getenv("SCOUT_TOKEN", "")
GH_TOKEN = os.getenv("GITHUB_TOKEN", "")
GH_REPO = os.getenv("DATA_REPO", "PixelsDojo/content-reward-scout")
GH_BRANCH = os.getenv("DATA_BRANCH", "data")
DISCORD = os.getenv("DISCORD_WEBHOOK_URL", "")
JOINED_URL = os.getenv("JOINED_URL", BASE + "/c/campaigns")
DISCOVER_URL = os.getenv("DISCOVER_URL", BASE + "/c/discover")

# Tight bucket rules: regexes on word boundaries. "game" alone no longer matches.
BUCKETS = {
    "Side Eye Gaming": [r"\[gaming\]", r"gaming (clipping|campaign)", r"\[steam\]", r"gaming clips?", r"trailer reaction", r"\bgame (trailer|clipping|launch|phase)", r"gameplay", r"game clips?", r"fortnite", r"minecraft", r"roblox",
                        r"call of duty", r"warzone", r"valorant", r"league of legends", r"\bgta\b", r"apex legends",
                        r"counter[- ]strike", r"\bcs2\b", r"rocket league", r"\bfifa\b", r"ea sports fc",
                        r"overwatch", r"genshin", r"pokemon", r"twitch streamer", r"\besports?\b", r"marvel rivals"],
    "Lizzyland": [r"motivation(al)?", r"holistic", r"wellness", r"mindset", r"self[- ]improvement", r"spiritual",
                  r"meditation", r"manifest(ing|ation)?", r"\bbliss\b",
                  r"success", r"entrepreneur(s|ship)?", r"productivity",
                  r"organi[sz]ation(al)?", r"organi[sz](e|es|ed|ing)", r"declutter(ing)?", r"tidying"],
    "Beauty & Health": [r"health", r"healthy", r"fitness", r"\bbeauty\b", r"skin ?care", r"make[- ]?up",
                        r"cosmetics?", r"\badhd\b", r"neurodiver(gent|sity|se)", r"\bautis(m|tic)\b"],
    "Travel": [r"\btravel(s|ing|ling|er|ers)?\b", r"\btrips?\b", r"vacation", r"backpacking"],
    "Trading": [r"\btrading\b", r"\btraders?\b", r"invest(ing|ment|ments|or|ors)?\b", r"crypto", r"forex",
                r"stock market", r"\bstocks\b"],
    "Hopecore": [r"hope ?core"],
    "Toy Box": [r"toy box", r"\btoys?\b", r"\bzuru\b", r"my mini", r"\bmini\b", r"mini brands", r"\bkids\b", r"children", r"\bdolls?\b"],
    "Boxabl": [r"boxabl"],
    "Kim Constable": [r"kim constable", r"kimconstable"],
}

LOCK = threading.Lock()
LAST = {"job": None, "state": "idle"}


def log(*a):
    print("[scout]", *a, flush=True)


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def buckets_for(text):
    t = text.lower()
    return [name for name, pats in BUCKETS.items() if any(re.search(p, t) for p in pats)]


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "campaign"


# ---------- GitHub ----------
def gh(method, path, **kw):
    return requests.request(method, f"https://api.github.com/repos/{GH_REPO}{path}",
                            headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"},
                            timeout=30, **kw)


def gh_ensure_branch():
    r = gh("GET", f"/branches/{GH_BRANCH}")
    if r.status_code == 200:
        return
    main = gh("GET", "/git/ref/heads/main").json()["object"]["sha"]
    gh("POST", "/git/refs", json={"ref": f"refs/heads/{GH_BRANCH}", "sha": main})


def gh_get(path):
    r = gh("GET", f"/contents/{path}", params={"ref": GH_BRANCH})
    if r.status_code != 200:
        return None, None
    j = r.json()
    return base64.b64decode(j["content"]).decode(), j["sha"]


def gh_put(path, text, message):
    if not GH_TOKEN:
        log("no GITHUB_TOKEN; skipping GitHub write of", path)
        return False
    gh_ensure_branch()
    _, sha = gh_get(path)
    body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": GH_BRANCH}
    if sha:
        body["sha"] = sha
    r = gh("PUT", f"/contents/{path}", json=body)
    log("github write", path, r.status_code)
    return r.status_code in (200, 201)


# ---------- Discord ----------
def discord(text):
    if not DISCORD:
        log("Discord not configured:\n" + text)
        return
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for c in chunks:
        try:
            r = requests.post(DISCORD, json={"content": c, "flags": 4}, timeout=15)  # 4 = no link previews
            if not r.ok:
                log("discord error", r.status_code)
        except Exception as e:
            log("discord failed", e)


# ---------- browser helpers ----------
CARDS_JS = r"""
() => {
  const out = []; const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/campaigns/"]')) {
    const href = a.href.split('?')[0].split('#')[0];
    if (!/\/campaigns\/[0-9a-f-]{20,}/i.test(href) || seen.has(href)) continue;
    seen.add(href);
    let el = a, txt = (a.innerText || '').trim();
    for (let i = 0; i < 6 && el.parentElement; i++) {
      const p = el.parentElement;
      const hs = new Set([...p.querySelectorAll('a[href*="/campaigns/"]')].map(x => x.href.split('?')[0].split('#')[0]));
      if (hs.size > 1) break;
      el = p; txt = (p.innerText || '').trim();
    }
    out.push({url: href, text: txt.slice(0, 800)});
  }
  return out;
}
"""


def open_ctx(p):
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR), headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"], viewport={"width": 1280, "height": 1000})


def goto(page, url, wait=3500):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(wait)


def scroll_all(page, rounds=6):
    for _ in range(rounds):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(1200)


def looks_logged_out(page):
    url = page.url.lower()
    if any(k in url for k in ("/login", "/sign-in", "/signin", "/auth")):
        return True
    try:
        txt = page.inner_text("body")[:4000].lower()
    except Exception:
        return False
    return ("sign in" in txt or "log in" in txt) and ("my campaigns" not in txt and "log out" not in txt
                                                      and "logout" not in txt and "sign out" not in txt)


def status_of(text):
    t = text.lower()
    if re.search(r"\b(ended|completed|closed|expired|finished)\b", t):
        return "ended"
    if re.search(r"\bpaused\b", t):
        return "paused"
    return "live"


def budget_of(text):
    text = re.sub(r"[\s\u2066\u2069]+", " ", text)
    m = re.search(r"\$([\d,.]+\s*[kKmM]?)\s*(?:/|of)\s*\$([\d,.]+\s*[kKmM]?)", text)
    if m:
        used, total = money(m.group(1)), money(m.group(2))
        if used is not None and total:
            return "$%s left of $%s" % (format(total - used, ",.0f"), format(total, ",.0f"))
        return m.group(0)
    m = re.search(r"(\$[\d,.]+\s*[kKmM]?)\s*(?:left|remaining|still up for grabs)", text, re.I)
    if m:
        return m.group(0)
    m = re.search(r"(\d{1,3})\s*%\s*(?:paid|used|claimed|spent)", text, re.I)
    return m.group(0) if m else ""


JUNK = re.compile(r"^(#\d+|·|today|yesterday|launched .*|\d+\s*(m|h|d|w|mo|y)( ago)?|[\$\d.,%kKmM /\u2066\u2069]+|live|paused|ended|new|joined|"
                  r"view campaign|pool|.*\bpool|.*/1k( views)?|up to .*)$", re.I)


def name_of(text):
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if "·" in lines:
        rest = [l for l in lines[lines.index("·") + 1:] if not JUNK.match(l)]
        if rest:
            return rest[0][:120]
    rest = [l for l in lines if not JUNK.match(l)]
    return (rest[0] if rest else text[:80])[:120]



def money(v):
    v = v.replace(",", "").replace("$", "").strip()
    mult = 1000 if v[-1:].lower() == "k" else 1_000_000 if v[-1:].lower() == "m" else 1
    try:
        return float(v.rstrip("kKmM")) * mult
    except ValueError:
        return None


def parse_joined(text):
    """Split the 'Your Campaigns' page text into cards (each ends with 'View campaign')."""
    body = text.split("\nChat\n")[0]
    chunks = body.split("\nView campaign")
    cards = []
    for ch in chunks[:-1]:
        lines = [l.strip() for l in ch.split("\n") if l.strip()]
        if "·" not in lines:
            continue
        i = len(lines) - 1 - lines[::-1].index("·")
        creator = lines[i - 1] if i >= 1 else ""
        tag = lines[i - 2] if i >= 2 else ""
        rest = lines[i + 2:]
        title = rest[0] if rest else creator
        nums = rest[1:]
        used = money(nums[0]) if nums and nums[0].startswith("$") else None
        total = money(nums[1].lstrip("/")) if len(nums) > 1 and nums[1].startswith("/$") else None
        rate = next((n for n in nums if "/1k" in n.lower()), "")
        t = tag.lower()
        if "pause" in t:
            status = "paused"
        elif any(k in t for k in ("ended", "complete", "closed", "expired")):
            status = "ended"
        elif used is not None and total and used >= total:
            status = "ended"
        else:
            status = "live"
        left = ""
        if used is not None and total:
            left = "$%s left of $%s" % (format(total - used, ",.0f"), format(total, ",.0f"))
        cards.append({"name": title[:140], "creator": creator, "tag": tag, "status": status, "budget": left,
                      "rate": rate.replace("\u2066", "").replace("\u2069", "")})
    return cards


def resolve_urls(page, cards, urlmap):
    """Joined cards have no links; click 'View campaign' for names not mapped yet (cached in /data/urlmap.json)."""
    for idx, c in enumerate(cards):
        if c["name"] in urlmap:
            continue
        try:
            btn = page.get_by_text("View campaign", exact=True).nth(idx)
            btn.scroll_into_view_if_needed(timeout=5000)
            btn.click(timeout=5000)
            page.wait_for_url(re.compile(r"/campaigns/[0-9a-f-]{20,}"), timeout=15000)
            urlmap[c["name"]] = page.url.split("?")[0]
            page.go_back(wait_until="domcontentloaded")
            page.get_by_text("View campaign", exact=True).first.wait_for(timeout=20000)
            page.wait_for_timeout(800)
        except Exception as e:
            log("could not resolve url for", c["name"], str(e)[:120])
    return urlmap


def gdoc_text(url):
    """Public Google Docs guidelines -> plain text (often where the hidden rules live)."""
    m = re.search(r"docs\.google\.com/document/d/([\w-]+)", url)
    if not m:
        return None
    try:
        r = requests.get(f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt", timeout=30)
        if r.ok and "text/plain" in r.headers.get("content-type", ""):
            return r.text.strip()[:20000]
    except Exception:
        pass
    return None


# ---------- skip list (data/skip.json on the data branch) ----------
def load_skip():
    if GH_TOKEN:
        text, _ = gh_get("data/skip.json")
        if text is not None:
            try:
                data = json.loads(text)
                (STATE_DIR / "skip.json").write_text(json.dumps(data, indent=2))
                return data
            except Exception:
                pass
    return load_json(STATE_DIR / "skip.json", {"skip": []})


def is_skipped(c, skip):
    url = (c.get("url") or "").lower().rstrip("/")
    cid = url.rsplit("/", 1)[-1] if url else ""
    name = (c.get("name") or "").lower().strip()
    for e in skip.get("skip", []):
        if isinstance(e, str):
            e = {"url": e} if ("http" in e or re.fullmatch(r"[0-9a-f-]{20,}", e.lower())) else {"name": e}
        eu = (e.get("url") or "").lower().rstrip("/")
        eid = (e.get("id") or "").lower()
        en = (e.get("name") or "").lower().strip()
        if eu and url and (eu == url or (cid and eu.rsplit("/", 1)[-1] == cid)):
            return True
        if eid and cid and eid == cid:
            return True
        if en and name and en == name:
            return True
    return False


def skip_add(query):
    """Append one campaign (name or url) to data/skip.json."""
    today = load_json(STATE_DIR / "today.json", {"campaigns": []})
    url, name = "", query.strip()
    if query.startswith("http"):
        url, name = query.split("?")[0].rstrip("/"), ""
    q = query.lower().strip()
    for c in today.get("campaigns", []):
        if (url and c.get("url", "").rstrip("/") == url) or (not url and q and q in c.get("name", "").lower()):
            url, name = c.get("url", "") or url, c.get("name", "")
            break
    skip = load_skip()
    entry = {"url": url, "name": name, "added": now_utc()}
    for e in skip.get("skip", []):
        if isinstance(e, dict) and ((url and e.get("url") == url) or (not url and e.get("name", "").lower() == name.lower())):
            return {"skip": "already listed", "entry": entry, "count": len(skip["skip"])}
    skip.setdefault("skip", []).append(entry)
    (STATE_DIR / "skip.json").write_text(json.dumps(skip, indent=2))
    ok = gh_put("data/skip.json", json.dumps(skip, indent=2), "scout: skip " + (name or url))
    return {"skipped": entry, "count": len(skip["skip"]), "github": ok}


# ---------- jobs ----------
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def daily_job():
    started = now_utc()
    prev = load_json(STATE_DIR / "today.json", {"campaigns": []})
    seen = set(load_json(STATE_DIR / "seen.json", []))
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        goto(page, JOINED_URL)
        logged_out = looks_logged_out(page)
        scroll_all(page, 4)
        joined_cards = parse_joined(page.inner_text("body"))
        urlmap = resolve_urls(page, joined_cards, load_json(STATE_DIR / "urlmap.json", {}))
        (STATE_DIR / "urlmap.json").write_text(json.dumps(urlmap, indent=2))
        goto(page, DISCOVER_URL)
        scroll_all(page, 8)
        discover_raw = page.evaluate(CARDS_JS)
        ctx.close()

    campaigns = []
    for c in joined_cards:
        campaigns.append({"name": c["name"], "url": urlmap.get(c["name"], ""), "status": c["status"],
                          "budget": c["budget"], "rate": c["rate"], "creator": c["creator"], "joined": True,
                          "bucket": buckets_for(c["name"] + " " + c["creator"]), "new": False})
    joined_urls = {c["url"] for c in campaigns if c["url"]}
    skip = load_skip()
    new = []
    for c in discover_raw:
        if c["url"] in joined_urls:
            continue
        b = buckets_for(c["text"])
        if not b:
            continue
        item = {"name": name_of(c["text"]), "url": c["url"], "status": status_of(c["text"]),
                "budget": budget_of(c["text"]), "joined": False, "bucket": b, "new": c["url"] not in seen}
        item["skipped"] = is_skipped(item, skip)
        if item["skipped"]:
            item["new"] = False
        campaigns.append(item)
        if item["new"] and item["status"] == "live":
            new.append(item)
    briefs = {c["url"]: c.get("brief") for c in prev.get("campaigns", []) if c.get("brief")}
    for c in campaigns:
        if c["url"] in briefs:
            c["brief"] = briefs[c["url"]]
    seen |= {c["url"] for c in discover_raw}
    (STATE_DIR / "seen.json").write_text(json.dumps(sorted(seen)))

    out = {"scanned_at": started, "logged_in": not logged_out, "joined_count": len(joined_cards),
           "discover_count": len(discover_raw), "campaigns": campaigns}
    (STATE_DIR / "today.json").write_text(json.dumps(out, indent=2))
    gh_put("data/today.json", json.dumps(out, indent=2), f"scout: daily {started}")

    j = [c for c in campaigns if c["joined"]]
    paused = [c for c in j if c["status"] in ("paused", "ended")]
    live = [c for c in j if c["status"] == "live"]

    def line(c):
        extra = f" ({c['budget']})" if c.get("budget") else ""
        b = f" [{', '.join(c['bucket'])}]" if c.get("bucket") else ""
        return f"- {c['name']}{b}{extra}: {c['url']}"
    msg = [f"**Content Rewards digest** {started}"]
    if logged_out:
        msg.append(":warning: Not logged in. The saved login has expired; Lizzy needs to sign in again.")
    msg.append(f"\n**New ({len(new)})**")
    msg += [line(c) for c in new[:15]] or ["- none"]
    if len(new) > 15:
        msg.append(f"- +{len(new) - 15} more in data/today.json")
    msg.append(f"\n**Paused / ended ({len(paused)})**")
    msg += [line(c) + f" [{c['status']}]" for c in paused] or ["- none"]
    msg.append(f"\n**Still live ({len(live)})**")
    msg += [line(c) for c in live] or ["- none"]
    discord("\n".join(msg))
    return {"logged_in": not logged_out, "joined": len(j), "paused_or_ended": len(paused), "live": len(live),
            "new": len(new), "discover_seen": len(discover_raw)}


def brief_job(query):
    today = load_json(STATE_DIR / "today.json", {"campaigns": []})
    url, name = None, query
    if query.startswith("http"):
        url = query.split("?")[0]
    else:
        q = query.lower().strip()
        for c in today.get("campaigns", []):
            if q in c["name"].lower():
                url, name = c["url"], c["name"]
                break
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if not url:
            goto(page, JOINED_URL)
            scroll_all(page, 3)
            for c in page.evaluate(CARDS_JS):
                if query.lower() in c["text"].lower():
                    url, name = c["url"], name_of(c["text"])
                    break
        if not url:
            ctx.close()
            return {"error": f"campaign not found: {query}"}
        goto(page, url, wait=5000)
        logged_out = looks_logged_out(page)
        title = page.title()
        # open any tabs/sections that hide the brief or rules
        for label in ("Show more", "Read more"):
            try:
                el = page.get_by_text(label, exact=True).first
                if el.count() and el.is_visible():
                    el.click(timeout=2000)
                    page.wait_for_timeout(1200)
            except Exception:
                pass
        text = page.inner_text("body")
        links = page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => [a.innerText.trim().slice(0,80), a.href])")
        ctx.close()
    if not name or name.startswith("http"):
        name = name_of(text) if not title else title.split("|")[0].strip()
    ext = [(t, h) for t, h in links if "contentrewards.com" not in h and not h.startswith("javascript")]
    body = text.split("\nTop clippers")[0]
    if "All campaigns" in body:
        body = body.split("All campaigns", 1)[1]
    text = body
    docs = [(t, gdoc_text(h)) for t, h in ext if "docs.google.com/document" in h]
    slug = slugify(name)
    md = [f"# {name}", "", f"- URL: {url}", f"- Fetched: {now_utc()}", f"- Logged in: {not logged_out}",
          f"- Status: {status_of(text)}", f"- Budget: {budget_of(text) or 'not shown'}", "",
          "## Links on the page (footage, sounds, docs)"]
    md += [f"- {t or 'link'}: {h}" for t, h in dict((h, (t, h)) for t, h in ext).values()] or ["- none found"]
    md += ["", "## Campaign page (brief, payout, budget)", "", text.strip()]
    for t, d in docs:
        md += ["", f"## Doc: {t or 'linked doc'}", "", d or "(could not read: not shared publicly)"]
    path = f"briefs/{slug}.md"
    gh_put(path, "\n".join(md), f"scout: brief {slug}")
    found = False
    for c in today.get("campaigns", []):
        if c["url"] == url:
            c["brief"] = path
            found = True
    if not found:
        today.setdefault("campaigns", []).append({"name": name, "url": url, "status": status_of(text),
                                                  "budget": budget_of(text), "joined": True,
                                                  "bucket": buckets_for(text), "new": False, "brief": path})
    (STATE_DIR / "today.json").write_text(json.dumps(today, indent=2))
    gh_put("data/today.json", json.dumps(today, indent=2), f"scout: brief {slug} added")
    return {"logged_in": not logged_out, "brief": path, "url": url, "chars": len(text), "links": len(ext)}


def debug_page(url, shot=False):
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        goto(page, url)
        scroll_all(page, 2)
        res = {"url": page.url, "title": page.title(), "logged_out_guess": looks_logged_out(page),
               "text": page.inner_text("body")[:15000], "cards": page.evaluate(CARDS_JS)[:60],
               "links": page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => [a.innerText.trim().slice(0,60), a.href]).slice(0,150)")}
        if shot:
            res["png_b64"] = base64.b64encode(page.screenshot(full_page=False)).decode()
        ctx.close()
    return res


def run_job(kind, fn, *args):
    try:
        LAST.update(job=kind, state="running", started=now_utc(), result=None)
        res = fn(*args)
        LAST.update(state="done", finished=now_utc(), result=res)
        log(kind, "done", json.dumps(res))
    except Exception as e:
        LAST.update(state="error", finished=now_utc(), result={"error": str(e)})
        log(kind, "error", traceback.format_exc())
    finally:
        (STATE_DIR / "last-job.json").write_text(json.dumps(LAST, indent=2))
        LOCK.release()


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self, qs):
        got = self.headers.get("Authorization", "").removeprefix("Bearer ").strip() or qs.get("token", [""])[0]
        return bool(TOKEN) and hmac.compare_digest(got, TOKEN)

    def log_message(self, fmt, *a):  # keep tokens out of logs
        log(self.command, urlparse(self.path).path, a[1] if len(a) > 1 else "")

    def _route(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/health":
            return self._send(200, {"ok": True})
        if not self._authed(qs):
            return self._send(401, {"error": "unauthorized"})
        body = {}
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
        if u.path == "/skip":
            if self.command != "POST":
                return self._send(405, {"error": "use POST"})
            q = (body.get("campaign") or qs.get("campaign", [""])[0]).strip()
            if not q:
                return self._send(400, {"error": "give campaign name or url"})
            if not LOCK.acquire(blocking=False):
                return self._send(409, {"error": "busy", "job": LAST.get("job")})
            try:
                res = skip_add(q)
                log("skip", json.dumps(res))
                return self._send(200, res)
            except Exception as e:
                return self._send(500, {"error": str(e)})
            finally:
                LOCK.release()
        if u.path == "/status":
            return self._send(200, load_json(STATE_DIR / "last-job.json", LAST))
        if u.path in ("/daily", "/brief", "/debug"):
            if not LOCK.acquire(blocking=False):
                return self._send(409, {"error": "busy", "job": LAST.get("job")})
            if u.path == "/debug":
                try:
                    return self._send(200, debug_page(qs.get("url", [BASE])[0], qs.get("shot", ["0"])[0] == "1"))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                finally:
                    LOCK.release()
            if u.path == "/daily":
                threading.Thread(target=run_job, args=("daily", daily_job), daemon=True).start()
                return self._send(202, {"started": "daily"})
            q = body.get("campaign") or qs.get("campaign", [""])[0]
            if not q:
                LOCK.release()
                return self._send(400, {"error": "give campaign name or url"})
            threading.Thread(target=run_job, args=("brief", brief_job, q), daemon=True).start()
            return self._send(202, {"started": "brief", "campaign": q})
        return self._send(404, {"error": "not found"})

    do_GET = _route
    do_POST = _route


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    log("listening on", port, "token set:", bool(TOKEN), "github:", bool(GH_TOKEN))
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
