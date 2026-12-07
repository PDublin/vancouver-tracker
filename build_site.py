import html
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
import requests
from google import genai

VOTING_API_URL = (
    "https://opendata.vancouver.ca/api/explore/v2.1/catalog/"
    "datasets/council-voting-records/records"
)
DATA_FILE = "data/items.json"
OUTPUT_HTML = "public/index.html"

NOISE_PATTERNS = [
    r"\badopt(ion of)? minutes\b",
    r"\bleave of absence\b",
    r"\bclosure of meeting\b",
    r"\bin camera\b",
    r"\bdelegat(e|ion) request\b",
    r"\breceipt of petitions\b",
    r"\bproclamation\b",
    r"\bvehicle for hire\b",
    r"\bnoise control by-law exception\b",
    r"\bstreet entertainment\b",
    r"\btax sale\b",
]
NOISE_REGEX = re.compile("|".join(NOISE_PATTERNS), re.IGNORECASE)

IN_PROGRESS_REGEX = re.compile(
    r"\b(refer(red|ral)?|defer(red)?|tabled|pending|postpone(d)?|report back|staff to report|to public hearing)\b",
    re.IGNORECASE,
)


def load_archive(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_archive(path: str, archive: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(archive, f, indent=2, ensure_ascii=False)


def is_routine_noise(title: str) -> bool:
    if not title or len(title.strip()) < 8:
        return True
    return bool(NOISE_REGEX.search(title))


def fetch_recent_votes(total_rows: int = 500) -> list[dict]:
    headers = {"User-Agent": "VancouverCouncilTracker/1.0"}
    all_rows = []
    batch_size = 100

    for offset in range(0, total_rows, batch_size):
        params = {
            "limit": batch_size,
            "offset": offset,
            "order_by": "vote_start_date_time DESC",
        }
        response = requests.get(VOTING_API_URL, params=params, headers=headers, timeout=20)
        response.raise_for_status()
        batch = response.json().get("results", [])
        if not batch:
            break
        all_rows.extend(batch)

    return all_rows


def update_archive(vote_rows: list[dict], archive: dict[str, dict]) -> dict[str, dict]:
    grouped = defaultdict(
        lambda: {
            "item_id": "",
            "meeting_date": "",
            "meeting_type": "",
            "agenda_description": "",
            "decision": "",
            "summary": "",
            "votes": {"in_favour": [], "opposed": [], "abstained": [], "absent": []},
        }
    )

    for row in vote_rows:
        raw_date = row.get("vote_date") or row.get("vote_start_date_time") or "unknown-date"
        meeting_date = str(raw_date)[:10]
        meeting_type = row.get("meeting_type", "Council")
        title = (
            row.get("agenda_description")
            or row.get("motion")
            or row.get("item_title")
            or ""
        ).strip()

        if is_routine_noise(title):
            continue

        item_id = f"{meeting_date}::{meeting_type}::{title[:120]}"
        entry = grouped[item_id]
        entry["item_id"] = item_id
        entry["meeting_date"] = meeting_date
        entry["meeting_type"] = meeting_type
        entry["agenda_description"] = title
        entry["decision"] = row.get("decision") or row.get("vote_result") or entry["decision"]

        if item_id in archive and archive[item_id].get("summary"):
            entry["summary"] = archive[item_id]["summary"]

        member = row.get("council_member") or row.get("member_name")
        vote = (row.get("vote") or "").strip().lower()
        if member:
            if "favour" in vote or "yes" in vote:
                if member not in entry["votes"]["in_favour"]:
                    entry["votes"]["in_favour"].append(member)
            elif "oppos" in vote or "no" in vote:
                if member not in entry["votes"]["opposed"]:
                    entry["votes"]["opposed"].append(member)
            elif "abstain" in vote:
                if member not in entry["votes"]["abstained"]:
                    entry["votes"]["abstained"].append(member)
            else:
                if member not in entry["votes"]["absent"]:
                    entry["votes"]["absent"].append(member)

    for item_id, item in grouped.items():
        archive[item_id] = item

    return archive


def is_in_progress(item: dict) -> bool:
    decision = item.get("decision") or ""
    title = item.get("agenda_description") or ""
    return bool(IN_PROGRESS_REGEX.search(decision) or IN_PROGRESS_REGEX.search(title))


def generate_missing_summaries(archive: dict[str, dict], max_per_run: int = 25) -> dict[str, dict]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("GEMINI_API_KEY not set; skipping summary generation.")
        return archive

    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": 20000},
    )
    generated = 0

    items = sorted(
        archive.values(),
        key=lambda x: x.get("meeting_date", ""),
        reverse=True,
    )

    for item in items:
        if item.get("summary"):
            continue
        if generated >= max_per_run:
            break

        prompt = (
            "Explain this City of Vancouver Council agenda item in 2 short, neutral, "
            "plain-language sentences for a local resident. State what is being proposed or decided "
            "and who or what area is affected. Stick strictly to the text provided—do not invent details.\n\n"
            f"Meeting type: {item['meeting_type']}\n"
            f"Decision: {item['decision'] or 'Recorded'}\n"
            f"Item: {item['agenda_description']}"
        )

        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
            )
            item["summary"] = (response.text or "").strip()
            generated += 1
            time.sleep(1)
        except Exception as exc:
            print(f"Summary failed for {item['item_id']}: {exc}")

    print(f"Generated {generated} new plain-language summaries.")
    return archive


