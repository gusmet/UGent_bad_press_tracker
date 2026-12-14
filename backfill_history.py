import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

from google import genai
from google.genai import types

DATA_FILE = "data/status.json"
BACKUP_FILE = "data/status.backup.json"
MODELS_TO_TRY = ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
RETENTION_DAYS = 365

# Known past false positives that previously entered Git history before filters existed
BLOCKED_MARKERS = [
    "zatte nonkels",
    "nachtelijke livestream",
    "gemakkelijkste meerkeuze-examen",
    "optie a",
    "tscheldt",
    "het beleg van antwerpen",
    "de raaskalderij",
]


def parse_iso(date_str):
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def clean_json_loads(raw_text):
    cleaned = re.sub(r",\s*([\]}])", r"\1", raw_text)
    return json.loads(cleaned)


def extract_source(title):
    if " - " in title:
        return title.rsplit(" - ", 1)[-1].strip()
    return "Unknown"


def get_git_commits(file_path):
    result = subprocess.run(
        ["git", "rev-list", "--reverse", "HEAD", "--", file_path],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(f"FATAL: git rev-list failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    commits = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(commits) <= 1:
        print(
            "WARNING: Only 1 commit found. If running in GitHub Actions, set 'fetch-depth: 0' in actions/checkout.",
            file=sys.stderr,
        )
    return commits


def harvest_historical_articles(file_path, existing_urls, existing_titles):
    commits = get_git_commits(file_path)
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)

    # Map url -> article dict (preserving earliest seen date)
    recovered_by_url = {}
    seen_titles = set(existing_titles)

    for sha in commits:
        show = subprocess.run(
            ["git", "show", f"{sha}:{file_path}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if show.returncode != 0 or not show.stdout.strip():
            continue

        try:
            snap = clean_json_loads(show.stdout)
        except json.JSONDecodeError:
            # Skip unrecoverable historical JSON syntax commits
            continue

        candidates = []
        if isinstance(snap.get("history"), list):
            candidates.extend(snap["history"])

        if snap.get("last_incident_url") and snap.get("last_incident_title"):
            candidates.append({
                "date": snap.get("last_incident_date", ""),
                "title": snap.get("last_incident_title", ""),
                "url": snap.get("last_incident_url", ""),
            })

        for item in candidates:
            url = (item.get("url") or "").strip()
            title = (item.get("title") or "").strip()
            date_str = (item.get("date") or "").strip()
            if not url or not title:
                continue

            if url in existing_urls or title.lower() in seen_titles:
                continue

            lower_title = title.lower()
            if any(marker in lower_title for marker in BLOCKED_MARKERS):
                continue

            dt = parse_iso(date_str)
            if dt and dt < cutoff:
                continue

            if url not in recovered_by_url:
                recovered_by_url[url] = {
                    "date": date_str or datetime.now(timezone.utc).isoformat(),
                    "source": extract_source(title),
                    "title": title,
                    "url": url,
                }
                seen_titles.add(title.lower())
            else:
                prev_dt = parse_iso(recovered_by_url[url]["date"])
                if dt and prev_dt and dt < prev_dt:
                    recovered_by_url[url]["date"] = date_str

    recovered = list(recovered_by_url.values())
    recovered.sort(key=lambda a: a["date"])
    return recovered


def group_recovered_articles(client, recovered, existing_events):
    existing_context = (
        "\n".join(
            f'- event_id: "{e["event_id"]}" | first_seen: "{e["first_seen"][:10]}" | summary: "{e["summary"]}"'
            for e in existing_events
        )
        if existing_events
        else "None"
    )

    indexed_articles = "\n".join(
        f'{idx}: [{a["date"][:10]}] ({a["source"]}) {a["title"]}'
        for idx, a in enumerate(recovered)
    )

    prompt = f"""
You are backfilling historical media coverage of Ghent University (UGent) into a grouped event database.

TASKS:
1. Inspect every recovered article below (indices 0 to {len(recovered) - 1}).
2. Put any satire, parody, old 2018-2025 archive blunders, or non-bad-press false positives into "discard_indices".
3. Group all remaining genuine UGent bad-press articles that cover the EXACT SAME underlying news event into clusters inside "groups".
4. If a cluster belongs to one of the EXISTING EVENTS listed below, set "matched_event_id" to that exact event_id. Otherwise set "matched_event_id" to null.
5. Assign each group a severity: "low", "medium", or "high".
6. Every index from 0 to {len(recovered) - 1} must appear exactly once, either inside "discard_indices" or inside one group's "indices".

SEVERITY RUBRIC:
- "low": Minor operational friction, isolated administrative hiccups, or low-impact grievances.
- "medium": Notable infrastructure failures (e.g. room shortages, cinema lectures), formal GSR/union criticisms, protests, or moderate reputational embarrassment.
- "high": Major governance crises, executive scandals, serious staff/student misconduct, criminal/animal welfare complaints, legal/safety hazards, or national front-page controversies.

EXISTING EVENTS ALREADY IN DATABASE:
{existing_context}

RECOVERED HISTORICAL ARTICLES:
{indexed_articles}

Respond strictly with a single JSON object:
{{
  "discard_indices": [0],
  "groups": [
    {{
      "matched_event_id": "existing_event_id_or_null",
      "summary": "Concise 8-15 word summary of the underlying event",
      "severity": "low" | "medium" | "high",
      "indices": [1, 2]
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
                    return parsed
            except Exception as e:
                err_msg = str(e)
                if "503" in err_msg or "UNAVAILABLE" in err_msg or "429" in err_msg:
                    wait = attempt * 4
                    print(f"[{model_name} attempt {attempt}] Busy. Waiting {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                else:
                    print(f"Error on {model_name}: {e}", file=sys.stderr)
                    break

    print("FATAL: All models failed during historical grouping.", file=sys.stderr)
    sys.exit(1)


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
        data = clean_json_loads(f.read())

    data.setdefault("events", [])
    data.setdefault("processed_ids", [])

    existing_urls = set()
    existing_titles = set()
    for evt in data["events"]:
        for art in evt.get("articles", []):
            if art.get("url"):
                existing_urls.add(art["url"].strip())
            if art.get("title"):
                existing_titles.add(art["title"].strip().lower())

    recovered = harvest_historical_articles(DATA_FILE, existing_urls, existing_titles)
    print(f"Recovered {len(recovered)} missing historical articles from Git history.")

    if not recovered:
        print("Nothing new to backfill. Exiting.")
        return

    client = genai.Client(api_key=api_key)
    result = group_recovered_articles(client, recovered, data["events"])

    discarded = set(
        i for i in result.get("discard_indices", [])
        if isinstance(i, int) and 0 <= i < len(recovered)
    )
    for idx in sorted(discarded):
        print(f"[DISCARDED] {recovered[idx]['title']}")

    used_indices = set(discarded)
    event_map = {e["event_id"]: e for e in data["events"]}
    severity_rank = {"low": 1, "medium": 2, "high": 3}

    for grp in result.get("groups", []):
        valid_indices = [
            i for i in grp.get("indices", [])
            if isinstance(i, int) and 0 <= i < len(recovered) and i not in used_indices
        ]
        if not valid_indices:
            continue
        used_indices.update(valid_indices)

        grp_articles = sorted((recovered[i] for i in valid_indices), key=lambda a: a["date"])
        matched_id = grp.get("matched_event_id")
        if matched_id in ("null", "None", ""):
            matched_id = None

        sev = grp.get("severity") if grp.get("severity") in severity_rank else "medium"

        if matched_id and matched_id in event_map:
            target = event_map[matched_id]
            target.setdefault("articles", []).extend(grp_articles)
            target["articles"].sort(key=lambda a: a["date"])
            target["first_seen"] = target["articles"][0]["date"]
            target["last_updated"] = target["articles"][-1]["date"]
            if severity_rank[sev] > severity_rank.get(target.get("severity"), 1):
                target["severity"] = sev
            print(f"[MERGED {len(grp_articles)} articles] -> {matched_id}")
        else:
            first_seen = grp_articles[0]["date"]
            last_updated = grp_articles[-1]["date"]
            new_evt = {
                "event_id": f"evt_{first_seen[:10].replace('-', '')}_{uuid.uuid4().hex[:6]}",
                "sentiment": "negative",
                "severity": sev,
                "summary": grp.get("summary") or grp_articles[0]["title"],
                "first_seen": first_seen,
                "last_updated": last_updated,
                "articles": grp_articles,
            }
            data["events"].append(new_evt)
            event_map[new_evt["event_id"]] = new_evt
            print(f"[CREATED {sev}] ({len(grp_articles)} articles) {new_evt['summary']}")

    # Safety net for any index omitted by the model
    for idx, art in enumerate(recovered):
        if idx not in used_indices:
            new_evt = {
                "event_id": f"evt_{art['date'][:10].replace('-', '')}_{uuid.uuid4().hex[:6]}",
                "sentiment": "negative",
                "severity": "medium",
                "summary": art["title"],
                "first_seen": art["date"],
                "last_updated": art["date"],
                "articles": [art],
            }
            data["events"].append(new_evt)
            print(f"[FALLBACK CREATED] {art['title']}")

    # Sort events newest-first and sync backwards-compatible top-level keys
    data["events"].sort(key=lambda e: e.get("first_seen", ""), reverse=True)
    recalculate_longest_streak(data)

    neg_events = [e for e in data["events"] if e.get("sentiment") == "negative"]
    if neg_events:
        latest_neg = neg_events[0]
        latest_art = latest_neg["articles"][-1] if latest_neg.get("articles") else {}
        data["last_incident_date"] = latest_neg["first_seen"]
        data["last_incident_title"] = latest_art.get("title", latest_neg.get("summary", ""))
        data["last_incident_url"] = latest_art.get("url", "")

    # Save backup before overwriting data/status.json
    with open(BACKUP_FILE, "w", encoding="utf-8") as f:
        with open(DATA_FILE, "r", encoding="utf-8") as orig:
            f.write(orig.read())

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(f"\nDone. Backup written to {BACKUP_FILE}. Total events in {DATA_FILE}: {len(data['events'])}")


if __name__ == "__main__":
    main()
