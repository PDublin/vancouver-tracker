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
FEATURED_FILE = "data/featured_motions.json"
OUTPUT_HTML = "public/index.html"

# Filter out routine administrative, procedural, and minor licensing items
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
    r"\bappointment(s)? to\b",
    r"\bgrant(s)? to\b",
    r"\bliquor primary\b",
    r"\bextension of hours\b",
]
NOISE_REGEX = re.compile("|".join(NOISE_PATTERNS), re.IGNORECASE)

# Highlight substantive policy areas (housing, transit, parks, city-wide bylaws, budget)
POLICY_TOPIC_REGEX = re.compile(
    r"\b(housing|rental|tenant|zoning|rezoning|transit|skytrain|bus|bike|cycling|park|parks|budget|tax|climate|emissions|safety|police|fire|shelters?|homeless|patio|alcohol|liquor policy|short-term rental|airbnb|childcare|arts|culture|heritage|empty homes|view cone|broadway|downtown|granville|chinatown|east van)\b",
    re.IGNORECASE,
)


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def is_interesting_proposal(title: str) -> bool:
    if not title or len(title.strip()) < 12:
        return False
    if NOISE_REGEX.search(title):
        return False
    return bool(POLICY_TOPIC_REGEX.search(title))


def prune_archive(archive: dict[str, dict]) -> dict[str, dict]:
    return {
        item_id: item
        for item_id, item in archive.items()
        if is_interesting_proposal(item.get("agenda_description", ""))
    }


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

        if not is_interesting_proposal(title):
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


def summarize_text(client, title: str, meeting_type: str, status: str) -> str:
    prompt = (
        "Explain this City of Vancouver Council proposal in 2 short, engaging, plain-language "
        "sentences for a local resident. State what would change and who or what neighbourhood "
        "is affected. Stick strictly to the text provided—do not invent details.\n\n"
        f"Context: {meeting_type} ({status})\n"
        f"Proposal: {title}"
    )
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    return (response.text or "").strip()


def generate_missing_summaries(
    featured: list[dict], archive: dict[str, dict], max_per_run: int = 20
) -> tuple[list[dict], dict[str, dict]]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("GEMINI_API_KEY not set; skipping summary generation.")
        return featured, archive

    client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
    generated = 0

    for item in featured:
        if item.get("summary") or generated >= max_per_run:
            continue
        try:
            item["summary"] = summarize_text(
                client,
                item.get("title", ""),
                item.get("meeting_type", "Council Motion"),
                item.get("status", "Active"),
            )
            generated += 1
            time.sleep(1)
        except Exception as exc:
            print(f"Summary failed for featured item: {exc}")

    sorted_items = sorted(
        archive.values(),
        key=lambda x: x.get("meeting_date", ""),
        reverse=True,
    )
    for item in sorted_items:
        if item.get("summary") or generated >= max_per_run:
            continue
        try:
            item["summary"] = summarize_text(
                client,
                item["agenda_description"],
                item["meeting_type"],
                item["decision"] or "Voted On",
            )
            generated += 1
            time.sleep(1)
        except Exception as exc:
            print(f"Summary failed for {item['item_id']}: {exc}")

    print(f"Generated {generated} new plain-language summaries.")
    return featured, archive


def render_featured_card(item: dict) -> str:
    title = html.escape(item.get("title", ""))
    date = html.escape(item.get("meeting_date", ""))
    mtype = html.escape(item.get("meeting_type", "Council Motion"))
    status = html.escape(item.get("status", "Active / Under Consideration"))
    summary = html.escape(item.get("summary") or "")
    summary_html = f"<p class='summary'>{summary}</p>" if summary else ""

    return f"""
    <article class="card">
      <div class="meta">
        <span>{date} &middot; {mtype}</span>
        <span class="badge badge-active">{status}</span>
      </div>
      <h2>{title}</h2>
      {summary_html}
    </article>
    """


def render_voted_card(item: dict) -> str:
    title = html.escape(item["agenda_description"])
    date = html.escape(item["meeting_date"])
    mtype = html.escape(item["meeting_type"])
    decision = html.escape(item["decision"] or "Recorded")
    summary = html.escape(item.get("summary") or "")
    summary_html = f"<p class='summary'>{summary}</p>" if summary else ""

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
        <span class="badge">{decision}</span>
      </div>
      <h2>{title}</h2>
      {summary_html}
      <p class="tally"><strong>Vote:</strong> {yes_count} In Favour / {no_count} Opposed</p>
      {opposed_html}
    </article>
    """


def render_html(featured: list[dict], archive: dict[str, dict], out_path: str) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    decided_items = sorted(
        archive.values(),
        key=lambda x: x.get("meeting_date", ""),
        reverse=True,
    )

    featured_cards = "".join(render_featured_card(item) for item in featured)
    decided_cards = "".join(render_voted_card(item) for item in decided_items)

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Vancouver Policy &amp; Council Tracker</title>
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
    .badge-active {{ background: #fef3c7; color: #92400e; }}
    h2 {{ font-size: 1.05rem; margin: 0.3rem 0 0.5rem; }}
    .summary {{ background: #f1f5f9; border-left: 3px solid #3b82f6; padding: 0.6rem 0.85rem; border-radius: 4px; font-size: 0.95rem; margin: 0.5rem 0 0.75rem; color: #0f172a; }}
    .tally, .opposed {{ font-size: 0.9rem; margin: 0.25rem 0; }}
    .empty {{ color: #64748b; font-style: italic; }}
  </style>
</head>
<body>
  <header>
    <h1>Vancouver Policy &amp; Council Tracker</h1>
    <p class="sub">Notable city proposals on housing, transit, parks &amp; bylaws with plain-language AI summaries &middot; Updated {updated_at}</p>
    <nav class="nav">
      <a href="#featured">Notable Proposals ({len(featured)})</a>
      <a href="#decided">Recent Policy Votes ({len(decided_items)})</a>
    </nav>
  </header>
  <main>
    <section id="featured">
      <h2 class="section-title">Notable Proposals Under Consideration</h2>
      {featured_cards if featured_cards else '<p class="empty">No active featured proposals listed yet.</p>'}
    </section>
    <section id="decided">
      <h2 class="section-title">Recent Policy Votes</h2>
      {decided_cards if decided_cards else '<p class="empty">No policy votes found yet.</p>'}
    </section>
  </main>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)


def main() -> None:
    featured = load_json(FEATURED_FILE, [])
    raw_archive = load_json(DATA_FILE, {})
    archive = prune_archive(raw_archive)
    removed_count = len(raw_archive) - len(archive)
    if removed_count:
        print(f"Pruned {removed_count} older non-policy item(s) from archive.")

    vote_rows = fetch_recent_votes(total_rows=500)
    archive = update_archive(vote_rows, archive)
    featured, archive = generate_missing_summaries(featured, archive, max_per_run=20)
    save_json(FEATURED_FILE, featured)
    save_json(DATA_FILE, archive)
    render_html(featured, archive, OUTPUT_HTML)
    print(f"Done: {len(featured)} featured proposals, {len(archive)} policy votes.")


if __name__ == "__main__":
    main()
