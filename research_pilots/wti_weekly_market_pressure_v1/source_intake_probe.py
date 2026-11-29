from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import html
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from xml.etree import ElementTree as ET
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


EIA_ARCHIVE = "https://www.eia.gov/petroleum/supply/weekly/archive/"
EIA_RELEASE_PAGE = "https://www.eia.gov/petroleum/supply/weekly/"
FRED_ENDPOINT = "https://api.stlouisfed.org/fred/series/observations"
FRED_MAX_VINTAGE_DATES = 2000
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


def redact_diagnostic_text(value: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove credential material before diagnostics enter logs or artifacts."""
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(
        r"(?i)\b(api_key|apikey|access_token|token)=([^&\s\"'<>]+)",
        r"\1=[REDACTED]",
        value,
    )
    return value[:500]


def safe_request_url(url: str, secrets: tuple[str, ...] = ()) -> str:
    """Return a diagnostic URL with credential-like query parameters redacted."""
    parts = urlsplit(url)
    sensitive_names = {"api_key", "apikey", "key", "token", "access_token"}
    query = [
        (name, "[REDACTED]" if name.lower() in sensitive_names else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    sanitized = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return redact_diagnostic_text(sanitized, secrets)


def http_error_message(error: HTTPError, secrets: tuple[str, ...] = ()) -> str:
    """Extract a bounded, sanitized FRED error message without retaining the response body."""
    try:
        body = error.read(8192)
    except Exception:
        body = b""

    message = None
    if body:
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
            if isinstance(payload, dict):
                message = payload.get("error_message") or payload.get("message")
        except (json.JSONDecodeError, UnicodeDecodeError):
            try:
                root = ET.fromstring(body)
                node = root if root.tag.lower().endswith("error") else root.find(".//error")
                if node is not None:
                    message = node.attrib.get("message") or node.findtext("message")
            except ET.ParseError:
                message = None

    detail = redact_diagnostic_text(str(message), secrets) if message else redact_diagnostic_text(str(error.reason), secrets)
    return f"HTTP_ERROR:{error.code}:{detail}"


def request_bytes(
    url: str,
    *,
    timeout: int = 45,
    retries: int = 4,
    redact_values: tuple[str, ...] = (),
) -> bytes:
    """GET bytes; retry only transient transport/server/rate-limit errors."""
    last_error: Exception | None = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with urlopen(req, timeout=timeout) as response:
                body = response.read()
                if not body:
                    raise ValueError("EMPTY_RESPONSE")
                return body
        except HTTPError as exc:
            last_error = exc
            retryable = exc.code in {408, 425, 429} or 500 <= exc.code <= 599
            if not retryable or attempt + 1 >= attempts:
                break
        except (URLError, TimeoutError, ValueError) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
        if attempt + 1 < attempts:
            time.sleep(min(2 ** attempt, 8))

    if isinstance(last_error, HTTPError):
        error_summary = http_error_message(last_error, redact_values)
    elif isinstance(last_error, URLError):
        error_summary = "URL_ERROR"
    elif isinstance(last_error, TimeoutError):
        error_summary = "TIMEOUT"
    elif isinstance(last_error, ValueError):
        error_summary = str(last_error)
    else:
        error_summary = type(last_error).__name__ if last_error else "UNKNOWN_ERROR"

    safe_url = safe_request_url(url, redact_values)
    raise RuntimeError(f"REQUEST_FAILED:{safe_url}:{error_summary}") from None


def write_raw(root: Path, rel: str, body: bytes) -> dict[str, Any]:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return {
        "path": rel.replace("\\", "/"),
        "size_bytes": len(body),
        "sha256": sha256(body),
        "retrieved_at_utc": utc_now(),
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
            if len(nonempty) < 2:
                raise ValueError("CSV_EMPTY_OR_HEADER_ONLY")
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
        "issue_page_raw_file": raw_page,
        "tables": table_rows,
        "table_raw_files": table_hashes,
    }

def is_fred_credential_rejection(error_text: str) -> bool:
    text_value = error_text.lower()
    credential_markers = ("api_key", "api key", "credential")
    rejection_markers = ("not registered", "not set", "invalid", "not valid", "unauthorized")
    return (
        ("http_error:400" in text_value or "http_error:401" in text_value or "http_error:403" in text_value)
        and any(marker in text_value for marker in credential_markers)
        and any(marker in text_value for marker in rejection_markers)
    )


def is_fred_vintage_limit_error(error_text: str) -> bool:
    text_value = error_text.lower()
    return (
        "http_error:400" in text_value
        and "exceeds the maximum number of vintage dates allowed for this file type" in text_value
    )


def fetch_fred_initial_release_fragments(
    series_id: str,
    api_key: str,
    observation_start: str,
    observation_end: str,
) -> list[dict[str, Any]]:
    """Retrieve output_type=4 over disjoint real-time windows, splitting only on FRED's 2,000-vintage cap."""
    start_date = date.fromisoformat(observation_start)
    end_date = date.fromisoformat(observation_end)
    if start_date > end_date:
        raise ValueError("FRED_INVALID_REALTIME_WINDOW")

    def fetch_window(window_start: date, window_end: date) -> list[dict[str, Any]]:
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": observation_start,
            "observation_end": observation_end,
            "realtime_start": window_start.isoformat(),
            "realtime_end": window_end.isoformat(),
            "sort_order": "asc",
            "limit": "100000",
            "offset": "0",
            "output_type": "4",
        }
        url = FRED_ENDPOINT + "?" + urlencode(params)
        try:
            body = request_bytes(url, redact_values=(api_key,))
        except RuntimeError as exc:
            diagnostic = redact_diagnostic_text(str(exc), (api_key,))
            if not is_fred_vintage_limit_error(diagnostic) or window_start >= window_end:
                raise RuntimeError(diagnostic) from None

            day_span = (window_end - window_start).days
            left_end = window_start + timedelta(days=day_span // 2)
            right_start = left_end + timedelta(days=1)
            if left_end < window_start or right_start > window_end:
                raise RuntimeError(diagnostic) from None

            left = fetch_window(window_start, left_end)
            right = fetch_window(right_start, window_end)
            return left + right

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError(f"FRED_INVALID_JSON_RESPONSE:{series_id}:{window_start}:{window_end}") from None
        if not isinstance(payload, dict):
            raise ValueError(f"FRED_RESPONSE_NOT_OBJECT:{series_id}")
        if payload.get("error_code"):
            remote_message = redact_diagnostic_text(
                str(payload.get("error_message") or "unspecified FRED API error"),
                (api_key,),
            )
            raise ValueError(f"FRED_API_ERROR:{payload.get('error_code')}:{remote_message}")
        if str(payload.get("output_type")) != "4":
            raise ValueError("FRED_OUTPUT_TYPE_MISMATCH:expected_initial_release_output_type_4")

        observations = payload.get("observations")
        if not isinstance(observations, list):
            raise ValueError("FRED_OBSERVATIONS_MISSING_OR_MALFORMED")
        if not observations:
            return [{
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "payload": payload,
                "body": body,
            }]

        reported_count = payload.get("count")
        if reported_count is not None and int(reported_count) > len(observations):
            raise ValueError("FRED_RESPONSE_TRUNCATED:pagination_required")

        return [{
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "payload": payload,
            "body": body,
        }]

    return fetch_window(start_date, end_date)


def probe_fred(
    api_key: str | None,
    observation_start: str,
    observation_end: str,
    raw_root: Path,
) -> dict[str, Any]:
    if not api_key or not api_key.strip():
        return {
            "status": "BLOCKED_CREDENTIAL",
            "reason": "FRED_API_KEY secret is not configured",
            "series": {},
        }

    api_key = api_key.strip()
    if re.fullmatch(r"[a-z0-9]{32}", api_key) is None:
        return {
            "status": "BLOCKED_CREDENTIAL_FORMAT",
            "reason": "FRED_API_KEY must be a 32-character lowercase alphanumeric key",
            "series": {},
        }

    results: dict[str, Any] = {}
    credential_rejected = False
    request_rejected = False
    for index, series_id in enumerate(FRED_SERIES):
        try:
            fragments = fetch_fred_initial_release_fragments(
                series_id,
                api_key,
                observation_start,
                observation_end,
            )
            accepted: list[dict[str, Any]] = []
            missing_value_count = 0
            raw_files: list[dict[str, Any]] = []
            for fragment in fragments:
                window_start = fragment["window_start"]
                window_end = fragment["window_end"]
                payload = fragment["payload"]
                for row_index, row in enumerate(payload.get("observations", [])):
                    if not isinstance(row, dict):
                        raise ValueError(f"FRED_OBSERVATION_NOT_OBJECT:row={row_index}")
                    value_text = row.get("value")
                    if value_text in (None, "", "."):
                        missing_value_count += 1
                        continue

                    observation_date = row.get("date")
                    release_date = row.get("realtime_start") or row.get("realtime_start_date")
                    try:
                        datetime.strptime(str(observation_date), "%Y-%m-%d")
                    except (TypeError, ValueError):
                        raise ValueError(f"FRED_INVALID_OBSERVATION_DATE:row={row_index}") from None
                    try:
                        datetime.strptime(str(release_date), "%Y-%m-%d")
                    except (TypeError, ValueError):
                        raise ValueError(f"FRED_INITIAL_RELEASE_DATE_MISSING_OR_INVALID:row={row_index}") from None
                    if not (window_start <= release_date <= window_end):
                        raise ValueError(f"FRED_RELEASE_DATE_OUTSIDE_REQUESTED_WINDOW:row={row_index}")

                    try:
                        numeric_value = float(value_text)
                    except (TypeError, ValueError):
                        raise ValueError(f"FRED_NON_NUMERIC_VALUE:row={row_index}") from None
                    if not math.isfinite(numeric_value):
                        raise ValueError(f"FRED_NON_FINITE_VALUE:row={row_index}")
                    if not (observation_start <= observation_date <= observation_end):
                        raise ValueError(f"FRED_OBSERVATION_OUTSIDE_REQUESTED_RANGE:row={row_index}")

                    accepted.append(
                        {
                            "date": observation_date,
                            "value": numeric_value,
                            "initial_release_date": release_date,
                        }
                    )

                raw = write_raw(
                    raw_root,
                    f"fred_alfred/{series_id}_output_type_4_{window_start}_{window_end}.json",
                    fragment["body"],
                )
                raw_files.append({
                    **raw,
                    "realtime_start": window_start,
                    "realtime_end": window_end,
                    "output_type": 4,
                })

            accepted.sort(key=lambda row: row["date"])
            observation_dates = [row["date"] for row in accepted]
            if len(set(observation_dates)) != len(observation_dates):
                raise ValueError("FRED_DUPLICATE_OBSERVATION_DATES_ACROSS_REALTIME_WINDOWS")
            if not accepted:
                raise ValueError("FRED_NO_VALID_NONMISSING_OBSERVATIONS")

            vintage_dates = [row["initial_release_date"] for row in accepted]
            results[series_id] = {
                "status": "READ",
                "series_id": series_id,
                "observation_count": len(accepted),
                "missing_value_count": missing_value_count,
                "first_observation_date": observation_dates[0],
                "last_observation_date": observation_dates[-1],
                "initial_release_date_count": len(set(vintage_dates)),
                "initial_release_date_field": "realtime_start",
                "initial_release_date_precision": "DATE",
                "realtime_end_expected": False,
                "realtime_end_reason": "ALFRED output_type=4 intentionally omits the real-time end date for initial-release-only observations.",
                "available_at_exact_timestamp": False,
                "output_type": 4,
                "realtime_window_count": len(fragments),
                "realtime_windows": [
                    {"start": item["window_start"], "end": item["window_end"]}
                    for item in fragments
                ],
                "interpretation": "Initial-release values only; realtime_start is the first-release date. No intraday availability is inferred.",
                "raw_files": raw_files,
            }
        except Exception as exc:
            diagnostic = redact_diagnostic_text(str(exc), (api_key,))
            results[series_id] = {"status": "FAILED", "reason": diagnostic}
            if is_fred_credential_rejection(diagnostic):
                credential_rejected = True
                request_rejected = True
            elif "HTTP_ERROR:400" in diagnostic or "HTTP_ERROR:401" in diagnostic or "HTTP_ERROR:403" in diagnostic:
                request_rejected = True

            if request_rejected:
                for remaining_id in FRED_SERIES[index + 1:]:
                    results[remaining_id] = {
                        "status": "SKIPPED_AFTER_HTTP_4XX",
                        "reason": "The previous FRED request was rejected; further series requests were suppressed.",
                    }
                break

    if credential_rejected:
        status = "BLOCKED_CREDENTIAL"
    elif all(results.get(series_id, {}).get("status") == "READ" for series_id in FRED_SERIES):
        status = "READ"
    elif request_rejected:
        status = "BLOCKED_REQUEST"
    else:
        status = "PARTIAL"

    return {
        "status": status,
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
