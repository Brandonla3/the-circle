#!/usr/bin/env python3
"""
fetch_d1_stats.py
-----------------
Pulls season stats (batters, pitchers, fielding) for every D1 softball player
from the PEARatings API (https://pearatings.com/api-docs) and writes:

  1. data/d1_softball_stats_<YEAR>.xlsx  -- organized Excel workbook
  2. data/json/<conf_slug>/<section>.json -- one JSON file per conference+section
     (these feed the Next.js /api/d1-stats route on Vercel)

JSON shape per file:
    {
        "conference": "big-ten",
        "section": "batters",
        "season": 2026,
        "fetchedAt": "2026-04-18T05:00:00Z",
        "columns": ["full_name", "team_market", "gp", ...],
        "count": 368,
        "players": [ {"full_name": ..., ...}, ... ]
    }

Nothing is written unless nearly every team was fetched, so a bad run exits
non-zero and leaves the previous data alone.

Run manually (needs a PEARatings key on the Plus plan or higher):
    pip install requests openpyxl
    PEAR_API_KEY=... python scripts/fetch_d1_stats.py

Called weekly by .github/workflows/fetch-stats.yml. One run makes about 310
API calls; the plan allows 60 a minute and 10,000 a month.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import openpyxl
import requests
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

API_BASE = "https://api.pearatings.com/v1/softball/d1"
SEASON = int(os.environ.get("STATS_SEASON") or datetime.now(timezone.utc).year)
REQUEST_INTERVAL = 1.1  # seconds between calls; the limit is 60 a minute
MAX_FAILED_TEAMS = 0.05  # give up if more than this share of teams has no stats

# Conferences come from the API, so realignment needs no change here. These
# keep the slugs and display names this repo already uses.
CONFERENCE_NAMES = {
    "Atlantic 10": ("A-10", "a-10"),
    "Coastal Athletic": ("CAA", "caa"),
    "Conference USA": ("C-USA", "c-usa"),
    "Horizon League": ("Horizon", "horizon"),
    "Ivy League": ("Ivy League", "ivy"),
    "Mid-American": ("MAC", "mac"),
    "Missouri Valley": ("MVC", "mvc"),
    "Ohio Valley": ("OVC", "ovc"),
    "Patriot League": ("Patriot", "patriot"),
    "The Summit League": ("Summit", "summit"),
    "West Coast": ("WCC", "wcc"),
    "Western Athletic": ("WAC", "wac"),
}

PLAYER_COLUMNS = {
    "player_id": "player_id",
    "full_name": "player",
    "class": "class",
    "position": "pos",
}

# section -> ({our column: API field}, API field that must be > 0 to count as
# having played, column to sort by). Column names match the older data files.
SECTIONS = {
    "batters": ({
        "gp": "GP", "gs": "GS", "pla": "PA", "ab": "AB", "rs": "R",
        "hits": "H", "doubles": "2B", "triples": "3B", "hr": "HR",
        "rbi": "RBI", "tb": "TB", "bb": "BB", "hbp": "HBP", "so": "SO",
        "sf": "SF", "sh": "SH", "sb": "SB", "cs": "CS",
        "ba": "AVG", "obp": "OBP", "slg": "SLG", "ops": "OPS",
    }, "GP", "pla"),
    "pitchers": ({
        "gp": "p_APP", "gs": "p_GS", "wins": "p_W", "losses": "p_L",
        "sv": "p_SV", "cg": "p_CG", "sho": "p_SHO", "ip": "p_IP",
        "ha": "p_H", "ra": "p_R", "er": "p_ER", "bba": "p_BB", "k": "p_SO",
        "hra": "p_HR", "hbp": "p_HBP", "wp": "p_WP",
        "era": "p_ERA", "whip": "p_WHIP", "baa": "p_BAA",
    }, "p_APP", "ip"),
    "fielding": ({
        "tc": "f_TC", "po": "f_PO", "a": "f_A", "e": "f_E",
        "fpct": "f_FPCT", "dp": "f_DP", "sba": "f_SBA", "csb": "f_CSB",
        "pb": "f_PB",
    }, "f_TC", "tc"),
}

# ---------------------------------------------------------------------------
# Excel styling helpers
# ---------------------------------------------------------------------------
HEADER_FILL = PatternFill("solid", fgColor="1A3A5C")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
ALT_FILL    = PatternFill("solid", fgColor="EEF2F7")
NORM_FILL   = PatternFill("solid", fgColor="FFFFFF")


def style_header_row(ws, col_count):
    for col in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def auto_size_columns(ws):
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            try:
                if cell.value:
                    max_len = max(max_len, len(str(cell.value)))
            except Exception:
                pass
        ws.column_dimensions[col_letter].width = min(max(max_len + 2, 8), 30)


def add_zebra_rows(ws, start_row, end_row, col_count):
    for r in range(start_row, end_row + 1):
        fill = ALT_FILL if r % 2 == 0 else NORM_FILL
        for c in range(1, col_count + 1):
            ws.cell(row=r, column=c).fill = fill


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "the-circle-stats-bot/2.0",
    "Accept": "application/json",
})


class AuthError(Exception):
    pass


def get_json(path, retries=4, **params):
    """GET an API path, pacing calls. Returns None once retries run out."""
    for attempt in range(retries):
        time.sleep(REQUEST_INTERVAL)
        try:
            resp = SESSION.get(f"{API_BASE}/{path}", params=params, timeout=30)
        except requests.RequestException as exc:
            print(f"  {path} {params}: {type(exc).__name__}, attempt {attempt + 1}")
            time.sleep(2 ** attempt)
            continue
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (401, 403):
            raise AuthError(
                f"HTTP {resp.status_code}: check PEAR_API_KEY and that the plan is Plus or higher"
            )
        print(f"  {path} {params}: HTTP {resp.status_code}, attempt {attempt + 1}")
        if resp.status_code == 404:
            return None
        time.sleep(20 if resp.status_code == 429 else 2 ** attempt)
    return None


def conference_name_and_slug(conference):
    if conference in CONFERENCE_NAMES:
        return CONFERENCE_NAMES[conference]
    return conference, re.sub(r"[^a-z0-9]+", "-", conference.lower()).strip("-")


def section_rows(section, team, players):
    fields, played, _ = SECTIONS[section]
    rows = []
    for p in players:
        if not p.get(played):
            continue
        row = {col: p.get(field) for col, field in PLAYER_COLUMNS.items()}
        row["team_market"] = team
        row.update({col: p.get(field) for col, field in fields.items()})
        rows.append(row)
    return rows


def fetch_all():
    """Return ({conference: {section: [row]}}, team count, [teams without stats])."""
    stats = get_json("stats", season=SEASON) or {}
    teams = [(t["Team"], t["Conference"])
             for t in stats.get("stats") or [] if t.get("Conference")]
    result, missing = {}, []
    for i, (team, conference) in enumerate(sorted(teams, key=lambda t: (t[1], t[0])), 1):
        sections = result.setdefault(conference, {s: [] for s in SECTIONS})
        roster = get_json("roster", team=team, season=SEASON) or {}
        found = {s: section_rows(s, team, roster.get("players") or []) for s in SECTIONS}
        if not found["batters"]:
            missing.append(team)
        for section, rows in found.items():
            sections[section].extend(rows)
        if i % 25 == 0:
            print(f"  {i}/{len(teams)} teams", flush=True)
    for sections in result.values():
        for section, rows in sections.items():
            key = SECTIONS[section][2]
            rows.sort(key=lambda r: (-float(r[key] or 0), r["full_name"] or ""))
    return result, len(teams), missing


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def write_json(path, payload, **kwargs):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, **kwargs)


def remove_stale(written):
    """Drop section files for conferences that no longer exist."""
    root = os.path.join("data", "json")
    for slug in os.listdir(root):
        for section in SECTIONS:
            path = os.path.join(root, slug, f"{section}.json")
            if path not in written and os.path.exists(path):
                os.remove(path)


def write_outputs(result):
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wb = openpyxl.Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.append(["Conference", "Category", "Players", "Fetched At"])
    index, written = [], set()

    for conference in sorted(result):
        name, slug = conference_name_and_slug(conference)
        counts = {}
        for section, rows in result[conference].items():
            columns = [*PLAYER_COLUMNS, "team_market", *SECTIONS[section][0]]
            path = os.path.join("data", "json", slug, f"{section}.json")
            write_json(path, {
                "conference": slug, "section": section, "season": SEASON,
                "fetchedAt": fetched_at, "columns": columns,
                "count": len(rows), "players": rows,
            }, separators=(",", ":"))
            written.add(path)

            ws = wb.create_sheet(f"{name} - {section.capitalize()}"[:31])
            ws.append(columns)
            for row in rows:
                ws.append([row[c] for c in columns])
            style_header_row(ws, len(columns))
            add_zebra_rows(ws, 2, len(rows) + 1, len(columns))
            auto_size_columns(ws)
            ws.freeze_panes = "A2"

            summary.append([name, section.capitalize(), len(rows), fetched_at])
            counts[section] = len(rows)
        index.append({"name": name, "slug": slug, "sections": counts})
        print(f"{name}: {counts}")

    style_header_row(summary, 4)
    add_zebra_rows(summary, 2, summary.max_row, 4)
    auto_size_columns(summary)
    summary.freeze_panes = "A2"

    write_json(os.path.join("data", "json", "index.json"), {
        "season": SEASON, "generatedAt": fetched_at, "conferences": index,
    }, indent=2)
    remove_stale(written)
    xlsx_path = os.path.join("data", f"d1_softball_stats_{SEASON}.xlsx")
    wb.save(xlsx_path)
    print(f"Excel saved: {xlsx_path}")


def main():
    key = os.environ.get("PEAR_API_KEY")
    if not key:
        sys.exit("PEAR_API_KEY is not set (GitHub: Settings > Secrets and variables > Actions)")
    SESSION.headers["X-API-Key"] = key

    print(f"Fetching {SEASON} D1 softball stats")
    try:
        result, team_count, missing = fetch_all()
    except AuthError as exc:
        sys.exit(str(exc))
    if missing:
        print(f"No player stats for {len(missing)} teams: {', '.join(missing)}")
    if not team_count or len(missing) > team_count * MAX_FAILED_TEAMS:
        sys.exit(f"FAILED: {len(missing)} of {team_count} teams have no stats; nothing was written")
    write_outputs(result)


if __name__ == "__main__":
    main()
