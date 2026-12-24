#!/usr/bin/env python3
"""
NCAA Division I Softball Stats Scraper
Scrapes all Individual and Team statistics from ncaa.com.
Designed to run nightly via cron / GitHub Actions and overwrite the
canonical data file at data/ncaa/stats.json. The Next.js /api/player-stats
route reads from that file as its primary data source.

Requirements:
    pip install requests beautifulsoup4 lxml
"""

import csv
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

# ── Configuration ─────────────────────────────────────────────────────────────
# Stable, repo-relative output path so the nightly commit overwrites a single
# file instead of accumulating one per run. Override with NCAA_OUT_DIR if you
# want to dump elsewhere when running locally.
OUTPUT_DIR = os.environ.get("NCAA_OUT_DIR", "data/ncaa")
OUTPUT_JSON = os.environ.get("NCAA_OUT_JSON", "stats.json")
WRITE_CSV = os.environ.get("NCAA_WRITE_CSV", "").lower() in ("1", "true", "yes")

# Politeness / anti-throttle tuning. NCAA.com rate-limits a burst of requests
# from a single IP (the GitHub Actions runner) and starts returning HTTP 403
# partway through the run, so we space requests out and jitter the timing
# instead of hammering the site at a fixed cadence.
DELAY_BETWEEN_REQUESTS = float(os.environ.get("NCAA_REQUEST_DELAY", "2.0"))
REQUEST_JITTER = float(os.environ.get("NCAA_REQUEST_JITTER", "1.0"))
MAX_RETRIES = int(os.environ.get("NCAA_MAX_RETRIES", "4"))
RETRY_BASE_DELAY = float(os.environ.get("NCAA_RETRY_BASE", "3.0"))
RETRY_MAX_DELAY = float(os.environ.get("NCAA_RETRY_MAX", "30.0"))
# Fraction of categories allowed to fail before the run is flagged "degraded"
# and exits non-zero so the workflow goes red instead of failing silently.
DEGRADED_THRESHOLD = float(os.environ.get("NCAA_DEGRADED_THRESHOLD", "0.15"))
LOG_FILE = os.environ.get("NCAA_LOG_FILE", "ncaa_scraper.log")

BASE_URL = "https://www.ncaa.com"
# The bare /stats/softball/d1/current URL is a 404, so use a real stat page
# (Batting Average) as the landing page. Every stat page carries the full
# category dropdown that discover_paths() reads.
STATS_LANDING = f"{BASE_URL}/stats/softball/d1/current/individual/271"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    # A Referer that looks like in-site navigation matters: NCAA.com gates
    # content on Referer (the team-logo proxy work hit the same hotlink block).
    "Referer": STATS_LANDING,
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
}

