import io
import itertools
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import WebMiner as miner
from WebMiner import is_valid_url


class WebMinerTests(unittest.TestCase):
    def test_valid_https_url(self):
        self.assertTrue(is_valid_url("https://example.com/path"))

    def test_valid_http_url(self):
        self.assertTrue(is_valid_url("http://example.com"))

    def test_missing_scheme(self):
        self.assertFalse(is_valid_url("example.com"))

    def test_invalid_text(self):
        self.assertFalse(is_valid_url("not a url"))

    def test_strict_url_validation_edge_cases(self):
        for valid in (
            "HTTP://EXAMPLE.COM",
            "http://[::1]:8080/path",
            "https://example.com:65535/ok",
            "http://example.com:1/",
        ):
            with self.subTest(valid=valid):
                self.assertTrue(is_valid_url(valid))

        for invalid in (
            "",
            None,
            123,
            "file:///etc/passwd",
            "ftp://example.com/resource",
            "javascript:alert(1)",
            "data:text/html,<script>",
            "https://",
            "https:///path",
            "http://@",
            "http://:80/",
            "http://example.com:0/",
            "http://example.com:65536/",
            "http://example.com:abc/",
            "http://example.com:80:80/",
            "http://example.com/a b",
            "http://example.com/\r\nX-Injected: 1",
            "http://example.com/\x7f",
            "http://evil.com\\@example.com/",
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(is_valid_url(invalid))

    def test_import_has_no_output(self):
        result = subprocess.run(
            [sys.executable, "-c", "import WebMiner"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_retry_request_does_not_retry_permanent_4xx(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                resp = Mock(status_code=status)
                err = miner.requests.HTTPError(f"{status} error", response=resp)
                resp.raise_for_status.side_effect = err
                with patch.object(miner.requests, "get", return_value=resp) as get, \
                        patch.object(miner.time, "sleep") as sleep, \
                        patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(miner.requests.HTTPError):
                        miner.retry_request("https://example.com/missing", retries=3, delay=2)
                self.assertEqual(get.call_count, 1)
                sleep.assert_not_called()
                resp.close.assert_called_once()

    def test_retry_request_uses_response_status_when_http_error_lacks_response(self):
        resp = Mock(status_code=404)
        resp.raise_for_status.side_effect = miner.requests.HTTPError("404 error")
        with patch.object(miner.requests, "get", return_value=resp) as get, \
                patch.object(miner.time, "sleep") as sleep, \
                patch("sys.stdout", io.StringIO()):
            with self.assertRaises(miner.requests.HTTPError):
                miner.retry_request("https://example.com/missing", retries=3, delay=2)
        self.assertEqual(get.call_count, 1)
        sleep.assert_not_called()
        resp.close.assert_called_once()

    def test_retry_request_does_not_retry_invalid_url_exceptions(self):
        for exc in (
            miner.requests.exceptions.InvalidURL("bad"),
            miner.requests.exceptions.MissingSchema("bad"),
            miner.requests.exceptions.InvalidSchema("bad"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with patch.object(miner.requests, "get", side_effect=exc) as get, \
                        patch.object(miner.time, "sleep") as sleep:
                    with self.assertRaises(type(exc)):
                        miner.retry_request("bad-url", retries=3, delay=1)
                self.assertEqual(get.call_count, 1)
                sleep.assert_not_called()

    def test_retry_request_retries_transient_errors_with_backoff(self):
        resp_429 = Mock(status_code=429)
        resp_429.raise_for_status.side_effect = miner.requests.HTTPError("429", response=resp_429)
        resp_503 = Mock(status_code=503)
        resp_503.raise_for_status.side_effect = miner.requests.HTTPError("503", response=resp_503)
        resp_ok = Mock(status_code=200)
        resp_ok.raise_for_status.return_value = None

        with patch.object(miner.requests, "get", side_effect=[resp_429, resp_503, resp_ok]) as get, \
                patch.object(miner.time, "sleep") as sleep, \
                patch("sys.stdout", io.StringIO()):
            result = miner.retry_request("https://example.com/", retries=3, delay=2)
        self.assertIs(result, resp_ok)
        self.assertEqual(get.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4])
        resp_429.close.assert_called_once()
        resp_503.close.assert_called_once()

    def test_retry_request_exhausts_retries_on_408_and_network_error(self):
        resp_408 = Mock(status_code=408)
        resp_408.raise_for_status.side_effect = miner.requests.HTTPError("408", response=resp_408)
        with patch.object(
            miner.requests,
            "get",
            side_effect=[resp_408, miner.requests.ConnectionError("reset")],
        ) as get, patch.object(miner.time, "sleep") as sleep, patch("sys.stdout", io.StringIO()):
            with self.assertRaises(miner.requests.RequestException) as ctx:
                miner.retry_request("https://example.com/", retries=2, delay=1)
        self.assertIn("Max retries exceeded", str(ctx.exception))
        self.assertEqual(get.call_count, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1])
        resp_408.close.assert_called_once()

    def test_sanitize_image_filename(self):
        self.assertEqual(miner._sanitize_image_filename("../../etc/passwd", 1), ("passwd", ".jpg"))
        self.assertEqual(miner._sanitize_image_filename("/a/..%2f..%2fevil.png", 2), ("evil", ".png"))
        self.assertEqual(miner._sanitize_image_filename("C:\\Windows\\System32\\CON.png", 3), ("img_CON", ".png"))
        self.assertEqual(miner._sanitize_image_filename("/dir/COM1.foo.webp", 4), ("img_COM1.foo", ".webp"))
        self.assertEqual(miner._sanitize_image_filename("/dir/..", 5), ("image_5", ".jpg"))
        self.assertEqual(miner._sanitize_image_filename("/dir/a%00b.php", 6), ("a_b", ".jpg"))
        stem, ext = miner._sanitize_image_filename("/dir/" + "x" * 200 + ".PNG", 7)
        self.assertEqual(len(stem), miner.MAX_IMAGE_STEM_LENGTH)
        self.assertEqual(ext, ".png")

    def test_run_google_search_signature_compatibility(self):
        calls = []

        def search_modern(term, num_results=10):
            calls.append(("modern", term, num_results))
            return [f"https://modern/{i}" for i in range(num_results)]

        def search_legacy(query, num=10, stop=None, **kwargs):
            calls.append(("legacy", query, num, stop, kwargs))
            return [f"https://legacy/{i}" for i in range(stop)]

        def search_varkw(query, **kwargs):
            calls.append(("varkw", query, kwargs))
            return [f"https://varkw/{i}" for i in range(kwargs["num_results"])]

        def search_infinite(query):
            calls.append(("infinite", query))
            return (f"https://inf/{i}" for i in itertools.count())

        for fn, expected_prefix in (
            (search_modern, "https://modern/"),
            (search_legacy, "https://legacy/"),
            (search_varkw, "https://varkw/"),
            (search_infinite, "https://inf/"),
        ):
            with patch.object(miner, "search", fn):
                results = miner._run_google_search("python", num_results=3)
            self.assertEqual(len(results), 3)
            self.assertTrue(all(r.startswith(expected_prefix) for r in results))

        self.assertEqual(calls[0], ("modern", "python", 3))
        self.assertEqual(calls[1], ("legacy", "python", 3, 3, {}))
        self.assertEqual(calls[2], ("varkw", "python", {"num_results": 3}))
        self.assertEqual(calls[3], ("infinite", "python"))

    def test_ensure_googlesearch_respects_explicit_state(self):
        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", False), patch.object(miner, "search", None):
            self.assertFalse(miner._ensure_googlesearch())
        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), patch.object(miner, "search", lambda q: []):
            self.assertTrue(miner._ensure_googlesearch())
        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), patch.object(miner, "search", None):
            self.assertFalse(miner._ensure_googlesearch())


if __name__ == "__main__":
    unittest.main()