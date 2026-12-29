import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import WebMiner as miner


class _FrozenDatetime:
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 5, 1, 12, 30, 45, tzinfo=tz)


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

    def test_interrupted_image_is_removed_without_losing_completed_downloads(self):
        def interrupted():
            yield b"partial"
            raise KeyboardInterrupt

        first = _make_stream_response([b"complete"])
        second = _make_stream_response(interrupted())
        images = [{"src": "photo.png"}, {"src": "other/photo.png"}]
        with patch.object(miner.requests, "get", side_effect=[first, second]), \
                redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            miner.download_images(images, "https://example.org/")
        self.assertEqual({f.name: f.read_bytes() for f in Path(".").glob("images_*/*")},
                         {"photo.png": b"complete"})
        first.close.assert_called_once()
        second.close.assert_called_once()

    @unittest.skipIf(os.name == "nt", "Windows locks open files against renaming")
    def test_interrupted_image_cleanup_preserves_a_replacement(self):
        def interrupted():
            yield b"partial"
            path = next(Path(".").glob("images_*/*"))
            path.rename(path.with_suffix(".moved"))
            path.write_bytes(b"replacement")
            raise KeyboardInterrupt

        response = _make_stream_response(interrupted())
        with patch.object(miner.requests, "get", return_value=response), \
                redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            miner.download_images([{"src": "a.png"}], "https://example.org/")
        self.assertEqual(next(Path(".").glob("images_*/a.png")).read_bytes(), b"replacement")

    def test_repeated_path_separators_survive_resolution_and_deduplication(self):
        page = SimpleNamespace(url="https://example.org/start", content=b"""
            <base href="articles//news/">
            <a href="docs//index.html">First</a>
            <a href="docs/index.html">Second</a>
            <a href="./docs//index.html">Duplicate</a>
            <a href="../archive///?q=//page#id">Archive</a>
            <img src="images//one.png">
        """)
        image = _make_stream_response([b"image"])
        with patch.object(miner, "retry_request", return_value=page), \
                patch.object(miner.requests, "get", return_value=image) as get, \
                redirect_stdout(io.StringIO()):
            self.assertTrue(miner.scrape_url(page.url, headless=True, format="json",
                                             output="paths", download_images=True))
        data = json.loads(next(Path(".").glob("paths_[0-9]*.json")).read_text())["data"]
        self.assertEqual(data, [
            "https://example.org/articles//news/docs//index.html",
            "https://example.org/articles//news/docs/index.html",
            "https://example.org/articles//archive///?q=//page#id",
            "images//one.png",
        ])
        self.assertEqual(get.call_args.args[0], "https://example.org/articles//news/images//one.png")
        self.assertEqual(miner._resolve_http_url("https://example.org//base/", "a//b"),
                         "https://example.org//base/a//b")
        self.assertEqual(miner._resolve_http_url(page.url, "//cdn.example.org/a//b"),
                         "https://cdn.example.org/a//b")

    def test_parent_segments_cannot_consume_the_root_or_a_second_slash(self):
        base = "https://example.org/folder/view?lang=fr"
        for reference, expected in [
            ("../..//root", "//root"),
            ("../..///root", "///root"),
            ("/..//root", "//root"),
            ("../..//root?q=1#title", "//root?q=1#title"),
            ("../../root", "/root"),
            ("../..", "/"),
            ("dir//.", "/folder/dir//"),
            ("dir//../tail", "/folder/dir/tail"),
        ]:
            with self.subTest(reference=reference):
                self.assertEqual(miner._resolve_http_url(base, reference),
                                 "https://example.org" + expected)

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

    @patch.object(miner, "_colorama_init", None)
    def test_cli_reports_scrape_and_export_failures(self):
        args = ["--url", "https://example.com/", "--headless"]
        with redirect_stdout(io.StringIO()), patch.object(miner, "retry_request") as fetch:
            for value in ("bad-url", ""):
                with patch.object(miner, "main_menu") as menu:
                    self.assertEqual(miner.main(["--url", value, "--headless"]), 1)
                    menu.assert_not_called()
            fetch.assert_not_called()
            fetch.side_effect = miner.requests.ConnectionError("offline")
            self.assertEqual(miner.main(args), 1)
            fetch.side_effect = None
            fetch.return_value = SimpleNamespace(content=b"<p>ok</p>")
            self.assertEqual(miner.main(args + ["--output", "missing/report"]), 1)
            with patch.object(miner, "export_content", return_value=None):
                self.assertEqual(miner.main(args + ["--format", "csv"]), 1)
            with patch.object(miner, "export_summary", return_value=None):
                self.assertEqual(miner.main(args + ["--format", "txt"]), 1)
            self.assertEqual(miner.main(args), 0)
            fetch.return_value = SimpleNamespace(content=b'<img src="photo.jpg">')
            with patch.object(miner, "download_images", return_value=None):
                self.assertEqual(miner.main(args + ["--download-images"]), 1)
            fetch.return_value = SimpleNamespace(content=b"<title>Empty page</title>")
            self.assertEqual(miner.main(args + ["--format", "json", "--output", "empty"]), 0)
            export = next(Path(".").glob("empty_[0-9]*.json"))
            self.assertEqual(json.loads(export.read_text())["data"], [])

    @patch.object(miner, "_colorama_init", None)
    def test_cli_search_distinguishes_empty_results_from_failures(self):
        args = ["--search", "sample", "--headless"]
        with redirect_stdout(io.StringIO()), patch.object(miner, "_ensure_googlesearch") as available, \
                patch.object(miner, "_run_google_search") as search:
            available.return_value = False
            self.assertEqual(miner.main(args), 1)
            available.return_value = True
            search.side_effect = OSError("offline")
            self.assertEqual(miner.main(args), 1)
            search.side_effect = None
            search.return_value = []
            self.assertEqual(miner.main(args), 0)
            search.return_value = ["https://example.com/"]
            self.assertEqual(miner.main(args + ["--output", "missing/search"]), 1)
            self.assertEqual(miner.main(args + ["--output", "results"]), 0)

    @patch.object(miner, "_colorama_init", None)
    def test_redirect_sets_the_base_for_links_and_image_downloads(self):
        final = "https://new.example.com/articles/latest/"
        page = SimpleNamespace(
            url=final,
            content=b'<a href="docs.html">docs</a><a href="/about">home</a><img src="../cover.png">',
        )
        with patch.object(miner, "retry_request", return_value=page), \
                patch.object(miner.requests, "get", return_value=_make_stream_response([b"pic"])) as get, \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            code = miner.main(["--url", "https://example.com/start", "--format", "json",
                               "--output", "page", "--download-images", "--headless"])
        self.assertEqual(code, 0)
        rows = json.loads(next(Path(".").glob("page_[0-9]*.json")).read_text())["data"]
        summary = json.loads(next(Path(".").glob("page_summary_*.json")).read_text())
        self.assertEqual(summary["url"], final)
        self.assertIn(final + "docs.html", rows)
        self.assertIn("https://new.example.com/about", rows)
        self.assertEqual(get.call_args.args[0], "https://new.example.com/articles/cover.png")
        self.assertEqual(miner.HISTORY[-1]["url"], "https://example.com/start")

    @patch.object(miner, "_colorama_init", None)
    def test_malformed_reference_does_not_interrupt_export_or_download(self):
        for idx, bad in enumerate(('<a href="https://[bad">invalid</a>', '<img src="//[bad">')):
            with self.subTest(bad=bad):
                html = bad + '<a href="ok">ok</a><img src="ok.png">'
                page = SimpleNamespace(content=html.encode())
                output = f"valid{idx}"
                with patch.object(miner, "retry_request", return_value=page), \
                        patch.object(miner.requests, "get", return_value=_make_stream_response([b"pic"])) as get, \
                        redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    code = miner.main(["--url", "https://example.com/", "--format", "json",
                                       "--headless", "--download-images", "--output", output])
                self.assertEqual(code, 0)
                rows = json.loads(next(Path(".").glob(f"{output}_[0-9]*.json")).read_text())["data"]
                self.assertIn("https://example.com/ok", rows)
                get.assert_called_once()
                self.assertEqual(get.call_args.args[0], "https://example.com/ok.png")

    def test_spaces_in_document_references_are_escaped_once(self):
        page = SimpleNamespace(url="https://example.org/final/", content=b"""
            <base href="../site files/">
            <a href="June report.html">June</a>
            <a href="June%20report.html">Duplicate</a>
            <a href="July%20report.html?q=a b#more details">July</a>
            <a href="//bad host/path">Bad host</a>
            <img src="my photo.png">
        """)
        response = _make_stream_response([b"image"], headers={"Content-Type": "image/png"})
        with patch.object(miner, "retry_request", return_value=page), \
                patch.object(miner.requests, "get", return_value=response) as get, \
                patch.object(miner, "export_content") as export, redirect_stdout(io.StringIO()):
            self.assertTrue(miner.scrape_url("https://old.example.org", headless=True,
                                             download_images=True, format="json"))
        base = "https://example.org/site%20files/"
        self.assertEqual(export.call_args.args[0], [
            base + "June%20report.html", base + "July%20report.html?q=a%20b#more%20details",
            "my photo.png",
        ])
        self.assertEqual(get.call_args.args[0], base + "my%20photo.png")
        self.assertEqual(next(Path(".").glob("images_*/*")).read_bytes(), b"image")

    def test_fragment_links_respect_the_base_document_after_redirects(self):
        final = "https://example.org/home#previous"
        for base, expected in [
            ("/articles/", ["https://example.org/articles/#terms"]),
            ("/home", []), ("#other", []),
        ]:
            with self.subTest(base=base):
                html = f'<base href="{base}"><a href="#terms">Terms</a>'
                page = SimpleNamespace(url=final, content=html.encode())
                with patch.object(miner, "retry_request", return_value=page), \
                        patch.object(miner, "export_content") as export, redirect_stdout(io.StringIO()):
                    self.assertTrue(miner.scrape_url("https://old.example.org", format="json", headless=True))
                self.assertEqual(export.call_args.args[0], expected)

    @patch.object(miner, "_colorama_init", None)
    def test_search_cli_honors_formats_without_prompting(self):
        results = ["https://example.org/a,b", "https://example.org/b"]
        with patch.object(miner, "_ensure_googlesearch", return_value=True), \
                patch.object(miner, "_run_google_search", return_value=results) as provider, \
                patch("builtins.input") as prompt, redirect_stdout(io.StringIO()):
            args = ["--search", "sample", "--headless", "--format"]
            self.assertEqual(miner.main(args + ["json", "--output", "custom"]), 0)
            self.assertEqual(miner.main(args + ["csv"]), 0)
            self.assertEqual(miner.main(["--search", "sample", "--format", "txt"]), 0)
            self.assertEqual(miner.main(args + ["json", "--output", "missing/out"]), 1)
            provider.return_value = []
            self.assertEqual(miner.main(args + ["json", "--output", "empty"]), 0)
            prompt.assert_not_called()
        self.assertEqual(json.loads(next(Path(".").glob("custom_*.json")).read_text())["data"], results)
        self.assertEqual(json.loads(next(Path(".").glob("empty_*.json")).read_text())["data"], [])
        with next(Path(".").glob("search_results_*.csv")).open(newline="", encoding="utf-8") as f:
            self.assertEqual([row[1] for row in list(csv.reader(f))[1:]], results)
        self.assertIn("Google Search: sample", next(Path(".").glob("search_results_*.txt")).read_text())
        self.assertFalse(list(Path(".").glob("custom_*.txt")))

    def test_first_base_href_resolves_against_final_url_with_fallback(self):
        final = "https://example.com/redirect/latest/"
        for href, base in [
            ("../assets/", "https://example.com/redirect/assets/"),
            ("https://cdn.example.org/", "https://cdn.example.org/"),
            ("http://[bad", final),
            ("data:text/plain,bad", final),
        ]:
            with self.subTest(href=href):
                html = (f'<base target="_blank"><base href="{href}"><base href="/ignored/">'
                        '<a href="info">Info</a><img src="pic.png">')
                page = SimpleNamespace(url=final, content=html.encode())
                with patch.object(miner, "retry_request", return_value=page), \
                        patch.object(miner, "export_summary") as summary, \
                        patch.object(miner, "export_content") as export, \
                        patch.object(miner, "download_images") as images, redirect_stdout(io.StringIO()):
                    self.assertTrue(miner.scrape_url("https://old.example.org/", headless=True,
                                                    download_images=True, format="json"))
                self.assertEqual(summary.call_args.args[0], final)
                self.assertIn(base + "info", export.call_args.args[0])
                self.assertEqual(images.call_args.args[1], base)

    @patch.object(miner, "_colorama_init", None)
    def test_headless_requires_a_command_without_entering_the_menu(self):
        with patch.object(miner, "main_menu") as menu, redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as error:
            miner.main(["--headless", "--log", "unused.log"])
        self.assertEqual(error.exception.code, 2)
        menu.assert_not_called()
        self.assertFalse(Path("unused.log").exists())

    def test_inline_spacing_survives_export_and_keyword_matching(self):
        page = SimpleNamespace(content=b"""
            <title>Travel   tips</title>
            <h1>The <i>best</i> offers</h1>
            <p>Visit <strong>New</strong> York.</p>
            <p>Our web<em>site</em>, <b>today</b>!<br>More&nbsp;tips.</p>
            <p> <span> </span> </p>
        """)
        with patch.object(miner, "retry_request", return_value=page), \
                patch.object(miner, "export_content") as content, \
                patch.object(miner, "export_summary") as summary, redirect_stdout(io.StringIO()) as preview:
            self.assertTrue(miner.scrape_url(
                "https://example.test/", headless=True, format="json", filter="New York",
            ))
        self.assertEqual(summary.call_args.args[1], "Travel tips")
        self.assertEqual(content.call_args.args[0], [
            "Visit New York.", "Our website, today! More tips.", "h1: The best offers",
        ])
        self.assertIn("1 matches for 'New York'", preview.getvalue())

    def test_cli_rejects_conflicting_commands_before_any_side_effects(self):
        for args in (["--url", "https://example.test/", "--search", "sample"],
                     ["--headless", "--search", "sample", "--url", "https://example.test/"]):
            with patch.object(miner, "scrape_url") as scrape, patch.object(miner, "search_term") as search, \
                    redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                miner.main([*args, "--log", "unused.log"])
            self.assertEqual(error.exception.code, 2)
            self.assertIn("--url", stderr.getvalue())
            self.assertIn("--search", stderr.getvalue())
            scrape.assert_not_called()
            search.assert_not_called()
            self.assertFalse(Path("unused.log").exists())

    def test_declared_http_charset_is_used_for_title_and_content(self):
        for charset, codec, label in [
            ('CHARSET="windows-1251"', "cp1251", "Привет, мир!"),
            ("charset=iso-8859-1", "iso-8859-1", "Café"),
            ("charset=unknown-charset", "utf-8", "東京"),
        ]:
            with self.subTest(charset=charset):
                page = SimpleNamespace(
                    content=f"<title>{label}</title><p>{label}</p>".encode(codec),
                    headers={"content-type": f"text/html; {charset}"},
                )
                with patch.object(miner, "retry_request", return_value=page), \
                        patch.object(miner, "export_content") as content, \
                        patch.object(miner, "export_summary") as summary, redirect_stdout(io.StringIO()):
                    self.assertTrue(miner.scrape_url("https://example.org", headless=True, format="json"))
                self.assertEqual(summary.call_args.args[1], label)
                self.assertIn(label, content.call_args.args[0])

    def test_partial_writes_are_removed_without_touching_prior_exports(self):
        def fail(data, stream, **kwargs):
            stream.write('{"partial":')
            raise OSError("disk full")

        with patch.object(miner, "datetime", _FrozenDatetime), redirect_stdout(io.StringIO()):
            saved = Path(miner.export_content(["saved"], "json", "page"))
            original = saved.read_bytes()
            with patch.object(miner.json, "dump", side_effect=fail):
                self.assertIsNone(miner.export_content(["new"], "json", "page"))
                self.assertIsNone(miner.export_summary("https://example.org", "t", "", "", {}, "page"))
            self.assertEqual(list(Path(".").iterdir()), [saved])
            self.assertEqual(saved.read_bytes(), original)

    def test_close_failure_removes_incomplete_export(self):
        class FailingClose:
            def __init__(self, *args, **kwargs):
                self.stream = open(*args, **kwargs)

            def __enter__(self):
                return self.stream

            def __exit__(self, *args):
                self.stream.close()
                raise OSError("flush failed")

        with patch.object(miner, "open", FailingClose, create=True), redirect_stdout(io.StringIO()):
            self.assertIsNone(miner.export_content(["sample"], "txt", "attempt"))
        self.assertEqual(list(Path(".").iterdir()), [])

    def test_log_strips_ansi_and_restores_streams(self):
        log_path = Path("session.log")
        orig_out, orig_err = sys.stdout, sys.stderr
        def successful_scrape(*args, **kwargs):
            print("\x1b[32mOK\x1b[0m")
            return True

        with patch.object(miner, "scrape_url", side_effect=successful_scrape):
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

    def test_same_second_export_content_does_not_overwrite(self):
        ts = "20260501_123045"
        with patch.object(miner, "datetime", _FrozenDatetime), redirect_stdout(io.StringIO()):
            json1 = miner.export_content(["first-json"], "json", "report")
            json2 = miner.export_content(["second-json"], "json", "report")
            json3 = miner.export_content(["third-json"], "json", "report")
            csv1 = miner.export_content(["first-csv"], "csv", "report")
            csv2 = miner.export_content(["second-csv"], "csv", "report")
            txt1 = miner.export_content(["first-txt"], "txt", "report")
            txt2 = miner.export_content(["second-txt"], "txt", "report")

        self.assertEqual(json1, f"report_{ts}.json")
        self.assertEqual(json2, f"report_{ts}_1.json")
        self.assertEqual(json3, f"report_{ts}_2.json")
        self.assertEqual(json.loads(Path(json1).read_text(encoding="utf-8"))["data"], ["first-json"])
        self.assertEqual(json.loads(Path(json2).read_text(encoding="utf-8"))["data"], ["second-json"])
        self.assertEqual(json.loads(Path(json3).read_text(encoding="utf-8"))["data"], ["third-json"])

        self.assertEqual(csv1, f"report_{ts}.csv")
        self.assertEqual(csv2, f"report_{ts}_1.csv")
        with open(csv1, encoding="utf-8", newline="") as f:
            rows1 = list(csv.reader(f))
        with open(csv2, encoding="utf-8", newline="") as f:
            rows2 = list(csv.reader(f))
        self.assertEqual(rows1[1][1], "first-csv")
        self.assertEqual(rows2[1][1], "second-csv")

        self.assertEqual(txt1, f"report_{ts}.txt")
        self.assertEqual(txt2, f"report_{ts}_1.txt")
        self.assertIn("[1] first-txt", Path(txt1).read_text(encoding="utf-8"))
        self.assertIn("[1] second-txt", Path(txt2).read_text(encoding="utf-8"))

    def test_same_second_export_summary_does_not_overwrite(self):
        ts = "20260501_123045"
        with patch.object(miner, "datetime", _FrozenDatetime), redirect_stdout(io.StringIO()):
            path1 = miner.export_summary(
                "https://example.com/one", "Title One", "Desc 1", "k1", {"paragraphs": 1}, "site"
            )
            path2 = miner.export_summary(
                "https://example.com/two", "Title Two", "Desc 2", "k2", {"paragraphs": 2}, "site"
            )

        self.assertEqual(path1, f"site_summary_{ts}.json")
        self.assertEqual(path2, f"site_summary_{ts}_1.json")
        data1 = json.loads(Path(path1).read_text(encoding="utf-8"))
        data2 = json.loads(Path(path2).read_text(encoding="utf-8"))
        self.assertEqual(data1["title"], "Title One")
        self.assertEqual(data1["url"], "https://example.com/one")
        self.assertEqual(data2["title"], "Title Two")
        self.assertEqual(data2["url"], "https://example.com/two")

    def test_same_second_search_term_does_not_overwrite(self):
        ts = "20260501_123045"
        with patch.object(miner, "datetime", _FrozenDatetime), \
                patch.object(miner, "GOOGLESEARCH_AVAILABLE", True), \
                patch.object(
                    miner,
                    "search",
                    side_effect=[["https://first.example/"], ["https://second.example/"]],
                ), \
                redirect_stdout(io.StringIO()):
            miner.search_term("first query", headless=True, output="results")
            miner.search_term("second query", headless=True, output="results")

        file1 = Path(f"results_{ts}.txt")
        file2 = Path(f"results_{ts}_1.txt")
        self.assertTrue(file1.exists())
        self.assertTrue(file2.exists())
        text1 = file1.read_text(encoding="utf-8")
        text2 = file2.read_text(encoding="utf-8")
        self.assertIn("Google Search: first query", text1)
        self.assertIn("https://first.example/", text1)
        self.assertIn("Google Search: second query", text2)
        self.assertIn("https://second.example/", text2)

    def test_same_second_download_images_does_not_overwrite(self):
        ts = "20260501_123045"
        resp1 = _make_stream_response([b"first-img"], headers={"Content-Type": "image/jpeg"})
        resp2 = _make_stream_response([b"second-img"], headers={"Content-Type": "image/jpeg"})
        resp_oversize = _make_stream_response(
            [b"1234", b"567890"], headers={"Content-Type": "image/jpeg"}
        )

        with patch.object(miner, "datetime", _FrozenDatetime), \
                patch.object(miner.requests, "get", side_effect=[resp1, resp2, resp_oversize]), \
                redirect_stdout(io.StringIO()):
            dir1 = miner.download_images([{"src": "photo.jpg"}], "https://example.com/")
            dir2 = miner.download_images([{"src": "photo.jpg"}], "https://example.com/")
            dir3 = miner.download_images([{"src": "photo.jpg"}], "https://example.com/", max_bytes=5)

        self.assertEqual(dir1, f"images_{ts}")
        self.assertEqual(dir2, f"images_{ts}_1")
        self.assertIsNone(dir3)
        self.assertEqual((Path(dir1) / "photo.jpg").read_bytes(), b"first-img")
        self.assertEqual((Path(dir2) / "photo.jpg").read_bytes(), b"second-img")
        self.assertFalse(Path(f"images_{ts}_2").exists())

    def test_make_unique_dir_does_not_loop_when_parent_is_file(self):
        Path("blocker").write_text("not a dir", encoding="utf-8")
        with self.assertRaises(OSError):
            miner._make_unique_dir(os.path.join("blocker", "images"), "20260501_123045")