# ── All stat categories (discovered from ncaa.com dropdowns) ─────────────────
# A wrong ID doesn't always fail: it can return a different stat's table. So
# discover_paths() re-checks these against the live dropdown on every run, and
# these values are only the fallback.
INDIVIDUAL_STATS = [
    ("Assists",                        "/stats/softball/d1/current/individual/1301"),
    ("Assists Per Game",               "/stats/softball/d1/current/individual/1302"),
    ("Batting Average",                "/stats/softball/d1/current/individual/271"),
    ("Caught Stealing By",             "/stats/softball/d1/current/individual/1270"),
    ("Complete Games",                 "/stats/softball/d1/current/individual/1231"),
    ("Doubles",                        "/stats/softball/d1/current/individual/1086"),
    ("Doubles Per Game",               "/stats/softball/d1/current/individual/274"),
    ("Earned Run Average",             "/stats/softball/d1/current/individual/276"),
    ("Games Started",                  "/stats/softball/d1/current/individual/1232"),
    ("Hit Batters",                    "/stats/softball/d1/current/individual/594"),
    ("Hit By Pitch",                   "/stats/softball/d1/current/individual/1235"),
    ("Hit by Pitch per Game",          "/stats/softball/d1/current/individual/414"),
    ("Hits",                           "/stats/softball/d1/current/individual/1088"),
    ("Hits Allowed Per Seven Innings", "/stats/softball/d1/current/individual/511"),
    ("Home Runs",                      "/stats/softball/d1/current/individual/514"),
    ("Home Runs Per Game",             "/stats/softball/d1/current/individual/272"),
    ("Innings Pitched",                "/stats/softball/d1/current/individual/1267"),
    ("On Base Percentage",             "/stats/softball/d1/current/individual/510"),
    ("Pitching Appearances",           "/stats/softball/d1/current/individual/1233"),
    ("RBIs",                           "/stats/softball/d1/current/individual/865"),
    ("Runs",                           "/stats/softball/d1/current/individual/1298"),
    ("Runs Batted In Per Game",        "/stats/softball/d1/current/individual/273"),
    ("Runs per Game",                  "/stats/softball/d1/current/individual/353"),
    ("Sacrifice Bunts per game",       "/stats/softball/d1/current/individual/413"),
    ("Sacrifice Flies",                "/stats/softball/d1/current/individual/507"),
    ("Saves",                          "/stats/softball/d1/current/individual/280"),
    ("Shutouts",                       "/stats/softball/d1/current/individual/540"),
    ("Slugging Percentage",            "/stats/softball/d1/current/individual/343"),
    ("Stolen Base Percentage",         "/stats/softball/d1/current/individual/1290"),
    ("Stolen Bases",                   "/stats/softball/d1/current/individual/1243"),
    ("Stolen Bases Per Game",          "/stats/softball/d1/current/individual/277"),
    ("Strikeout-to-Walk Ratio",        "/stats/softball/d1/current/individual/1187"),
    ("Strikeouts",                     "/stats/softball/d1/current/individual/539"),
    ("Strikeouts Per Seven Innings",   "/stats/softball/d1/current/individual/278"),
    ("Total Bases",                    "/stats/softball/d1/current/individual/1151"),
    ("Toughest to Strike Out",         "/stats/softball/d1/current/individual/354"),
    ("Triples",                        "/stats/softball/d1/current/individual/515"),
    ("Triples Per Game",               "/stats/softball/d1/current/individual/275"),
    ("Victories",                      "/stats/softball/d1/current/individual/279"),
    ("WHIP",                           "/stats/softball/d1/current/individual/1237"),
    ("Walks Allowed Per Seven Innings","/stats/softball/d1/current/individual/512"),
    ("Walks Per Game",                 "/stats/softball/d1/current/individual/344"),
]

TEAM_STATS = [
    ("Batting Average",                 "/stats/softball/d1/current/team/281"),
    ("Double Plays",                    "/stats/softball/d1/current/team/1225"),
    ("Double Plays per Game",           "/stats/softball/d1/current/team/350"),
    ("Doubles",                         "/stats/softball/d1/current/team/1224"),
    ("Doubles per Game",                "/stats/softball/d1/current/team/346"),
    ("Earned Run Average",              "/stats/softball/d1/current/team/282"),
    ("Fielding Percentage",             "/stats/softball/d1/current/team/283"),
    ("Hit Batters",                     "/stats/softball/d1/current/team/595"),
    ("Hit By Pitch",                    "/stats/softball/d1/current/team/1234"),
    ("Hits",                            "/stats/softball/d1/current/team/1229"),
    ("Hits Allowed Per Seven Innings",  "/stats/softball/d1/current/team/1230"),
    ("Home Runs",                       "/stats/softball/d1/current/team/1228"),
    ("Home Runs per game",              "/stats/softball/d1/current/team/345"),
    ("On Base Percentage",              "/stats/softball/d1/current/team/862"),
    ("RBIs Per Game",                   "/stats/softball/d1/current/team/1300"),
    ("Runs Batted In",                  "/stats/softball/d1/current/team/1299"),
    ("Scoring",                         "/stats/softball/d1/current/team/284"),
    ("Shutouts",                        "/stats/softball/d1/current/team/1084"),
    ("Slugging Percentage",             "/stats/softball/d1/current/team/349"),
    ("Stolen Bases per Game",           "/stats/softball/d1/current/team/348"),
    ("Strikeout-to-Walk Ratio",         "/stats/softball/d1/current/team/1188"),
    ("Team Strikeouts Per Seven Innings","/stats/softball/d1/current/team/864"),
    ("Total Runs",                      "/stats/softball/d1/current/team/1238"),
    ("Total Sacrifice Bunts",           "/stats/softball/d1/current/team/1241"),
    ("Total Sacrifice Flies",           "/stats/softball/d1/current/team/1242"),
    ("Total Stolen Bases",              "/stats/softball/d1/current/team/1239"),
    ("Triple Plays",                    "/stats/softball/d1/current/team/1246"),
    ("Triples",                         "/stats/softball/d1/current/team/1227"),
    ("Triples per Game",                "/stats/softball/d1/current/team/347"),
    ("WHIP",                            "/stats/softball/d1/current/team/1236"),
    ("WL Percentage",                   "/stats/softball/d1/current/team/320"),
    ("Walks",                           "/stats/softball/d1/current/team/1223"),
]

