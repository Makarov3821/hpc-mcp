"""Exercise update discovery through the bounded HTTP reader, without live services."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from hpc_mcp.updates import (
    API, MAIN_REF, MAX_RESPONSE_BYTES, REPOSITORY, UpdateError, UpdateService, _request,
)


def reference(commit="b" * 40):
    return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": commit}}


def comparison(status="ahead", base="a" * 40):
    # A one-commit comparison has no commits on page 2; the relationship still exists.
    return {"status": status, "base_commit": {"sha": base}, "commits": []}


class Response(io.BytesIO):
    def __init__(self, value):
        super().__init__(value if isinstance(value, bytes) else json.dumps(value).encode())
        self.read_sizes = []
        self.bytes_read = 0

    def read(self, size=-1):
        self.read_sizes.append(size)
        value = super().read(size)
        self.bytes_read += len(value)
        return value


class UpdateHTTPTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = UpdateService(self.root / "state")
        self.local = dict(version="0.1.0", python="/venv/bin/python", kind="source",
                          checkout=str(self.root / "repo"), commit="a" * 40,
                          branch="main", dirty=False, origin=REPOSITORY + ".git")
        install = patch("hpc_mcp.updates.installation", return_value=self.local)
        install.start()
        self.addCleanup(install.stop)
        # Keep these Phase 16A cases focused on discovery. Full metadata HTTP paths
        # and profile provenance are exercised in test_upgrade_metadata.
        from hpc_mcp.upgrade_metadata import local_metadata
        target = patch('hpc_mcp.updates.target_metadata', return_value={
            **local_metadata(), 'status': 'verified', 'target_commit': 'b' * 40})
        target.start()
        self.addCleanup(target.stop)

    def http(self, *values):
        responses = [value if isinstance(value, Exception) else Response(value) for value in values]
        return patch("hpc_mcp.updates.urllib.request.urlopen", side_effect=responses)

    def test_uses_lightweight_ref_and_pinned_nonfirst_page_with_empty_commits(self):
        with self.http(reference(), comparison()) as network:
            result = self.service.plan(selected_tool_profile='batch')
        self.assertTrue(result["ok"])
        self.assertTrue(result["check"]["update_available"])
        urls = [call.args[0].full_url for call in network.call_args_list]
        self.assertEqual(urls, [API + MAIN_REF,
            API + "/compare/" + "a" * 40 + "..." + "b" * 40 + "?per_page=1&page=2"])
        self.assertEqual(result["commands"][0]["argv"][-1], "b" * 40)
        self.assertEqual(result["commands"][1]["argv"][-1], "b" * 40)

    def test_identical_commit_needs_no_comparison(self):
        with self.http(reference("a" * 40)) as network:
            result = self.service.plan()
        self.assertTrue(result["ok"])
        self.assertFalse(result["check"]["update_available"])
        self.assertEqual(result["commands"], [])
        self.assertEqual(network.call_count, 1)

    def test_reads_only_limit_plus_one_bytes_and_closes_oversized_response(self):
        response = Response(b"x" * (MAX_RESPONSE_BYTES + 2048))
        with patch("hpc_mcp.updates.urllib.request.urlopen", return_value=response):
            with self.assertRaises(UpdateError) as raised:
                _request(MAIN_REF, 10)
        self.assertEqual(raised.exception.fields["error_code"], "upstream_response_too_large")
        self.assertFalse(raised.exception.fields["retryable"])
        self.assertEqual(response.read_sizes, [MAX_RESPONSE_BYTES + 1])
        self.assertEqual(response.bytes_read, MAX_RESPONSE_BYTES + 1)
        self.assertTrue(response.closed)

    def test_valid_json_at_exact_limit_is_accepted(self):
        payload = b'{"pad":"' + b"x" * (MAX_RESPONSE_BYTES - len(b'{"pad":""}')) + b'"}'
        self.assertEqual(len(payload), MAX_RESPONSE_BYTES)
        with self.http(payload):
            result = _request(MAIN_REF, 10)
        self.assertEqual(len(result["pad"]), MAX_RESPONSE_BYTES - len(b'{"pad":""}'))

    def test_oversized_comparison_blocks_plan_and_preserves_successful_cache(self):
        with self.http(reference(), comparison()):
            self.assertTrue(self.service.check()["ok"])
        before = self.service.cache.read_bytes()
        with self.http(reference(), b"x" * (MAX_RESPONSE_BYTES + 1)):
            result = self.service.plan(force=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["commands"], [])
        check = result["check"]
        self.assertIsNone(check["update_available"])
        self.assertEqual(check["latest_commit"], "b" * 40)
        self.assertEqual(check["error_code"], "upstream_response_too_large")
        self.assertNotIn("when online", result["blockers"][0])
        self.assertEqual(result["blocker_details"][0]["error_code"], check["error_code"])
        self.assertEqual(before, self.service.cache.read_bytes())
        self.assertTrue(check["last_successful_check"]["stale"])
        self.assertEqual(check["last_successful_check"]["checked_at"],
                         json.loads(before)["checked_at"])

    def test_invalid_reference_shapes_never_produce_an_update_plan(self):
        cases = [[], None, {}, {"sha": "b" * 40}, reference("main;bad"),
                 reference("B" * 40), reference(None),
                 dict(reference(), ref="refs/heads/main-other"),
                 dict(reference(), object=None),
                 dict(reference(), object={"type": "tag", "sha": "b" * 40})]
        for value in cases:
            with self.subTest(value=value), self.http(value) as network:
                result = self.service.plan(force=True)
                self.assertFalse(result["ok"])
                self.assertEqual(result["commands"], [])
                self.assertIsNone(result["check"]["update_available"])
                self.assertEqual(result["check"]["error_code"], "upstream_invalid_response")
                self.assertEqual(network.call_count, 1)

    def test_invalid_json_or_encoding_is_a_safe_error(self):
        for raw in (b"not json SECRET", b'\xff', b'"SECRET"', b"[1, 2]",
                    b'{"x":' + b"[" * 10000):
            with self.subTest(raw=raw[:20]), self.http(raw):
                result = self.service.check(force=True)
                self.assertEqual(result["error_code"], "upstream_invalid_response")
                self.assertNotIn("SECRET", json.dumps(result))
                self.assertFalse(self.service.cache.exists())

    def test_invalid_comparison_does_not_turn_known_target_into_update_available(self):
        for value in (None, [], {}, comparison("unknown"), comparison("identical"),
                      comparison(base="c" * 40),
                      {"status": "ahead"}, dict(comparison(), base_commit=[])):
            with self.subTest(value=value), self.http(reference(), value):
                result = self.service.plan(force=True)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["check"]["update_available"])
                self.assertEqual(result["check"]["error_code"], "upstream_invalid_response")
                self.assertEqual(result["commands"], [])

    def test_divergence_and_local_ahead_are_distinct_from_network_failures(self):
        for status, code in (("diverged", "history_diverged"),
                             ("behind", "local_history_ahead")):
            with self.subTest(status=status), self.http(reference(), comparison(status)):
                result = self.service.plan(force=True)
                self.assertTrue(result["check"]["ok"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["commands"], [])
                self.assertEqual(result["blocker_details"][0]["error_code"], code)

    def test_network_errors_are_classified_without_leaking_exception_text(self):
        for error, code in ((TimeoutError("SECRET"), "upstream_timeout"),
                            (URLError(TimeoutError("SECRET")), "upstream_timeout"),
                            (URLError("https://user:SECRET@proxy"), "upstream_network_error"),
                            (OSError("SECRET"), "upstream_network_error")):
            with self.subTest(code=code), self.http(error):
                result = self.service.plan(force=True)
                self.assertEqual(result["check"]["error_code"], code)
                self.assertTrue(result["check"]["retryable"])
                self.assertNotIn("SECRET", json.dumps(result))
                self.assertIsNone(result["check"]["update_available"])

    def test_http_status_and_rate_limit_headers_are_classified_without_reading_error_body(self):
        cases = [(429, {}, "upstream_rate_limited", True, None),
                 (403, {"X-RateLimit-Remaining": "0", "Retry-After": "30"},
                  "upstream_rate_limited", True, 30),
                 (403, {"Retry-After": "Thu, 01 Jan 1970 00:02:00 GMT"},
                  "upstream_rate_limited", True, 20),
                 (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "125"},
                  "upstream_rate_limited", True, 25),
                 (403, {"X-RateLimit-Remaining": "0", "Retry-After": "SECRET"},
                  "upstream_rate_limited", True, None),
                 (403, {}, "upstream_http_error", False, None),
                 (404, {}, "upstream_http_error", False, None),
                 (503, {}, "upstream_http_error", True, None)]
        for status, headers, code, retryable, delay in cases:
            body = Response(b"SECRET")
            error = HTTPError(API + "/SECRET", status, "SECRET", headers, body)
            with self.subTest(status=status, headers=headers), self.http(error), \
                    patch("hpc_mcp.updates.time.time", return_value=100):
                result = self.service.check(force=True)
            self.assertEqual(result["error_code"], code)
            self.assertEqual(result["http_status"], status)
            self.assertEqual(result["retryable"], retryable)
            self.assertEqual(result.get("retry_after_seconds"), delay)
            self.assertNotIn("SECRET", json.dumps(result))
            self.assertEqual(body.read_sizes, [])
            self.assertTrue(body.closed)

    def test_failed_comparison_never_falls_back_to_large_or_mutating_requests(self):
        error = HTTPError(API, 404, "missing", {}, io.BytesIO(b"body"))
        with self.http(reference(), error) as network, \
                patch("hpc_mcp.updates.subprocess.run") as process:
            result = self.service.plan(force=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["commands"], [])
        self.assertEqual(network.call_count, 2)
        process.assert_not_called()
        self.assertFalse(self.service.root.exists())

    def test_stale_cache_is_marked_as_different_after_local_commit_changes(self):
        with self.http(reference(), comparison()):
            self.service.check()
        self.local["commit"] = "c" * 40
        with self.http(TimeoutError()):
            result = self.service.check()
        self.assertIsNone(result["update_available"])
        self.assertFalse(result["last_successful_check"]["same_installation"])

    def test_failed_and_oversized_cache_are_not_used(self):
        self.service.root.mkdir()
        for raw in (b"x" * (MAX_RESPONSE_BYTES + 1),
                    json.dumps(dict(repository=REPOSITORY, ok=False)).encode()):
            self.service.cache.write_bytes(raw)
            with self.subTest(size=len(raw)), self.http(reference(), comparison()) as network:
                result = self.service.check()
                self.assertTrue(result["ok"])
                self.assertFalse(result["cached"])
                self.assertEqual(network.call_count, 2)

    def test_cli_returns_structured_http_failure_without_configuration_or_job_state(self):
        from hpc_mcp.cli import main
        output = io.StringIO()
        argv = ["hpc-mcp", "--config", str(self.root / "missing.toml"),
                "--state-dir", str(self.service.root), "update-plan", "--force"]
        with self.http(b"x" * (MAX_RESPONSE_BYTES + 1)), \
                patch.object(sys, "argv", argv), redirect_stdout(output):
            with self.assertRaises(SystemExit) as stopped:
                main()
        self.assertEqual(stopped.exception.code, 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["check"]["error_code"], "upstream_response_too_large")
        self.assertFalse(result["check"]["retryable"])
        self.assertEqual(result["commands"], [])
        self.assertFalse(self.service.root.exists())
