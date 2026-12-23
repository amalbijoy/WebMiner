import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import WebMiner as miner


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)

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
        offline = Mock()
        offline.raise_for_status.side_effect = miner.requests.HTTPError()
        with patch.object(miner.requests, "get", side_effect=[
            Mock(content=b"one"), Mock(content=b"two"), offline,
        ]) as fetch:
            miner.download_images(images, "https://example.com/sub/page.html")
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(fetch.call_args_list[0].args[0], "https://example.com/img/a.jpg")
        self.assertEqual(fetch.call_args_list[1].args[0], "https://example.com/a.jpg?two")
        files = {p.name: p.read_bytes() for p in Path(".").glob("images_*/*")}
        self.assertEqual(files, {"a.jpg": b"one", "a_1.jpg": b"two"})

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
