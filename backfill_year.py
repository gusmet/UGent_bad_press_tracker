import calendar
import json
import os
import re
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

import feedparser
from google import genai
from google.genai import types
import socket
socket.setdefaulttimeout(30)

DATA_FILE = "data/status.json"
BACKUP_FILE = "data/status.backup.json"
MODELS_TO_TRY = ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]

START_DATE = datetime(2025, 12, 14, tzinfo=timezone.utc)
END_DATE = datetime(2026, 9, 18, tzinfo=timezone.utc)
WINDOW_DAYS = 14
EVENT_MATCH_WINDOW_DAYS = 21
RSS_SLEEP_SECONDS = 2
LLM_SLEEP_SECONDS = 5

BLOCKED_MARKERS = [
    "zatte nonkels",
    "nachtelijke livestream",
    "gemakkelijkste meerkeuze-examen",
    "optie a",
    "tscheldt",
    "het beleg van antwerpen",
    "de raaskalderij",
]


def clean_json_loads(raw_text):
    cleaned = re.sub(r",\s*([\]}])", r"\1", raw_text)
    return json.loads(cleaned)


def parse_iso(date_str):
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def extract_source(entry):
    source_obj = getattr(entry, "source", None)
    if isinstance(source_obj, dict) and source_obj.get("title"):
        return source_obj["title"]
    if hasattr(source_obj, "title") and source_obj.title:
        return source_obj.title
    title = getattr(entry, "title", "")
    if " - " in title:
        return title.rsplit(" - ", 1)[-1].strip()
    return "Unknown"


def fetch_window_articles(win_start, win_end, existing_urls, existing_titles):
    after_str = win_start.strftime("%Y-%m-%d")
    before_str = win_end.strftime("%Y-%m-%d")
    query = f'("Universiteit Gent" OR "UGent") after:{after_str} before:{before_str}'
    encoded_q = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded_q}&hl=nl-BE&gl=BE&ceid=BE:nl"

    feed = feedparser.parse(url)
    articles = []

    # Allow a 1-day buffer around window boundaries for timezone offsets
    min_dt = win_start - timedelta(days=1)
    max_dt = win_end + timedelta(days=1)

    for entry in feed.entries:
        link = (getattr(entry, "link", "") or "").strip()
        title = (getattr(entry, "title", "") or "").strip()
        if not link or not title:
            continue

        if link in existing_urls or title.lower() in existing_titles:
            continue

        lower_title = title.lower()
        if any(marker in lower_title for marker in BLOCKED_MARKERS):
            continue

        pub_tuple = getattr(entry, "published_parsed", None)
        if not pub_tuple:
            continue

        try:
            pub_dt = datetime.fromtimestamp(calendar.timegm(pub_tuple), tz=timezone.utc)
        except Exception:
            continue

        # Reject stray archive results outside the requested date window
        if pub_dt < min_dt or pub_dt > max_dt:
            continue

        articles.append({
            "date": pub_dt.isoformat(),
            "source": extract_source(entry),
            "title": title,
            "url": link,
        })

    articles.sort(key=lambda a: a["date"])
    return articles


def get_prior_window_events(events, win_start):
    cutoff = win_start - timedelta(days=EVENT_MATCH_WINDOW_DAYS)
    recent = []
    for evt in events:
        ref_dt = parse_iso(evt.get("last_updated") or evt.get("first_seen"))
        if ref_dt and cutoff <= ref_dt <= win_start + timedelta(days=WINDOW_DAYS):
            recent.append(evt)
    return recent