def render_card(item: dict, in_progress: bool) -> str:
    title = html.escape(item["agenda_description"])
    date = html.escape(item["meeting_date"])
    mtype = html.escape(item["meeting_type"])
    decision = html.escape(item["decision"] or ("Referred / In Progress" if in_progress else "Recorded"))
    summary = html.escape(item.get("summary") or "")

    summary_html = f"<p class='summary'>{summary}</p>" if summary else ""
    badge_class = "badge badge-progress" if in_progress else "badge"

    yes_count = len(item["votes"]["in_favour"])
    no_count = len(item["votes"]["opposed"])
    opposed_names = ", ".join(html.escape(n) for n in item["votes"]["opposed"])
    opposed_html = (
        f"<p class='opposed'><strong>Opposed:</strong> {opposed_names}</p>"
        if opposed_names
        else ""
    )

    return f"""
    <article class="card">
      <div class="meta">
        <span>{date} &middot; {mtype}</span>
        <span class="{badge_class}">{decision}</span>
      </div>
      <h2>{title}</h2>
      {summary_html}
      <p class="tally"><strong>Vote:</strong> {yes_count} In Favour / {no_count} Opposed</p>
      {opposed_html}
    </article>
    """


def render_html(archive: dict[str, dict], out_path: str) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    progress_items = []
    decided_items = []

    for item in archive.values():
        if is_in_progress(item):
            progress_items.append(item)
        else:
            decided_items.append(item)

    progress_items.sort(key=lambda x: x.get("meeting_date", ""), reverse=True)
    decided_items.sort(key=lambda x: x.get("meeting_date", ""), reverse=True)

    progress_cards = "".join(render_card(item, in_progress=True) for item in progress_items)
    decided_cards = "".join(render_card(item, in_progress=False) for item in decided_items)

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Vancouver City Council Tracker</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 780px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; color: #1a1a1a; background: #f8f9fa; }}
    header {{ margin-bottom: 1.5rem; }}
    .sub {{ color: #555; font-size: 0.9rem; }}
    .nav {{ display: flex; gap: 1rem; margin-top: 0.75rem; font-size: 0.9rem; }}
    .nav a {{ color: #1e40af; text-decoration: none; font-weight: 600; }}
    section {{ margin-bottom: 2.25rem; }}
    .section-title {{ font-size: 1.25rem; border-bottom: 2px solid #e2e8f0; padding-bottom: 0.4rem; margin-bottom: 1rem; color: #0f172a; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1rem; }}
    .meta {{ display: flex; justify-content: space-between; align-items: center; font-size: 0.85rem; color: #555; margin-bottom: 0.4rem; }}
    .badge {{ background: #eef2ff; color: #1e40af; padding: 0.15rem 0.5rem; border-radius: 999px; font-weight: 600; }}
    .badge-progress {{ background: #fef3c7; color: #92400e; }}
    h2 {{ font-size: 1.05rem; margin: 0.3rem 0 0.5rem; }}
    .summary {{ background: #f1f5f9; border-left: 3px solid #3b82f6; padding: 0.6rem 0.85rem; border-radius: 4px; font-size: 0.95rem; margin: 0.5rem 0 0.75rem; color: #0f172a; }}
    .tally, .opposed {{ font-size: 0.9rem; margin: 0.25rem 0; }}
    .empty {{ color: #64748b; font-style: italic; }}
  </style>
</head>
<body>
  <header>
    <h1>Vancouver City Council Tracker</h1>
    <p class="sub">Filtered public items from City of Vancouver Open Data with AI plain-language summaries &middot; Updated {updated_at}</p>
    <nav class="nav">
      <a href="#in-progress">Referred / In Progress ({len(progress_items)})</a>
      <a href="#decided">Decided / Voted On ({len(decided_items)})</a>
    </nav>
  </header>
  <main>
    <section id="in-progress">
      <h2 class="section-title">Referred / In Progress</h2>
      {progress_cards if progress_cards else '<p class="empty">No referred or in-progress motions in the current batch.</p>'}
    </section>
    <section id="decided">
      <h2 class="section-title">Decided / Voted On</h2>
      {decided_cards if decided_cards else '<p class="empty">No decided items recorded yet.</p>'}
    </section>
  </main>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)


def main() -> None:
    archive = load_archive(DATA_FILE)
    vote_rows = fetch_recent_votes(total_rows=500)
    archive = update_archive(vote_rows, archive)
    archive = generate_missing_summaries(archive, max_per_run=25)
    save_archive(DATA_FILE, archive)
    render_html(archive, OUTPUT_HTML)


if __name__ == "__main__":
    main()
