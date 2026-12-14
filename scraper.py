import calendar
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import feedparser
from google import genai
from google.genai import types

DATA_FILE = "data/status.json"
RSS_FEED_URL = (
    'https://news.google.com/rss/search?'
    'q="Universiteit+Gent"+OR+"UGent"&hl=nl-BE&gl=BE&ceid=BE:nl&scoring=n'
)
MODELS_TO_TRY = ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
RETENTION_DAYS = 365
EVENT_MATCH_WINDOW_DAYS = 21
MAX_PROCESSED_IDS = 2000


def load_data():
    if not os.path.exists(DATA_FILE):
        return {
            "last_checked_date": datetime.now(timezone.utc).isoformat(),
            "longest_streak_days": 0,
            "events": [],
            "processed_ids": [],
        }

    with open(DATA_FILE, "r", encoding="utf-8") as f:
        raw_text = f.read()

    # Strip illegal trailing commas before ] or }
    cleaned_text = re.sub(r",\s*([\]}])", r"\1", raw_text)

    try:
        data = json.loads(cleaned_text)
    except json.JSONDecodeError as err:
        print(f"FATAL: Corrupt JSON in {DATA_FILE}: {err}", file=sys.stderr)
        sys.exit(1)

    data.setdefault("events", [])
    data.setdefault("processed_ids", [])
    data.setdefault("longest_streak_days", 0)
    return data


def save_data(data):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=RETENTION_DAYS)

    # Prune events older than 365 days
    retained_events = []
    for evt in data.get("events", []):
        try:
            evt_dt = datetime.fromisoformat(evt["first_seen"])
            if evt_dt >= cutoff:
                retained_events.append(evt)
        except Exception:
            retained_events.append(evt)

    # Sort newest first by first_seen
    retained_events.sort(key=lambda e: e.get("first_seen", ""), reverse=True)
    data["events"] = retained_events
    data["processed_ids"] = data.get("processed_ids", [])[-MAX_PROCESSED_IDS:]
    data["last_checked_date"] = now.isoformat()

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def is_recent_article(entry, max_days=3):
    now = datetime.now(timezone.utc)
    pub_tuple = getattr(entry, "published_parsed", None)
    if pub_tuple:
        try:
            pub_dt = datetime.fromtimestamp(calendar.timegm(pub_tuple), tz=timezone.utc)
            if now - pub_dt > timedelta(days=max_days):
                print(f"[ARCHIVE BLOCKED] Old pubDate ({pub_dt.strftime('%Y-%m-%d')}): '{entry.title}'")
                return False
        except Exception as e:
            print(f"Error parsing date for {getattr(entry, 'title', 'unknown')}: {e}")

    text_corpus = f"{getattr(entry, 'title', '')} {getattr(entry, 'summary', '')}"
    past_year_match = re.search(r"\b(201[0-9]|202[0-5])\b", text_corpus)
    if past_year_match:
        print(f"[ARCHIVE BLOCKED] Past year {past_year_match.group(0)} in: '{entry.title}'")
        return False

    lower_corpus = text_corpus.lower()
    archive_markers = [
        "zatte nonkels",
        "nachtelijke livestream",
        "gemakkelijkste meerkeuze-examen",
        "optie a",
    ]
    for marker in archive_markers:
        if marker in lower_corpus:
            print(f"[ARCHIVE BLOCKED] Legacy marker '{marker}': '{entry.title}'")
            return False

    return True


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


def get_recent_events_for_matching(events):
    cutoff = datetime.now(timezone.utc) - timedelta(days=EVENT_MATCH_WINDOW_DAYS)
    recent = []
    for evt in events:
        try:
            # Match against last_updated so long-running controversies stay linkable
            ref_date = datetime.fromisoformat(evt.get("last_updated", evt["first_seen"]))
            if ref_date >= cutoff:
                recent.append(evt)
        except Exception:
            continue
    return recent


