# UGent Press Monitor 📉

An automated media dashboard tracking institutional reputation, negative press controversies, and positive press coverage of Ghent University (Universiteit Gent).

**Live Site:** [https://gusmet.github.io/UGent_bad_press_tracker/](https://gusmet.github.io/UGent_bad_press_tracker/)

---

## How It Works

1. **Scrapes:** A GitHub Actions cron job polls Google News RSS four times daily for Flemish media mentions of UGent.
2. **Filters & Evaluates:** Python strips archive republishings and past-year retrospectives, then passes candidate headlines to Google's Gemini Flash model to classify `sentiment` (`negative`, `positive`, or `neutral`) and `severity` (`low`, `medium`, or `high`).
3. **Groups & Stores:** Articles covering the same story within a 21-day window are merged into a single `event` inside `data/status.json`, preventing duplicate outlet coverage from inflating counts or repeatedly resetting the streak. Data is retained for 365 days.
4. **Displays:** A static dashboard hosted on GitHub Pages fetches `data/status.json` to render the `overall status`, active and record incident-free streaks, a 12-month `reputation score` trajectory, and a filterable feed of grouped `events`.

---

## Classification & Reputation Model

- **Bad Press (`negative`):** Infrastructure failures (asbestos closures, room shortages, teaching in cinemas), governance crises, executive scandals, student protests/occupations, staff or student misconduct, and formal grievances from the student council (GSR) or unions. Rated as `low`, `medium`, or `high` `severity`.
- **Positive Press (`positive`):** Major institutional honours, significant international ranking gains, prestigious large-scale funding wins, or major campus welfare and sustainability milestones.
- **Ignored (`neutral`):** Routine scientific discoveries/research papers, professors acting as external media commentators, satire/parody sites, sports, routine campus notices, and historical retrospectives.
- **Reputation Score:** Calculated client-side from `events` using a 14-day half-life exponential decay model (`high`: `-3`, `medium`: `-2`, `low`: `-1`, `positive`: `+2`). The `overall status` transitions smoothly between **Bad**, **Neutral**, and **Good** as recent coverage fades or balances out.

---

## Manual Overrides

If a story is missed or misclassified, edit `data/status.json` directly via the GitHub web editor:
1. Add, edit, or remove the relevant object inside the `events` array (setting `sentiment`, `severity`, `summary`, `first_seen`, `last_updated`, and `articles`).
2. Commit to `main` — GitHub Pages updates immediately.

---

## Disclaimer

This project is an independent media archive and is not affiliated with, endorsed by, or sponsored by Universiteit Gent (UGent). All headlines, article links, and excerpts remain the intellectual property of their respective publishers (VRT NWS, De Standaard, De Morgen, Het Laatste Nieuws, Apache, etc.).
