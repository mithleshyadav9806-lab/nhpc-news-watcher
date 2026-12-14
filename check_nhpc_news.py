"""
Watches https://nhpc.gov.np/news for new notices and sends a free push
notification (via ntfy.sh) for each one.

How "new" is decided: every notice link looks like /news/<number>. The
numeric ID is unique, so we remember every ID we've ever seen in
nhpc_state.json and notify only for IDs we haven't seen. (Titles are NOT
used because NHPC re-uses the same title many times.)

The GitHub Actions workflow commits nhpc_state.json back after every run.
"""

import json
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup

URL = "https://nhpc.gov.np/news"
BASE = "https://nhpc.gov.np/news/"
STATE_FILE = "nhpc_state.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

# Notices whose title contains any of these get a high-priority alert.
# Everything else still notifies, just at normal priority. Edit freely.
PRIORITY_KEYWORDS = [
    "result", "admit card", "admitcard", "routine", "schedule",
    "exam center", "application", "syllabus", "time table", "timetable",
    "नतिजा", "परिणाम", "समय तालिका", "प्रवेश पत्र",
]

# More than this many new notices in one run -> one summary notification
MAX_INDIVIDUAL_ALERTS = 5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

NEWS_HREF_RE = re.compile(r"/news/(\d+)/?$")
DATE_RE = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------
# Fetch + parse
# ---------------------------------------------------------------------
def fetch_html():
    for attempt in range(1, 4):
        try:
            resp = requests.get(URL, headers=HEADERS, timeout=30)
            resp.raise_for_status()
            return resp.content
        except requests.exceptions.RequestException as e:
            print(f"Fetch attempt {attempt}/3 failed: {e}")
            if attempt < 3:
                time.sleep(5 * attempt)
    print("Site unreachable this run. Skipping, will retry next run.")
    return None


def _news_id(href):
    m = NEWS_HREF_RE.search(href.split("#")[0].split("?")[0])
    return int(m.group(1)) if m else None


def find_date(link):
    """Best-effort: look in the link's nearby wrapper for a date like 'dec 13, 2026'."""
    node = link
    for _ in range(4):
        node = node.parent
        if node is None:
            break
        ids = {_news_id(a["href"]) for a in node.find_all("a", href=True)}
        ids.discard(None)
        if len(ids) > 1:  # reached a container holding many notices
            break
        m = DATE_RE.search(node.get_text(" ", strip=True))
        if m:
            return m.group(0)
    return ""


def parse_items(html):
    soup = BeautifulSoup(html, "html.parser")
    items = {}
    for a in soup.find_all("a", href=True):
        nid = _news_id(a["href"])
        if nid is None:
            continue
        text = " ".join(a.get_text(" ", strip=True).split())
        if not text or text.lower() == "read more":
            continue
        item = items.setdefault(
            nid, {"id": nid, "title": text, "url": f"{BASE}{nid}", "date": ""}
        )
        if len(text) > len(item["title"]):  # ticker may truncate; keep longest
            item["title"] = text
        if not item["date"]:
            item["date"] = find_date(a)
    return items


# ---------------------------------------------------------------------
# State
# ---------------------------------------------------------------------
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def save_state(ids):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"seen_ids": sorted(ids)}, f, indent=2)


# ---------------------------------------------------------------------
# Notifications (JSON publish => emoji / Nepali text are safe)
# ---------------------------------------------------------------------
def is_priority(title):
    t = title.lower()
    return any(k in t for k in PRIORITY_KEYWORDS)


def ntfy(title, message, click=None, priority=3, tags=None):
    payload = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags or [],
    }
    if click:
        payload["click"] = click
    try:
        r = requests.post("https://ntfy.sh", json=payload, timeout=15)
        r.raise_for_status()
        return True
    except requests.exceptions.RequestException as e:
        print(f"ntfy send failed: {e}")
        return False


def notify(new_items):
    """Returns the set of IDs that were NOT delivered (so they retry next run)."""
    failed = set()

    if len(new_items) > MAX_INDIVIDUAL_ALERTS:
        lines = [f"- {i['title']}" for i in new_items]
        ok = ntfy(
            f"{len(new_items)} new NHPC notices",
            "\n".join(lines),
            click=URL,
            priority=4 if any(is_priority(i["title"]) for i in new_items) else 3,
            tags=["loudspeaker"],
        )
        if not ok:
            failed.update(i["id"] for i in new_items)
        return failed

    for item in new_items:
        important = is_priority(item["title"])
        message = item["title"] + (f"\n{item['date']}" if item["date"] else "")
        ok = ntfy(
            "NHPC: important notice" if important else "NHPC: new notice",
            message,
            click=item["url"],
            priority=4 if important else 3,
            tags=["dart"] if important else ["loudspeaker"],
        )
        if not ok:
            failed.add(item["id"])
    return failed


# ---------------------------------------------------------------------
def main():
    html = fetch_html()
    if html is None:
        sys.exit(0)

    items = parse_items(html)
    if not items:
        print("Warning: no notices parsed. Site structure may have changed.")
        sys.exit(0)

    current_ids = set(items)
    state = load_state()

    if state is None:
        save_state(current_ids)
        print(f"First run: recorded {len(current_ids)} existing notices, no notification sent.")
        return

    seen = set(state.get("seen_ids", []))
    new_items = sorted((items[i] for i in current_ids - seen), key=lambda x: x["id"])

    if not new_items:
        print("No new notices.")
        save_state(seen | current_ids)
        return

    print(f"Found {len(new_items)} new notice(s):")
    for it in new_items:
        print(f"  [{it['id']}] {it['title']}")

    if not NTFY_TOPIC:
        print("ERROR: NTFY_TOPIC secret is not set; not marking notices as seen.")
        sys.exit(1)

    failed = notify(new_items)
    # Undelivered notices stay "unseen" so the next run retries them.
    save_state((seen | current_ids) - failed)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