# ── Logging setup ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


# ── Core scraping functions ───────────────────────────────────────────────────
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def polite_sleep():
    """Pause between requests with jitter so we don't hammer NCAA.com at a
    fixed, easily-throttled cadence."""
    time.sleep(DELAY_BETWEEN_REQUESTS + random.uniform(0, REQUEST_JITTER))


def fetch_page(url: str):
    """Fetch a URL and return a BeautifulSoup object, with retries.

    HTTP 403/429 are treated as retryable: NCAA.com hands those out when it
    rate-limits the runner IP mid-run, and a jittered exponential backoff
    gives the throttle time to relax before the next category."""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = SESSION.get(url, timeout=30)
            resp.raise_for_status()
            return BeautifulSoup(resp.text, "lxml")
        except requests.RequestException as e:
            status = getattr(e.response, "status_code", None)
            if status == 404:
                # The page doesn't exist (bad stat ID); retrying can't help.
                log.error(f"HTTP 404 for {url}: stat ID is probably wrong")
                return None
            log.warning(
                f"Attempt {attempt}/{MAX_RETRIES} failed for {url}"
                f"{f' (HTTP {status})' if status else ''}: {e}"
            )
            if attempt < MAX_RETRIES:
                backoff = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), RETRY_MAX_DELAY)
                time.sleep(backoff + random.uniform(0, REQUEST_JITTER))
    log.error(f"All retries exhausted for {url}")
    return None


def get_max_page(soup) -> int:
    """Find the highest page number in the pagination links."""
    max_page = 1
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/p" in href:
            parts = href.rsplit("/p", 1)
            if len(parts) == 2 and parts[1].isdigit():
                max_page = max(max_page, int(parts[1]))
    return max_page


def parse_table(soup):
    """Extract headers and rows from the stats table."""
    table = soup.find("table")
    if not table:
        return [], []

    thead = table.find("thead")
    headers = [th.get_text(strip=True) for th in thead.find_all("th")] if thead else []

    rows = []
    tbody = table.find("tbody")
    if tbody:
        for tr in tbody.find_all("tr"):
            cells = [td.get_text(strip=True) for td in tr.find_all("td")]
            if cells:
                rows.append(cells)

    return headers, rows


def discover_paths() -> dict:
    """Read {(stat_type, name): path} from NCAA's category dropdown.

    Returns {} if the page can't be fetched, leaving the hardcoded paths."""
    soup = fetch_page(STATS_LANDING)
    if not soup:
        return {}
    paths = {}
    for option in soup.find_all("option"):
        path = option.get("value") or ""
        match = re.fullmatch(r"/stats/softball/d1/current/(individual|team)/\d+", path)
        if match:
            paths[(match.group(1), option.get_text(strip=True))] = path
    return paths


def resolve_path(paths: dict, stat_type: str, name: str, fallback: str) -> str:
    """Prefer the live dropdown's path for a category over the hardcoded one."""
    path = paths.get((stat_type, name))
    if path is None:
        if paths:
            log.warning(f"'{name}' ({stat_type}) is not in NCAA's dropdown; using {fallback}")
        return fallback
    if path != fallback:
        log.warning(f"'{name}' ({stat_type}) moved: {fallback} -> {path}")
    return path


