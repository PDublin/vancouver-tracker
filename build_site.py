import html
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup
from google import genai

VOTING_API_URL = (
    "https://opendata.vancouver.ca/api/explore/v2.1/catalog/"
    "datasets/council-voting-records/records"
)
UPCOMING_API_URL = (
    "https://api.vancouver.ca/App/CouncilMeetings/"
    "CouncilMeetings.API/api/CouncilMeetings"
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


def fetch_recent_votes(limit: int = 100) -> list[dict]:
    headers = {"User-Agent": "VancouverCouncilTracker/1.0"}
    params = {
        "limit": limit,
        "order_by": "vote_start_date_time DESC",
    }
    response = requests.get(VOTING_API_URL, params=params, headers=headers, timeout=20)
    response.raise_for_status()
    return response.json().get("results", [])


def parse_agenda_html(agenda_url: str, headers: dict) -> list[str]:
    """Fetch a council.vancouver.ca agenda .htm page and extract numbered items."""
    if not agenda_url or not agenda_url.startswith("http"):
        return []
    try:
        resp = requests.get(agenda_url, headers=headers, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        items: list[str] = []
        seen: set[str] = set()

        for el in soup.find_all(["p", "li", "td", "h2", "h3"]):
            text = " ".join(el.get_text().split()).strip()
            if not re.match(r"^\d+\.\s+\S", text):
                continue
            short_title = text[:260]
            if short_title in seen:
                continue
            seen.add(short_title)
            items.append(short_title)

        return items
    except Exception as exc:
        print(f"Agenda HTML parse skipped for {agenda_url}: {exc}")
        return []


def fetch_upcoming_meetings(limit: int = 40) -> list[dict]:
    headers = {
        "User-Agent": "VancouverCouncilTracker/1.0",
        "Accept": "application/json",
    }
    params = {"type": "upcoming"}
    items: list[dict] = []

    try:
        resp = requests.get(UPCOMING_API_URL, params=params, headers=headers, timeout=20)
        resp.raise_for_status()
        data = resp.json()

        meetings = (
            data
            if isinstance(data, list)
            else data.get("results") or data.get("meetings") or data.get("items") or []
        )
        print(f"Upcoming API returned {len(meetings)} meeting(s).")
        if meetings and isinstance(meetings[0], dict):
            print("Sample meeting keys:", list(meetings[0].keys()))
            print("Sample meeting:", str(meetings[0])[:400])

        for m in meetings:
            if not isinstance(m, dict):
                continue

            raw_date = (
                m.get("meetingDate")
                or m.get("date")
                or m.get("startDate")
                or m.get("meetingStartDate")
                or m.get("meeting_date")
                or datetime.now(timezone.utc).strftime("%Y-%m-%d")
            )
            meeting_date = str(raw_date)[:10]
            meeting_type = (
                m.get("meetingType")
                or m.get("type")
                or m.get("committeeName")
                or m.get("meetingName")
                or "Council"
            )
            meeting_title = (
                m.get("title")
                or m.get("name")
                or m.get("description")
                or m.get("meetingTitle")
                or f"{meeting_type} Meeting"
            )
            agenda_url = (
                m.get("agendaUrl")
                or m.get("agendaLink")
                or m.get("agendaHtmlUrl")
                or m.get("url")
                or m.get("link")
                or ""
            )
            if agenda_url.startswith("/"):
                agenda_url = f"https://council.vancouver.ca{agenda_url}"

            parsed_titles = (
                parse_agenda_html(agenda_url, {"User-Agent": "VancouverCouncilTracker/1.0"})
                if agenda_url.endswith((".htm", ".html"))
                else []
            )

            if parsed_titles:
                for title in parsed_titles:
                    if is_routine_noise(title):
                        continue
                    items.append({
                        "meeting_date": meeting_date,
                        "meeting_type": str(meeting_type),
                        "agenda_description": title,
                        "agenda_url": agenda_url,
                    })
                    if len(items) >= limit:
                        return items
            else:
                title = str(meeting_title).strip()
                if title and not is_routine_noise(title):
                    items.append({
                        "meeting_date": meeting_date,
                        "meeting_type": str(meeting_type),
                        "agenda_description": f"{title} ({meeting_date})",
                        "agenda_url": agenda_url or "https://app.vancouver.ca/councilMeetingPublic/",
                    })
                    if len(items) >= limit:
                        break

    except Exception as exc:
        print(f"Upcoming meetings API fetch failed: {exc}")

    return items


def update_archive(
    vote_rows: list[dict],
    meeting_rows: list[dict],
    archive: dict[str, dict],
) -> dict[str, dict]:
    grouped = defaultdict(
        lambda: {
            "item_id": "",
            "meeting_date": "",
            "meeting_type": "",
            "agenda_description": "",
            "decision": "",
            "agenda_url": "",
            "summary": "",
            "votes": {"in_favour": [], "opposed": [], "abstained": [], "absent": []},
        }
    )

    for row in meeting_rows:
        raw_date = row.get("meeting_date") or "unknown-date"
        meeting_date = str(raw_date)[:10]
        meeting_type = row.get("meeting_type") or "Council"
        title = (row.get("agenda_description") or "").strip()

        if is_routine_noise(title):
            continue

        item_id = f"{meeting_date}::{meeting_type}::{title[:120]}"
        entry = grouped[item_id]
        entry["item_id"] = item_id
        entry["meeting_date"] = meeting_date
        entry["meeting_type"] = meeting_type
        entry["agenda_description"] = title
        entry["agenda_url"] = row.get("agenda_url") or entry["agenda_url"]
        if not entry["decision"]:
            entry["decision"] = "Upcoming"

        if item_id in archive and archive[item_id].get("summary"):
            entry["summary"] = archive[item_id]["summary"]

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


def is_upcoming(item: dict, today_str: str) -> bool:
    decision = (item.get("decision") or "").strip().lower()
    votes = item.get("votes", {})
    has_votes = bool(
        votes.get("in_favour")
        or votes.get("opposed")
        or votes.get("abstained")
    )
    meeting_date = item.get("meeting_date", "")

    if decision in {"upcoming", "scheduled", "on agenda", "pending"}:
        return True
    if not has_votes and meeting_date >= today_str and meeting_date != "unknown-date":
        return True
    return False


def generate_missing_summaries(archive: dict[str, dict], max_per_run: int = 15) -> dict[str, dict]:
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
            f"Status/Decision: {item['decision'] or 'Upcoming'}\n"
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


def render_card(item: dict, upcoming: bool) -> str:
    title = html.escape(item["agenda_description"])
    date = html.escape(item["meeting_date"])
    mtype = html.escape(item["meeting_type"])
    decision = html.escape(item["decision"] or ("Upcoming" if upcoming else "Recorded"))
    summary = html.escape(item.get("summary") or "")
    agenda_url = item.get("agenda_url") or ""

    summary_html = f"<p class='summary'>{summary}</p>" if summary else ""
    link_html = (
        f"<p class='tally'><a href='{html.escape(agenda_url)}' target='_blank' rel='noopener'>View Official Agenda &rarr;</a></p>"
        if agenda_url
        else ""
    )

    if upcoming:
        badge_class = "badge badge-upcoming"
        footer_html = link_html or "<p class='tally'>Scheduled for Council consideration</p>"
    else:
        badge_class = "badge"
        yes_count = len(item["votes"]["in_favour"])
        no_count = len(item["votes"]["opposed"])
        opposed_names = ", ".join(html.escape(n) for n in item["votes"]["opposed"])
        opposed_html = (
            f"<p class='opposed'><strong>Opposed:</strong> {opposed_names}</p>"
            if opposed_names
            else ""
        )
        footer_html = (
            f"<p class='tally'><strong>Vote:</strong> {yes_count} In Favour / {no_count} Opposed</p>"
            f"{opposed_html}{link_html}"
        )

    return f"""
    <article class="card">
      <div class="meta">
        <span>{date} &middot; {mtype}</span>
        <span class="{badge_class}">{decision}</span>
      </div>
      <h2>{title}</h2>
      {summary_html}
      {footer_html}
    </article>
    """


def render_html(archive: dict[str, dict], out_path: str) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    upcoming_items = []
    voted_items = []

    for item in archive.values():
        if is_upcoming(item, today_str):
            upcoming_items.append(item)
        else:
            voted_items.append(item)

    upcoming_items.sort(key=lambda x: x.get("meeting_date", "9999-99-99"))
    voted_items.sort(key=lambda x: x.get("meeting_date", ""), reverse=True)

    upcoming_cards = "".join(render_card(item, upcoming=True) for item in upcoming_items)
    voted_cards = "".join(render_card(item, upcoming=False) for item in voted_items)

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
    .badge-upcoming {{ background: #fef3c7; color: #92400e; }}
    h2 {{ font-size: 1.05rem; margin: 0.3rem 0 0.5rem; }}
    .summary {{ background: #f1f5f9; border-left: 3px solid #3b82f6; padding: 0.6rem 0.85rem; border-radius: 4px; font-size: 0.95rem; margin: 0.5rem 0 0.75rem; color: #0f172a; }}
    .tally, .opposed {{ font-size: 0.9rem; margin: 0.25rem 0; }}
    .empty {{ color: #64748b; font-style: italic; }}
  </style>
</head>
<body>
  <header>
    <h1>Vancouver City Council Tracker</h1>
    <p class="sub">Filtered public items from City of Vancouver with AI plain-language summaries &middot; Updated {updated_at}</p>
    <nav class="nav">
      <a href="#upcoming">Upcoming Decisions ({len(upcoming_items)})</a>
      <a href="#voted">Already Voted On ({len(voted_items)})</a>
    </nav>
  </header>
  <main>
    <section id="upcoming">
      <h2 class="section-title">Upcoming Decisions</h2>
      {upcoming_cards if upcoming_cards else '<p class="empty">No upcoming council items currently scheduled in the feed.</p>'}
    </section>
    <section id="voted">
      <h2 class="section-title">Already Voted On</h2>
      {voted_cards if voted_cards else '<p class="empty">No voted items recorded yet.</p>'}
    </section>
  </main>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)


def main() -> None:
    archive = load_archive(DATA_FILE)
    vote_rows = fetch_recent_votes(limit=100)
    meeting_rows = fetch_upcoming_meetings(limit=40)
    archive = update_archive(vote_rows, meeting_rows, archive)
    archive = generate_missing_summaries(archive, max_per_run=15)
    save_archive(DATA_FILE, archive)
    render_html(archive, OUTPUT_HTML)


if __name__ == "__main__":
    main()