def evaluate_article(client, title, summary, recent_events):
    now = datetime.now(timezone.utc)
    current_date_str = now.strftime("%Y-%m-%d")
    current_month_str = now.strftime("%B %Y")

    if recent_events:
        events_context = "\n".join(
            f'- event_id: "{e["event_id"]}" | sentiment: "{e["sentiment"]}" | summary: "{e["summary"]}"'
            for e in recent_events
        )
    else:
        events_context = "None"

    prompt = f"""
You are an objective media auditor tracking institutional reputation coverage of Ghent University (UGent).
Today's date is {current_date_str} ({current_month_str}).

Analyse the incoming article and perform three tasks:
1. Classify sentiment as "negative", "positive", or "neutral".
2. If "negative", assign severity: "low", "medium", or "high". If not "negative", set severity to null.
3. Check whether this article covers the EXACT SAME news event as one of the existing recent events listed below. If yes, return its exact event_id in matched_event_id. If it is a new event, return null.

SOURCE & TEMPORAL RULES:
- Accept ONLY professional, established journalism (newspapers, public broadcasters, accredited regional or investigative press).
- Automatically classify satire, parody, humour sites (e.g. 't Scheldt), anonymous blogs, or opinion forums as "neutral".
- Classify historical retrospectives, anniversaries, or past controversies from prior years as "neutral".

SENTIMENT RULES:
- "negative" (Bad Press): Institutional crises, governance/rectorate disputes, financial deficits, infrastructure failures (asbestos, overcrowding, cinema lectures), student council (GSR) or union grievances, protests/occupations, hazing (doop) scandals, staff/student misconduct, or scientific integrity investigations.
- "positive" (Institutional Good Press): Significant institutional honours, major international university ranking gains, prestigious large-scale funding/ERC institutional wins, major campus sustainability/welfare milestones, or broad public praise for UGent policy.
- "neutral" (Ignore): Routine academic research discoveries/studies, UGent professors acting as external expert commentators on world events, sports results, routine event announcements, or obituaries.

SEVERITY RUBRIC (only when sentiment is "negative"):
- "low": Minor operational friction, isolated administrative hiccups, localised complaints, or low-impact student grievances.
- "medium": Notable infrastructure failures (e.g. room shortages, cinema classes), formal GSR/union criticisms, protests, or moderate reputational embarrassment.
- "high": Major governance crises, executive scandals, serious staff/student misconduct, legal/safety hazards, systemic academic integrity breaches, or national front-page controversies.

EXISTING RECENT EVENTS (last {EVENT_MATCH_WINDOW_DAYS} days):
{events_context}

INCOMING ARTICLE:
Headline: {title}
Snippet: {summary}

Respond strictly with a single JSON object:
{{
  "sentiment": "negative" | "positive" | "neutral",
  "severity": "low" | "medium" | "high" | null,
  "matched_event_id": "existing_event_id_or_null",
  "event_summary": "Concise 8-15 word neutral headline summarising the underlying event in English or Dutch",
  "confidence": 0.0,
  "reason": "Short justification"
}}
"""

    for model_name in MODELS_TO_TRY:
        for attempt in range(1, 3):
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
                if not isinstance(parsed, dict):
                    print(f"Unexpected JSON type for '{title}': {type(parsed)}", file=sys.stderr)
                    return None
                return parsed
            except Exception as e:
                err_msg = str(e)
                if any(code in err_msg for code in ("503", "504", "UNAVAILABLE", "DEADLINE_EXCEEDED", "429")):
                    wait = attempt * 4
                    print(f"[{model_name} attempt {attempt}] Busy ({err_msg[:60]}). Waiting {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                else:
                    print(f"Non-retryable error on {model_name} for '{title}': {e}", file=sys.stderr)
                    break

    return None


def update_longest_streak(data, new_incident_dt):
    negative_events = [e for e in data["events"] if e.get("sentiment") == "negative"]
    if not negative_events:
        return
    latest_prev_str = max(e["first_seen"] for e in negative_events)
    latest_prev_dt = datetime.fromisoformat(latest_prev_str)
    streak_days = max(0, (new_incident_dt - latest_prev_dt).days)
    if streak_days > data.get("longest_streak_days", 0):
        data["longest_streak_days"] = streak_days


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("FATAL: GEMINI_API_KEY environment variable missing.", file=sys.stderr)
        sys.exit(1)

    client = genai.Client(api_key=api_key)
    data = load_data()
    feed = feedparser.parse(RSS_FEED_URL)

    for entry in feed.entries:
        entry_id = getattr(entry, "id", entry.link)
        if entry_id in data["processed_ids"]:
            continue

        if not is_recent_article(entry, max_days=3):
            data["processed_ids"].append(entry_id)
            continue

        title = getattr(entry, "title", "")
        summary = getattr(entry, "summary", "")
        source = extract_source(entry)

        recent_events = get_recent_events_for_matching(data["events"])
        evaluation = evaluate_article(client, title, summary, recent_events)

        if evaluation is None:
            # Do not cache failed API calls so the next cron run retries them
            continue

        sentiment = evaluation.get("sentiment", "neutral")
        severity = evaluation.get("severity")
        confidence = float(evaluation.get("confidence", 0.0))
        matched_id = evaluation.get("matched_event_id")
        if matched_id in ("null", "None", ""):
            matched_id = None

        print(f"\n[EVALUATED] {title}")
        print(f" -> sentiment={sentiment}, severity={severity}, match={matched_id}, conf={confidence}, reason='{evaluation.get('reason')}'")

        data["processed_ids"].append(entry_id)

        if sentiment not in ("negative", "positive") or confidence < 0.75:
            time.sleep(4)
            continue

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        article_record = {
            "date": now_iso,
            "source": source,
            "title": title,
            "url": entry.link,
        }

        # Validate matched_event_id actually exists in data["events"]
        target_event = next(
            (e for e in data["events"] if e["event_id"] == matched_id and e["sentiment"] == sentiment),
            None,
        )

        if target_event:
            target_event["articles"].append(article_record)
            target_event["last_updated"] = now_iso
            # Escalate severity if follow-up coverage indicates higher seriousness
            severity_rank = {"low": 1, "medium": 2, "high": 3}
            if sentiment == "negative" and severity in severity_rank:
                current_rank = severity_rank.get(target_event.get("severity"), 1)
                if severity_rank[severity] > current_rank:
                    target_event["severity"] = severity
            print(f" ===> MERGED into existing event: {target_event['event_id']}")
        else:
            if sentiment == "negative":
                update_longest_streak(data, now_dt)

            new_event = {
                "event_id": f"evt_{now_dt.strftime('%Y%m%d')}_{uuid.uuid4().hex[:6]}",
                "sentiment": sentiment,
                "severity": severity if sentiment == "negative" and severity in ("low", "medium", "high") else (
                    "medium" if sentiment == "negative" else None
                ),
                "summary": evaluation.get("event_summary") or title,
                "first_seen": now_iso,
                "last_updated": now_iso,
                "articles": [article_record],
            }
            data["events"].append(new_event)
            print(f" ===> NEW EVENT LOGGED ({sentiment}/{new_event['severity']}): {new_event['summary']}")

        time.sleep(4)

    save_data(data)


if __name__ == "__main__":
    main()
