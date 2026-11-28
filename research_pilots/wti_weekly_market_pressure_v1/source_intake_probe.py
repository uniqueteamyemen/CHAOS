from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


EIA_ARCHIVE = "https://www.eia.gov/petroleum/supply/weekly/archive/"
EIA_RELEASE_PAGE = "https://www.eia.gov/petroleum/supply/weekly/"
FRED_ENDPOINT = "https://api.stlouisfed.org/fred/series/observations"
GDELT_LASTUPDATE = "https://data.gdeltproject.org/gdeltv2/lastupdate.txt"
NOAA_VERSION = "https://www.ncei.noaa.gov/pub/data/ghcn/daily/ghcnd-version.txt"
SAMPLE_YEARS = (2012, 2014, 2016, 2018, 2020, 2022, 2024, 2026)
FRED_SERIES = ("WCOILWTICO", "DTWEXBGS", "DGS10")
USER_AGENT = "CHAOS-F1-Source-Intake/1.0 (+https://github.com/uniqueteamyemen/CHAOS)"


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attrs_map = dict(attrs)
        href = attrs_map.get("href")
        if href:
            self.items.append({"href": html.unescape(href), "title": attrs_map.get("title") or "", "text": ""})

    def handle_data(self, data: str) -> None:
        if self.items:
            self.items[-1]["text"] += data.strip()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_request_url(url: str) -> str:
    """Return a diagnostic URL with credential-like query parameters redacted."""
    parts = urlsplit(url)
    sensitive_names = {"api_key", "apikey", "key", "token", "access_token"}
    query = [
        (name, "[REDACTED]" if name.lower() in sensitive_names else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def request_bytes(url: str, *, timeout: int = 45, retries: int = 4) -> bytes:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with urlopen(req, timeout=timeout) as response:
                body = response.read()
                if not body:
                    raise ValueError("EMPTY_RESPONSE")
                return body
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(min(2 ** attempt, 8))
    if isinstance(last_error, HTTPError):
        error_summary = f"HTTP_ERROR:{last_error.code}:{last_error.reason}"
    elif isinstance(last_error, URLError):
        error_summary = "URL_ERROR"
    elif isinstance(last_error, TimeoutError):
        error_summary = "TIMEOUT"
    else:
        error_summary = type(last_error).__name__ if last_error else "UNKNOWN_ERROR"
    raise RuntimeError(
        f"REQUEST_FAILED:{safe_request_url(url)}:{error_summary}"
    ) from None


def write_raw(root: Path, rel: str, body: bytes) -> dict[str, Any]:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return {
        "path": rel.replace("\\", "/"),
        "size_bytes": len(body),
        "sha256": sha256(body),
    }


def text_content(document: str) -> str:
    # Preserve enough text for source metadata extraction without third-party HTML parsers.
    class Text(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.parts: list[str] = []
        def handle_data(self, data: str) -> None:
            val = data.strip()
            if val:
                self.parts.append(val)
    parser = Text()
    parser.feed(document)
    return " ".join(parser.parts)


def discover_eia_issues(archive_html: str) -> list[dict[str, str]]:
    parser = Links()
    parser.feed(archive_html)
    found: dict[str, dict[str, str]] = {}
    pattern = re.compile(
        r"(?:^|/)archive/(?P<year>20\d{2})/(?P<folder>20\d{2}_\d{2}_\d{2})/"
        r"wpsr_(?P<issue>20\d{2}_\d{2}_\d{2})\.php(?:$|[?#])",
        re.IGNORECASE,
    )
    for item in parser.items:
        match = pattern.search(item["href"])
        if not match:
            continue
        issue = match.group("issue")
        found[issue] = {
            "year": match.group("year"),
            "issue_date": issue.replace("_", "-"),
            "report_url": urljoin(EIA_ARCHIVE, item["href"]),
            "issue_folder": match.group("folder"),
        }
    return sorted(found.values(), key=lambda row: row["issue_date"])


def choose_samples(issues: list[dict[str, str]], years: tuple[int, ...]) -> list[dict[str, str]]:
    chosen: dict[str, dict[str, str]] = {}
    for year in years:
        group = [row for row in issues if int(row["year"]) == year]
        if not group:
            continue
        chosen[group[0]["issue_date"]] = group[0]
        chosen[group[-1]["issue_date"]] = group[-1]
    return [chosen[key] for key in sorted(chosen)]


def parse_eia_issue(issue: dict[str, str], raw_root: Path) -> dict[str, Any]:
    page_bytes = request_bytes(issue["report_url"])
    page = page_bytes.decode("utf-8", "replace")
    raw_page = write_raw(raw_root, f"eia_wpsr/{issue['issue_date']}/issue.html", page_bytes)
    visible = re.sub(r"\s+", " ", text_content(page).replace("\xa0", " ")).strip()

    data_ending = None
    release_date_text = None
    heading = re.search(
        r"Data\s+for\s+week\s+ending\s+([^|]+?)\s*\|\s*Release\s+Date\s*:\s*(.*?)(?=\s+(?:XLS|CSV|JSON|PDF|full report)\b|\s*\||$)",
        visible,
        re.IGNORECASE,
    )
    if heading:
        data_ending = heading.group(1).strip(" ,")
        release_date_text = heading.group(2).strip(" ,")

    release_date_iso = None
    if release_date_text:
        try:
            release_date_iso = datetime.strptime(
                release_date_text, "%B %d, %Y"
            ).date().isoformat()
        except ValueError:
            release_date_iso = None
    release_date_verified = release_date_iso == issue["issue_date"]

    parser = Links()
    parser.feed(page)
    table_urls: dict[str, str] = {}
    for item in parser.items:
        href = item["href"]
        for table_name in ("table1.csv", "table4.csv", "table11.csv"):
            if href.lower().endswith(table_name):
                table_urls[table_name] = urljoin(issue["report_url"], href)

    # Only use an exact clock time when the issue page explicitly publishes
    # the "Released at" matrix. Older archive issues remain date precision.
    release_time = None
    release_cell_index = None
    has_release_matrix = (
        re.search(r"\bReleased\s+at\b", page, re.IGNORECASE) is not None
        and re.search(r"\b10:30\s+a\.m\.", page, re.IGNORECASE) is not None
        and re.search(r"\b1:00\s+p\.m\.", page, re.IGNORECASE) is not None
    )
    if has_release_matrix:
        table4_row = re.search(
            r"<tr\b[^>]*>(?:(?!</tr>).)*Stocks of Crude Oil(?:(?!</tr>).)*table4\.csv(?:(?!</tr>).)*</tr>",
            page,
            re.IGNORECASE | re.DOTALL,
        )
        if table4_row:
            cells = re.findall(
                r"<td\b[^>]*>.*?</td>",
                table4_row.group(0),
                re.IGNORECASE | re.DOTALL,
            )
            for index, cell_html in enumerate(cells):
                if "table4.csv" not in cell_html.lower():
                    continue
                release_cell_index = index
                if index in (2, 3):
                    release_time = "10:30 AM"
                elif index == 4:
                    release_time = "1:00 PM"
                break

    release_at_utc = None
    if release_time and release_date_verified:
        try:
            date_part = datetime.strptime(release_date_iso, "%Y-%m-%d").date()
            clock = datetime.strptime(release_time, "%I:%M %p").time()
            local_dt = datetime.combine(
                date_part, clock, tzinfo=ZoneInfo("America/New_York")
            )
            release_at_utc = (
                local_dt.astimezone(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
        except ValueError:
            release_at_utc = None

    table_rows: dict[str, Any] = {}
    table_hashes: dict[str, Any] = {}
    for table_name in ("table1.csv", "table4.csv", "table11.csv"):
        table_url = table_urls.get(table_name)
        if not table_url:
            table_rows[table_name] = {
                "status": "NOT_PUBLISHED_IN_THIS_ISSUE",
                "required": table_name in {"table1.csv", "table4.csv"},
            }
            continue
        try:
            body = request_bytes(table_url)
            if body.lstrip().startswith(b"<html") or b"<!doctype html" in body[:512].lower():
                raise ValueError("HTML_RETURNED_INSTEAD_OF_CSV")
            raw = write_raw(raw_root, f"eia_wpsr/{issue['issue_date']}/{table_name}", body)
            table_hashes[table_name] = {**raw, "source_url": table_url}
            decoded = body.decode("utf-8-sig", "replace")
            rows = list(csv.reader(decoded.splitlines()))
            nonempty = [row for row in rows if any(cell.strip() for cell in row)]
            table_rows[table_name] = {
                "status": "READ",
                "source_url": table_url,
                "row_count": len(nonempty),
                "first_rows": nonempty[:6],
                "header_candidates": nonempty[:4],
                "raw_file": raw,
            }
        except Exception as exc:
            table_rows[table_name] = {
                "status": "FAILED",
                "reason": str(exc),
                "source_url": table_url,
            }

    return {
        **issue,
        "data_ending_source_text": data_ending,
        "release_date_source_text": release_date_text,
        "release_date_source": release_date_iso,
        "release_date_verified": release_date_verified,
        "release_time_source_text": release_time,
        "release_cell_index": release_cell_index,
        "available_at": release_at_utc,
        "available_at_precision": (
            "SECOND" if release_at_utc
            else "DATE_ONLY" if release_date_verified
            else "UNKNOWN"
        ),
        "release_timestamp_status": (
            "EXACT_TIME_FOUND" if release_at_utc
            else "DATE_ONLY" if release_date_verified
            else "RELEASE_DATE_UNVERIFIED"
        ),
        "issue_page_sha256": raw_page["sha256"],
        "tables": table_rows,
        "table_raw_files": table_hashes,
    }

def probe_fred(api_key: str | None, observation_start: str, observation_end: str, raw_root: Path) -> dict[str, Any]:
    if not api_key:
        return {
            "status": "BLOCKED_CREDENTIAL",
            "reason": "FRED_API_KEY secret is not configured",
            "series": {},
        }
    results: dict[str, Any] = {}
    for series_id in FRED_SERIES:
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": observation_start,
            "observation_end": observation_end,
            "output_type": "4",
        }
        url = FRED_ENDPOINT + "?" + urlencode(params)
        try:
            body = request_bytes(url)
            payload = json.loads(body.decode("utf-8"))
            if payload.get("error_code"):
                raise ValueError(f"FRED_API_ERROR:{payload.get('error_code')}:{payload.get('error_message')}")
            observations = payload.get("observations", [])
            rows = [row for row in observations if row.get("value") not in (None, ".", "")]
            dates = [row.get("date") for row in rows if row.get("date")]
            vintage_dates = [row.get("realtime_start") for row in rows if row.get("realtime_start")]
            raw = write_raw(raw_root, f"fred_alfred/{series_id}_output_type_4.json", body)
            results[series_id] = {
                "status": "READ",
                "series_id": series_id,
                "observation_count": len(rows),
                "first_observation_date": min(dates) if dates else None,
                "last_observation_date": max(dates) if dates else None,
                "vintage_date_count": len(set(vintage_dates)),
                "vintage_date_precision": "DATE",
                "available_at_exact_timestamp": False,
                "output_type": 4,
                "interpretation": "Initial-release observations; vintage dates are date-precision and are not represented as exact intraday timestamps.",
                "raw_file": raw,
            }
        except Exception as exc:
            results[series_id] = {"status": "FAILED", "reason": str(exc)}
    required = all(results.get(series_id, {}).get("status") == "READ" for series_id in FRED_SERIES)
    return {
        "status": "READ" if required else "PARTIAL",
        "source": "FRED/ALFRED",
        "series": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--start-date", default="2012-01-01")
    parser.add_argument("--end-date", default=datetime.now(timezone.utc).date().isoformat())
    parser.add_argument("--sample-years", default=",".join(map(str, SAMPLE_YEARS)))
    args = parser.parse_args()

    output = Path(args.output)
    raw_root = output / "raw"
    raw_root.mkdir(parents=True, exist_ok=True)
    run_started = utc_now()
    report: dict[str, Any] = {
        "artifact_type": "CHAOS_WTI_WEEKLY_SOURCE_INTAKE_PREFLIGHT_V1",
        "status": "STARTED",
        "run_started_utc": run_started,
        "contract_ids": [
            "CHAOS_F1_WTI_WEEKLY_REALIZED_VOLATILITY_V1",
            "CHAOS_WTI_WEEKLY_SOURCE_INTAKE_CONTRACT_V1",
        ],
        "scope": {
            "start_date": args.start_date,
            "end_date": args.end_date,
            "raw_committed_to_git": False,
            "panel_built": False,
            "P4_executed": False,
            "Engine2_activated": False,
        },
        "sources": {},
        "limitations": [],
    }

    try:
        archive_body = request_bytes(EIA_ARCHIVE)
        archive_raw = write_raw(raw_root, "eia_wpsr/archive_index.html", archive_body)
        archive_html = archive_body.decode("utf-8", "replace")
        issues = discover_eia_issues(archive_html)
        in_range = [
            row for row in issues
            if args.start_date <= row["issue_date"] <= args.end_date
        ]
        years = tuple(int(part) for part in args.sample_years.split(",") if part.strip())
        samples = choose_samples(in_range, years)
        sample_results = [parse_eia_issue(issue, raw_root) for issue in samples]
        eia_success = sum(
            item.get("release_date_verified") is True
            and item.get("tables", {}).get("table1.csv", {}).get("status") == "READ"
            and item.get("tables", {}).get("table4.csv", {}).get("status") == "READ"
            for item in sample_results
        )
        report["sources"]["eia_wpsr"] = {
            "status": "READ" if samples and eia_success == len(samples) else "PARTIAL",
            "archive_index_url": EIA_ARCHIVE,
            "archive_index_raw_file": archive_raw,
            "issue_count_in_range": len(in_range),
            "issue_count_by_year": {
                str(year): sum(int(row["year"]) == year for row in in_range)
                for year in sorted({int(row["year"]) for row in in_range})
            },
            "sampled_issue_count": len(samples),
            "sampled_issues_with_required_tables1_and_4_and_verified_release_date": eia_success,
            "sampled_issues_with_table1": sum(item.get("tables", {}).get("table1.csv", {}).get("status") == "READ" for item in sample_results),
            "sampled_issues_with_table4": sum(item.get("tables", {}).get("table4.csv", {}).get("status") == "READ" for item in sample_results),
            "sampled_issues_with_verified_release_date": sum(item.get("release_date_verified") is True for item in sample_results),
            "sampled_issues_with_optional_table11": sum(
                item.get("tables", {}).get("table11.csv", {}).get("status") == "READ"
                for item in sample_results
            ),
            "sampled_issues_with_exact_table4_available_at": sum(
                item.get("available_at") is not None for item in sample_results
            ),
            "sampled_issues": sample_results,
            "table1_role": "U.S. petroleum balance sheet and weekly flow/supply features",
            "table4_role": "Weekly crude oil and petroleum product stocks",
            "table11_role": "Legacy spot-price table, optional where still published",
            "available_at_policy": "Exact timestamp only from an explicit issue-page Released at matrix; otherwise validated DATE_ONLY with strictly-later decision-date eligibility. No timestamp is fabricated.",
        }
    except Exception as exc:
        report["sources"]["eia_wpsr"] = {"status": "FAILED", "reason": str(exc)}

    fred = probe_fred(
        os.environ.get("FRED_API_KEY"),
        args.start_date,
        args.end_date,
        raw_root,
    )
    report["sources"]["fred_alfred"] = fred
    report["sources"]["gdelt"] = {"status": "NOT_YET_HISTORICALLY_VALIDATED"}
    try:
        body = request_bytes(GDELT_LASTUPDATE)
        report["sources"]["gdelt"] = {
            "status": "CURRENT_FEED_READ",
            "historical_vintages_validated": False,
            "raw_file": write_raw(raw_root, "gdelt/lastupdate.txt", body),
            "interpretation": "Latest feed access only; no historical coverage claim.",
        }
    except Exception as exc:
        report["sources"]["gdelt"] = {"status": "FAILED", "reason": str(exc)}

    try:
        body = request_bytes(NOAA_VERSION)
        version_text = body.decode("utf-8", "replace").strip()
        report["sources"]["noaa_ghcnd"] = {
            "status": "CURRENT_VERSION_READ",
            "historical_vintages_validated": False,
            "version_text": version_text[:2000],
            "raw_file": write_raw(raw_root, "noaa_ghcnd/ghcnd-version.txt", body),
            "interpretation": "Latest version only; historic point-in-time versions are not admitted by this probe.",
        }
    except Exception as exc:
        report["sources"]["noaa_ghcnd"] = {"status": "FAILED", "reason": str(exc)}

    required_ok = (
        report["sources"].get("eia_wpsr", {}).get("status") == "READ"
        and report["sources"].get("fred_alfred", {}).get("status") == "READ"
    )
    report["status"] = "SOURCE_PREFLIGHT_COMPLETE" if required_ok else "PARTIAL_SOURCE_ACCESS"
    report["panel_ready"] = False
    report["p4_ready"] = False
    report["run_completed_utc"] = utc_now()
    report["decision"] = (
        "Proceed to full frozen panel extraction only after source-specific date/vintage semantics "
        "and table schema have been inspected. This preflight has not produced a forecasting dataset."
    )
    output.mkdir(parents=True, exist_ok=True)
    (output / "source_intake_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with (output / "SHA256SUMS.txt").open("w", encoding="utf-8") as handle:
        for path in sorted(raw_root.rglob("*")):
            if path.is_file():
                handle.write(f"{sha256(path.read_bytes())}  {path.relative_to(output).as_posix()}\n")
        report_path = output / "source_intake_report.json"
        handle.write(f"{sha256(report_path.read_bytes())}  source_intake_report.json\n")

    if "GITHUB_STEP_SUMMARY" in os.environ:
        summary = os.environ["GITHUB_STEP_SUMMARY"]
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("# WTI weekly source-intake preflight\n\n")
            handle.write(f"- Status: **{report['status']}**\n")
            handle.write(f"- EIA archive issues indexed: {report['sources'].get('eia_wpsr', {}).get('issue_count_in_range', 'n/a')}\n")
            handle.write(f"- EIA sample tables read: {eia_success if 'eia_success' in locals() else 'n/a'}/{len(samples) if 'samples' in locals() else 'n/a'}\n")
            handle.write(f"- FRED/ALFRED: **{fred['status']}**\n")
            handle.write("- Panel built: **No**\n- P4 executed: **No**\n")

    return 0 if required_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
