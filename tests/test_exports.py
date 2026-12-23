import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import WebMiner as miner


def _make_stream_response(chunks, headers=None, status_error=None):
    resp = Mock()
    resp.headers = {} if headers is None else headers
    if status_error is not None:
        resp.raise_for_status.side_effect = status_error
    else:
        resp.raise_for_status.return_value = None
    resp.iter_content.return_value = iter(chunks)
    return resp


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        orig_history = list(miner.HISTORY)
        miner.HISTORY.clear()
        self.addCleanup(lambda: (miner.HISTORY.clear(), miner.HISTORY.extend(orig_history)))

    def test_exports_all_rows_but_limits_preview(self):
        html = "<title></title>" + "".join(
            f'<h2>Item {n}</h2><a href="https://example.com/{n}">link</a>'
            f'<img src="pic{n}.jpg">' for n in range(12)
        )
        with patch.object(miner, "retry_request", return_value=SimpleNamespace(content=html.encode())), \
                patch.object(miner, "export_content") as export, \
                patch.object(miner, "export_summary") as summary, \
                redirect_stdout(io.StringIO()) as preview:
            miner.scrape_url("https://example.com/", format="json", headless=True)
        rows = export.call_args.args[0]
        self.assertEqual(summary.call_args.args[1], "(No Title Found)")
        self.assertEqual(len(rows), 36)
        for item in ("h2: Item 11", "https://example.com/11", "pic11.jpg"):
            self.assertIn(item, rows)
        self.assertNotIn("Item 11", preview.getvalue())

    def test_relative_images_and_duplicate_names(self):
        images = [{"src": src} for src in ("../img/a.jpg", "/a.jpg?two", "data:,x", "bad.jpg")]
        resp_one = _make_stream_response([b"one"], headers={"Content-Type": "image/jpeg"})
        resp_two = _make_stream_response([b"two"], headers={"Content-Type": "image/jpeg"})
        offline = _make_stream_response([], status_error=miner.requests.HTTPError("500"))
        with patch.object(miner.requests, "get", side_effect=[resp_one, resp_two, offline]) as fetch, \
                redirect_stdout(io.StringIO()):
            miner.download_images(images, "https://example.com/sub/page.html")
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(fetch.call_args_list[0].args[0], "https://example.com/img/a.jpg")
        self.assertEqual(fetch.call_args_list[1].args[0], "https://example.com/a.jpg?two")
        for call in fetch.call_args_list:
            self.assertTrue(call.kwargs.get("stream"))
            self.assertIn("User-Agent", call.kwargs.get("headers", {}))
        for resp in (resp_one, resp_two, offline):
            resp.close.assert_called_once()
        files = {p.name: p.read_bytes() for p in Path(".").glob("images_*/*")}
        self.assertEqual(files, {"a.jpg": b"one", "a_1.jpg": b"two"})

    def test_download_images_sanitization_content_type_and_size_cap(self):
        images = [
            {"src": "javascript:alert(1)"},
            {"src": "ftp://example.com/x.jpg"},
            {"src": "https://example.com/page.html"},
            {"src": "https://example.com/too-big-header.png"},
            {"src": "https://example.com/too-big-stream.png"},
            {"src": "https://example.com/..%2f..%2fdir/safe.png"},
        ]
        resp_html = _make_stream_response([b"<html>"], headers={"cOnTeNt-TyPe": "text/html; charset=utf-8"})
        resp_big_hdr = _make_stream_response(
            [b"123456"],
            headers={"Content-Type": "image/png", "Content-Length": "999"},
        )
        resp_big_stream = _make_stream_response(
            [b"1234", b"5678", b"90"],
            headers={"Content-Type": "image/png", "Content-Length": "4"},
        )
        resp_ok = _make_stream_response(
            [b"ok", b"!"],
            headers={"Content-Type": "image/png", "Content-Length": "3"},
        )
        with patch.object(
            miner.requests,
            "get",
            side_effect=[resp_html, resp_big_hdr, resp_big_stream, resp_ok],
        ) as fetch, redirect_stdout(io.StringIO()):
            miner.download_images(images, "https://example.com/sub/page.html", max_bytes=5)
        self.assertEqual(fetch.call_count, 4)
        files = {p.name: p.read_bytes() for p in Path(".").glob("images_*/*")}
        self.assertEqual(files, {"safe.png": b"ok!"})
        for resp in (resp_html, resp_big_hdr, resp_big_stream, resp_ok):
            resp.close.assert_called_once()

    def test_download_images_all_skipped_does_not_claim_directory(self):
        resp_html = _make_stream_response([b"nope"], headers={"Content-Type": "text/html"})
        with patch.object(miner.requests, "get", return_value=resp_html), \
                redirect_stdout(io.StringIO()) as out:
            miner.download_images([{"src": "https://example.com/a.jpg"}], "https://example.com/")
        self.assertEqual(list(Path(".").glob("images_*")), [])
        self.assertIn("0/1", out.getvalue())
        self.assertNotIn("images_", out.getvalue())

    def test_scrape_resolves_links_deduplicates_and_matches_meta_ci(self):
        html = """
        <html>
          <head>
            <title>Demo Page</title>
            <meta NAME="Description" content="   ">
            <meta property="OG:DESCRIPTION" content="Fallback OG description">
            <meta NAME="KEYWORDS" content="python, scraping">
          </head>
          <body>
            <a href="/about">About</a>
            <a href="next.html">Next</a>
            <a href="https://example.com/blog/next.html">Dup Next</a>
            <a href="//cdn.example.com/asset">CDN</a>
            <a href="#section">Anchor</a>
            <a href="mailto:test@example.com">Mail</a>
            <a href="javascript:void(0)">JS</a>
          </body>
        </html>
        """
        resp = Mock(content=html.encode("utf-8"))
        with patch.object(miner, "retry_request", return_value=resp), \
                patch.object(miner, "export_content") as export, \
                patch.object(miner, "export_summary") as summary, \
                redirect_stdout(io.StringIO()):
            miner.scrape_url("https://example.com/blog/post.html", format="json", headless=True)
        resp.close.assert_called_once()
        self.assertEqual(summary.call_args.args[2], "Fallback OG description")
        self.assertEqual(summary.call_args.args[3], "python, scraping")
        self.assertEqual(
            export.call_args.args[0],
            [
                "https://example.com/about",
                "https://example.com/blog/next.html",
                "https://cdn.example.com/asset",
            ],
        )

    def test_headless_search_saves_only_when_requested(self):
        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), \
                patch.object(miner, "search", return_value=["https://example.com/"]), \
                patch("builtins.input") as prompt:
            miner.search_term("sample", headless=True)
            self.assertFalse(list(Path(".").glob("*.txt")))
            miner.search_term("sample", headless=True, output="custom")
            prompt.assert_not_called()
        path, = Path(".").glob("custom_*.txt")
        self.assertIn("https://example.com/", path.read_text(encoding="utf-8"))

    def test_history_consistency_between_cli_and_menu(self):
        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), \
                patch.object(miner, "search", return_value=["https://example.com/"]), \
                redirect_stdout(io.StringIO()):
            miner.search_term("cli query", headless=True)
        self.assertEqual(len(miner.HISTORY), 1)
        self.assertEqual(miner.HISTORY[0]["term"], "cli query")

        with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), \
                patch.object(miner, "search", return_value=["https://example.com/"]), \
                patch("builtins.input", side_effect=["2", "menu query", "n", "x"]), \
                redirect_stdout(io.StringIO()):
            miner.main_menu()
        self.assertEqual(len(miner.HISTORY), 2)
        self.assertEqual(miner.HISTORY[1]["term"], "menu query")

    def test_export_and_search_handle_oserror(self):
        missing_base = os.path.join("nonexistent_dir", "out")
        with redirect_stdout(io.StringIO()) as out:
            for fmt in ("json", "csv", "txt"):
                self.assertIsNone(miner.export_content(["row"], fmt, missing_base))
            self.assertIsNone(
                miner.export_summary("https://example.com/", "T", "D", "K", {}, missing_base)
            )
            with patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), \
                    patch.object(miner, "search", return_value=["https://example.com/"]):
                miner.search_term("q", headless=True, output=missing_base)
        output_text = out.getvalue()
        self.assertIn("Failed to save content", output_text)
        self.assertIn("Failed to save summary", output_text)
        self.assertIn("Failed to save results", output_text)

    def test_log_strips_ansi_and_restores_streams(self):
        log_path = Path("session.log")
        orig_out, orig_err = sys.stdout, sys.stderr
        with patch.object(miner, "scrape_url", side_effect=lambda *a, **kw: print("\x1b[32mOK\x1b[0m")):
            rc = miner.main(["--url", "https://example.com/", "--headless", "--log", str(log_path)])
        self.assertEqual(rc, 0)
        self.assertIs(sys.stdout, orig_out)
        self.assertIs(sys.stderr, orig_err)
        self.assertEqual(log_path.read_text(encoding="utf-8"), "OK\n")

        with patch.object(miner, "scrape_url", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                miner.main(["--url", "https://example.com/", "--headless", "--log", str(log_path)])
        self.assertIs(sys.stdout, orig_out)
        self.assertIs(sys.stderr, orig_err)

        bad_log = str(Path(".").resolve())
        with redirect_stderr(io.StringIO()) as err:
            rc = miner.main(["--url", "https://example.com/", "--headless", "--log", bad_log])
        self.assertEqual(rc, 1)
        self.assertIn("Could not open log file", err.getvalue())
        self.assertIs(sys.stdout, orig_out)
        self.assertIs(sys.stderr, orig_err)

    def test_interactive_eof_and_keyboard_interrupt(self):
        with patch("builtins.input", side_effect=EOFError), redirect_stdout(io.StringIO()) as out:
            miner.main_menu()
        self.assertIn("Exiting WebMiner", out.getvalue())

        with patch("builtins.input", side_effect=["1", KeyboardInterrupt, "2", EOFError, EOFError]), \
                patch.object(miner, "scrape_url") as scrape, \
                patch.object(miner, "search_term") as do_search, \
                redirect_stdout(io.StringIO()):
            miner.main_menu()
        scrape.assert_not_called()
        do_search.assert_not_called()

        with patch.object(miner, "retry_request", return_value=SimpleNamespace(content=b"<p>hi</p>")), \
                patch.object(miner, "export_summary"), \
                patch("builtins.input", side_effect=KeyboardInterrupt), \
                redirect_stdout(io.StringIO()):
            miner.scrape_url("https://example.com/", headless=False)

        with patch.object(miner, "scrape_url", side_effect=KeyboardInterrupt), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(miner.main(["--url", "https://example.com/", "--headless"]), 130)