def scrape_stat_category(name: str, path: str) -> dict:
    """Scrape all pages for a single stat category."""
    url = BASE_URL + path
    log.info(f"  Scraping: {name} ({url})")

    soup = fetch_page(url)
    if not soup:
        return {"category": name, "status": "fetch_error", "headers": [], "rows": []}

    headers, rows = parse_table(soup)
    if not headers:
        log.info(f"    → No data available for '{name}'")
        return {"category": name, "status": "no_data", "headers": [], "rows": []}

    max_page = get_max_page(soup)
    log.info(f"    → {len(rows)} rows on page 1 of {max_page}")

    for page in range(2, max_page + 1):
        polite_sleep()
        page_soup = fetch_page(f"{url}/p{page}")
        if page_soup:
            _, page_rows = parse_table(page_soup)
            rows.extend(page_rows)
            log.info(f"    → Page {page}: +{len(page_rows)} rows (total {len(rows)})")

    records = []
    for row in rows:
        record = {headers[i]: row[i] if i < len(row) else "" for i in range(len(headers))}
        records.append(record)

    return {
        "category": name,
        "status": "ok",
        "headers": headers,
        "total_rows": len(records),
        "pages": max_page,
        "rows": records,
    }


# ── Output helpers ────────────────────────────────────────────────────────────
def save_json(data: dict, filepath: str):
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    # Indent-free + sorted keys keeps git diffs minimal on stable categories
    # while still being human-readable when piped through jq.
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=False)
    log.info(f"JSON saved → {filepath}")