def evaluate_window_batch(client, window_articles, recent_events, win_start, win_end):
    existing_context = (
        "\n".join(
            f'- event_id: "{e["event_id"]}" | sentiment: "{e["sentiment"]}" | first_seen: "{e["first_seen"][:10]}" | summary: "{e["summary"]}"'
            for e in recent_events
        )
        if recent_events
        else "None"
    )

    indexed_lines = "\n".join(
        f'{idx}: [{a["date"][:10]}] ({a["source"]}) {a["title"]}'
        for idx, a in enumerate(window_articles)
    )

    prompt = f"""
You are an objective media auditor backfilling historical institutional press coverage of Ghent University (UGent) for the window {win_start.strftime("%Y-%m-%d")} to {win_end.strftime("%Y-%m-%d")}.

TASKS:
1. Review all candidate articles below (indices 0 to {len(window_articles) - 1}).
2. IGNORE all neutral articles, routine scientific/research findings, professors acting as external media commentators, sports, routine announcements, satire/parody sites, and historical retrospectives. Do not include ignored indices in "groups".
3. For genuine institutional "negative" (bad press) or "positive" (institutional good press) articles, group articles covering the EXACT SAME underlying news event into clusters inside "groups".
4. If a cluster continues one of the RECENT EVENTS listed below (same sentiment and same underlying story), set "matched_event_id" to that exact event_id. Otherwise set "matched_event_id" to null.
5. For "negative" groups, assign severity: "low", "medium", or "high". For "positive" groups, set severity to null.

SENTIMENT RULES:
- "negative": Institutional crises, governance/rectorate disputes, financial deficits, infrastructure failures (asbestos, overcrowding, cinema lectures), student council (GSR) or union grievances, protests/occupations, hazing (doop) scandals, staff/student misconduct, or scientific integrity investigations.
- "positive": Significant institutional honours, major international university ranking gains, prestigious large-scale funding/ERC institutional wins, major campus sustainability/welfare milestones, or broad public praise for UGent policy.

SEVERITY RUBRIC (for "negative" only):
- "low": Minor operational friction, isolated administrative hiccups, localised complaints, or low-impact student grievances.
- "medium": Notable infrastructure failures, formal GSR/union criticisms, protests, or moderate reputational embarrassment.
- "high": Major governance crises, executive scandals, serious staff/student misconduct, legal/safety hazards, systemic academic integrity breaches, or national front-page controversies.

RECENT EVENTS (for cross-window merging):
{existing_context}

CANDIDATE ARTICLES:
{indexed_lines}

Respond strictly with a single JSON object:
{{
  "groups": [
    {{
      "matched_event_id": "existing_event_id_or_null",
      "sentiment": "negative" | "positive",
      "severity": "low" | "medium" | "high" | null,
      "summary": "Concise 8-15 word neutral summary of the underlying event",
      "indices": [0, 3]
    }}
  ]
}}
"""

    for model_name in MODELS_TO_TRY:
        for attempt in range(1, 4):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json"
                    ),
                )
                parsed = json.loads(response.text)
                if isinstance(parsed, list):
                    parsed = parsed[0] if parsed else {}
                if isinstance(parsed, dict) and isinstance(parsed.get("groups"), list):
                    return parsed["groups"]
            except Exception as e:
                err_msg = str(e)
                if any(code in err_msg for code in ("503", "504", "UNAVAILABLE", "DEADLINE_EXCEEDED", "429")):
                    wait = attempt * 5
                    print(f"  [{model_name} attempt {attempt}] Busy. Waiting {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                else:
                    print(f"  Error on {model_name}: {e}", file=sys.stderr)
                    break

    print("  WARNING: All models failed for this window; skipping window.", file=sys.stderr)
    return []


def recalculate_longest_streak(data):
    neg_dates = sorted(
        dt
        for e in data.get("events", [])
        if e.get("sentiment") == "negative"
        for dt in [parse_iso(e.get("first_seen"))]
        if dt is not None
    )
    max_streak = data.get("longest_streak_days", 0)
    for i in range(1, len(neg_dates)):
        gap = (neg_dates[i] - neg_dates[i - 1]).days
        if gap > max_streak:
            max_streak = gap
    data["longest_streak_days"] = max_streak


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("FATAL: GEMINI_API_KEY environment variable missing.", file=sys.stderr)
        sys.exit(1)

    if not os.path.exists(DATA_FILE):
        print(f"FATAL: {DATA_FILE} not found.", file=sys.stderr)
        sys.exit(1)

    with open(DATA_FILE, "r", encoding="utf-8") as f:
        raw_orig = f.read()

    data = clean_json_loads(raw_orig)
    data.setdefault("events", [])
    data.setdefault("processed_ids", [])

    # Write backup before modifying anything
    with open(BACKUP_FILE, "w", encoding="utf-8") as f:
        f.write(raw_orig)

    existing_urls = set()
    existing_titles = set()
    for evt in data["events"]:
        for art in evt.get("articles", []):
            if art.get("url"):
                existing_urls.add(art["url"].strip())
            if art.get("title"):
                existing_titles.add(art["title"].strip().lower())

    client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=60_000),
        )
    event_map = {e["event_id"]: e for e in data["events"]}
    severity_rank = {"low": 1, "medium": 2, "high": 3}

    total_created = 0
    total_merged = 0
    cursor = START_DATE

    while cursor < END_DATE:
        win_end = min(cursor + timedelta(days=WINDOW_DAYS), END_DATE)
        print(f"\n=== Window {cursor.strftime('%Y-%m-%d')} -> {win_end.strftime('%Y-%m-%d')} ===")

        window_articles = fetch_window_articles(cursor, win_end, existing_urls, existing_titles)
        print(f"  Fetched {len(window_articles)} candidate articles.")
        time.sleep(RSS_SLEEP_SECONDS)

        if not window_articles:
            cursor = win_end
            continue

        recent_events = get_prior_window_events(data["events"], cursor)
        groups = evaluate_window_batch(client, window_articles, recent_events, cursor, win_end)

        used_indices = set()
        for grp in groups:
            sentiment = grp.get("sentiment")
            if sentiment not in ("negative", "positive"):
                continue

            valid_indices = [
                i for i in grp.get("indices", [])
                if isinstance(i, int) and 0 <= i < len(window_articles) and i not in used_indices
            ]
            if not valid_indices:
                continue
            used_indices.update(valid_indices)

            grp_articles = sorted((window_articles[i] for i in valid_indices), key=lambda a: a["date"])
            for a in grp_articles:
                existing_urls.add(a["url"])
                existing_titles.add(a["title"].lower())

            matched_id = grp.get("matched_event_id")
            if matched_id in ("null", "None", ""):
                matched_id = None

            sev = grp.get("severity")
            if sentiment == "negative":
                sev = sev if sev in severity_rank else "medium"
            else:
                sev = None

            if matched_id and matched_id in event_map and event_map[matched_id]["sentiment"] == sentiment:
                target = event_map[matched_id]
                target.setdefault("articles", []).extend(grp_articles)
                target["articles"].sort(key=lambda a: a["date"])
                target["first_seen"] = target["articles"][0]["date"]
                target["last_updated"] = target["articles"][-1]["date"]
                if sentiment == "negative" and severity_rank[sev] > severity_rank.get(target.get("severity"), 1):
                    target["severity"] = sev
                total_merged += len(grp_articles)
                print(f"  [MERGED {len(grp_articles)} articles] -> {matched_id}")
            else:
                first_seen = grp_articles[0]["date"]
                last_updated = grp_articles[-1]["date"]
                new_evt = {
                    "event_id": f"evt_{first_seen[:10].replace('-', '')}_{uuid.uuid4().hex[:6]}",
                    "sentiment": sentiment,
                    "severity": sev,
                    "summary": grp.get("summary") or grp_articles[0]["title"],
                    "first_seen": first_seen,
                    "last_updated": last_updated,
                    "articles": grp_articles,
                }
                data["events"].append(new_evt)
                event_map[new_evt["event_id"]] = new_evt
                total_created += 1
                print(f"  [CREATED {sentiment}/{sev}] ({len(grp_articles)} articles) {new_evt['summary']}")

        time.sleep(LLM_SLEEP_SECONDS)
        cursor = win_end

    # Sort newest-first and sync backwards-compatible top-level keys
    data["events"].sort(key=lambda e: e.get("first_seen", ""), reverse=True)
    recalculate_longest_streak(data)

    neg_events = [e for e in data["events"] if e.get("sentiment") == "negative"]
    if neg_events:
        latest_neg = neg_events[0]
        latest_art = latest_neg["articles"][-1] if latest_neg.get("articles") else {}
        data["last_incident_date"] = latest_neg["first_seen"]
        data["last_incident_title"] = latest_art.get("title", latest_neg.get("summary", ""))
        data["last_incident_url"] = latest_art.get("url", "")

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(f"\nDone. Created {total_created} events, merged {total_merged} articles. Total events: {len(data['events'])}")


if __name__ == "__main__":
    main()
