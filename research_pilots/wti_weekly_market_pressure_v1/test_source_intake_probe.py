from __future__ import annotations

import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import source_intake_probe as probe


SECRET = "a" * 32


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.body


class SourceIntakeProbeTests(unittest.TestCase):
    def test_safe_request_url_redacts_api_key(self):
        url = probe.FRED_ENDPOINT + "?series_id=WCOILWTICO&api_key=" + SECRET + "&file_type=json"
        safe = probe.safe_request_url(url, (SECRET,))
        self.assertNotIn(SECRET, safe)
        self.assertTrue("api_key=[REDACTED]" in safe or "api_key=%5BREDACTED%5D" in safe)

    def test_http_400_is_not_retried_and_message_is_sanitized(self):
        url = probe.FRED_ENDPOINT + "?api_key=" + SECRET
        body = json.dumps({
            "error_code": 400,
            "error_message": "The value for variable api_key is not registered."
        }).encode("utf-8")
        error = HTTPError(url, 400, "Bad Request", {}, BytesIO(body))
        with patch.object(probe, "urlopen", side_effect=error) as mocked:
            with self.assertRaises(RuntimeError) as raised:
                probe.request_bytes(url, retries=4, redact_values=(SECRET,))
        mocked.assert_called_once()
        self.assertNotIn(SECRET, str(raised.exception))
        self.assertIn("not registered", str(raised.exception))

    def test_transient_503_is_retried(self):
        url = "https://example.invalid/test"
        error = HTTPError(url, 503, "Service Unavailable", {}, BytesIO(b"temporary"))
        with patch.object(probe, "urlopen", side_effect=[error, FakeResponse(b"ok")]) as mocked:
            with patch.object(probe.time, "sleep"):
                result = probe.request_bytes(url, retries=2)
        self.assertEqual(result, b"ok")
        self.assertEqual(mocked.call_count, 2)

    def test_invalid_key_format_is_rejected_without_network_access(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(probe, "urlopen") as mocked:
                result = probe.probe_fred("NOT_A_VALID_KEY", "2012-01-01", "2026-11-28", Path(temp_dir))
        self.assertEqual(result["status"], "BLOCKED_CREDENTIAL_FORMAT")
        mocked.assert_not_called()

    def test_output_type_4_accepts_initial_release_date_without_realtime_end(self):
        payload = {
            "output_type": 4,
            "count": 2,
            "observations": [
                {"date": "2020-01-03", "value": "61.2", "realtime_start": "2020-01-06"},
                {"date": "2020-01-10", "value": "59.8", "realtime_start": "2020-01-13"}
            ]
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(probe, "FRED_SERIES", ("WCOILWTICO",)):
                with patch.object(probe, "urlopen", return_value=FakeResponse(json.dumps(payload).encode("utf-8"))) as mocked:
                    result = probe.probe_fred(SECRET, "2012-01-01", "2026-11-28", Path(temp_dir))
        request = mocked.call_args.args[0]
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["realtime_start"], ["1776-07-04"])
        self.assertEqual(query["realtime_end"], ["9999-12-31"])
        self.assertEqual(query["output_type"], ["4"])
        self.assertEqual(result["status"], "READ")
        series = result["series"]["WCOILWTICO"]
        self.assertEqual(series["initial_release_date_count"], 2)
        self.assertFalse(series["realtime_end_expected"])
        self.assertEqual(series["observation_count"], 2)

    def test_missing_initial_release_date_fails_closed(self):
        payload = {
            "output_type": 4,
            "count": 1,
            "observations": [{"date": "2020-01-03", "value": "61.2"}]
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(probe, "FRED_SERIES", ("WCOILWTICO",)):
                with patch.object(probe, "urlopen", return_value=FakeResponse(json.dumps(payload).encode("utf-8"))):
                    result = probe.probe_fred(SECRET, "2012-01-01", "2026-11-28", Path(temp_dir))
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("INITIAL_RELEASE_DATE_MISSING", result["series"]["WCOILWTICO"]["reason"])

    def test_credential_rejection_suppresses_remaining_series_requests(self):
        url = probe.FRED_ENDPOINT + "?api_key=" + SECRET
        body = json.dumps({
            "error_code": 400,
            "error_message": "The value for variable api_key is not registered."
        }).encode("utf-8")
        error = HTTPError(url, 400, "Bad Request", {}, BytesIO(body))
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(probe, "urlopen", side_effect=error) as mocked:
                result = probe.probe_fred(SECRET, "2012-01-01", "2026-11-28", Path(temp_dir))
        self.assertEqual(result["status"], "BLOCKED_CREDENTIAL")
        mocked.assert_called_once()
        serialized = json.dumps(result)
        self.assertNotIn(SECRET, serialized)
        self.assertEqual(result["series"]["DTWEXBGS"]["status"], "SKIPPED_AFTER_HTTP_4XX")


if __name__ == "__main__":
    unittest.main()