def load_previous(filepath: str) -> dict:
    """Load the existing snapshot so we can carry forward last-known-good
    rows for any category that fails to fetch on this run."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def merge_with_previous(new: dict, prev: dict) -> int:
    """Carry forward rows from `prev` for any category in `new` that failed to
    fetch (fetch_error / no_data) but previously had real data. Such entries
    are marked status='stale' so consumers can tell the data wasn't refreshed
    today. Mutates `new` in place; returns the number of carried-forward
    categories."""
    carried = 0
    prev_scraped = (prev.get("metadata") or {}).get("scraped", "")

    for stat_type in ("individual", "team"):
        prev_cats = prev.get(stat_type) or {}
        for name, fresh in new.get(stat_type, {}).items():
            if fresh.get("status") == "ok":
                continue
            old = prev_cats.get(name)
            if not old:
                continue
            old_rows = old.get("rows") or []
            if old.get("status") in ("ok", "stale") and old_rows:
                new[stat_type][name] = {
                    "category": name,
                    "status": "stale",
                    "headers": old.get("headers", []),
                    "total_rows": old.get("total_rows", len(old_rows)),
                    "pages": old.get("pages", 1),
                    "rows": old_rows,
                    # What this run actually saw, and when the data was last good.
                    "fetch_status": fresh.get("status"),
                    "last_ok_scraped": old.get("last_ok_scraped") or prev_scraped,
                }
                carried += 1
    return carried


def save_csv(data: dict, filepath: str):
    """Write all categories to a single CSV (optional)."""
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        writer = None
        for stat_type in ("individual", "team"):
            for cat_data in data.get(stat_type, {}).values():
                if cat_data["status"] != "ok" or not cat_data["rows"]:
                    continue
                fieldnames = ["stat_type", "category"] + cat_data["headers"]
                if writer is None:
                    writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                    writer.writeheader()
                for row in cat_data["rows"]:
                    writer.writerow({"stat_type": stat_type, "category": cat_data["category"], **row})
    log.info(f"CSV saved  → {filepath}")


# ── Main ──────────────────────────────────────────────────────────────────────
def run():
    log.info("=" * 60)
    log.info("NCAA DI Softball Stats Scraper — starting run")
    log.info("=" * 60)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    json_path = os.path.join(OUTPUT_DIR, OUTPUT_JSON)
    previous = load_previous(json_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    result = {
        "metadata": {
            "sport": "NCAA Division I Softball",
            "season": "Current (2025-26)",
            "scraped": now_iso,
            "source": "https://www.ncaa.com/stats/softball/d1/current",
        },
        "individual": {},
        "team": {},
    }

    paths = discover_paths()
    if not paths:
        log.warning("Could not read NCAA's category dropdown; using hardcoded stat IDs")
    polite_sleep()

    log.info(f"Scraping {len(INDIVIDUAL_STATS)} individual stat categories...")
    for name, path in INDIVIDUAL_STATS:
        result["individual"][name] = scrape_stat_category(
            name, resolve_path(paths, "individual", name, path)
        )
        polite_sleep()

    log.info(f"Scraping {len(TEAM_STATS)} team stat categories...")
    for name, path in TEAM_STATS:
        result["team"][name] = scrape_stat_category(
            name, resolve_path(paths, "team", name, path)
        )
        polite_sleep()

    # Don't let a throttled run blank out categories that were good yesterday:
    # carry forward last-known-good rows (marked stale) so the site degrades
    # gracefully instead of going empty.
    carried = merge_with_previous(result, previous)
    if carried:
        log.info(f"Carried forward {carried} stale categories from previous snapshot")

    total_cats = len(INDIVIDUAL_STATS) + len(TEAM_STATS)
    # Count this run's live-fetch failures, including ones the merge rewrote to
    # "stale" (their original status is preserved in `fetch_status`). Counting
    # only the current `fetch_error` status would let a throttled run that had
    # prior data to carry forward report ~0 errors and stay green.
    fetch_errors = sum(
        1
        for d in (result["individual"], result["team"])
        for v in d.values()
        if v.get("status") == "fetch_error" or v.get("fetch_status") == "fetch_error"
    )
    stale = sum(
        1
        for d in (result["individual"], result["team"])
        for v in d.values()
        if v.get("status") == "stale"
    )
    ok_ind = sum(1 for v in result["individual"].values() if v["status"] == "ok")
    ok_team = sum(1 for v in result["team"].values() if v["status"] == "ok")
    total_rows = sum(
        v.get("total_rows", 0) or 0
        for d in (result["individual"], result["team"])
        for v in d.values()
    )

    error_ratio = fetch_errors / total_cats if total_cats else 0.0
    degraded = error_ratio > DEGRADED_THRESHOLD

    result["metadata"].update(
        {
            "categories_total": total_cats,
            "categories_ok": ok_ind + ok_team,
            "categories_stale": stale,
            "categories_fetch_error": fetch_errors,
            "degraded": degraded,
        }
    )

    save_json(result, json_path)

    if WRITE_CSV:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        save_csv(result, os.path.join(OUTPUT_DIR, f"ncaa_softball_stats_{timestamp}.csv"))

    log.info(f"Done — {ok_ind}/{len(INDIVIDUAL_STATS)} individual, {ok_team}/{len(TEAM_STATS)} team categories")
    log.info(f"Total data rows: {total_rows}")
    log.info(f"fetch_error: {fetch_errors}/{total_cats} ({error_ratio:.0%}), carried-forward stale: {stale}")
    log.info("=" * 60)

    write_step_summary(ok_ind + ok_team, stale, fetch_errors, total_cats, total_rows, degraded)

    if degraded:
        log.error(
            f"DEGRADED: {fetch_errors}/{total_cats} categories failed to fetch "
            f"(>{DEGRADED_THRESHOLD:.0%} threshold). See the log: HTTP 404 means a wrong stat ID, 403/429 means throttling. "
            f"Carried-forward data was committed, but exiting non-zero to flag the run."
        )
        sys.exit(1)


def write_step_summary(ok, stale, errors, total, rows, degraded):
    """Surface a run summary in the GitHub Actions UI when available."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    state = "⚠️ DEGRADED" if degraded else "✅ OK"
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(
                f"### NCAA Softball Scrape — {state}\n\n"
                f"| Metric | Value |\n| --- | --- |\n"
                f"| Categories OK | {ok}/{total} |\n"
                f"| Carried forward (stale) | {stale} |\n"
                f"| Fetch errors | {errors}/{total} |\n"
                f"| Total rows | {rows} |\n"
            )
    except OSError as e:
        log.warning(f"Could not write step summary: {e}")


if __name__ == "__main__":
    run()
