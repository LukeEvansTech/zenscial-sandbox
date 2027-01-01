"""Both renderers must refuse to write a document with unresolved markers.

The browser is faked (each "printed" body is a small reportlab PDF whose text we
choose); lookup, assembly, outline and compression are the real code.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pypdf import PdfReader
from reportlab.pdfgen import canvas

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import make_pdfs as M  # noqa: E402
import make_pdfs_single as S  # noqa: E402
import make_pdfs_volumes as V  # noqa: E402
from page_markers import MissingMarkersError  # noqa: E402

COVER = {"url": "", "title": "Site"}
SECTION = {"url": "section-01/", "title": "Alpha"}
TOPIC = {"url": "section-01/page-01/", "title": "Alpha — Topic 1"}


def make_pdf(pages: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for lines in pages:
        for i, line in enumerate(lines):
            c.drawString(50, 700 - 20 * i, line)
        c.showPage()
    c.save()
    return buf.getvalue()


class FakePage:
    """Stands in for a Playwright page: one figure and one h2 on the topic page."""

    def __init__(self, body: list[list[str]], numbers: dict[str, list[tuple[str, str]]]):
        self.body, self.numbers = body, numbers
        self.url = ""
        self.front: dict[str, str] = {}

    def goto(self, url, **_):
        self.url = url.split("/", 3)[3]
        if self.url.startswith("__"):
            self.front[self.url] = (M.SITE / self.url).read_text()

    def evaluate(self, script, *_):
        if script == S.NUMBER_AND_MARK_JS:
            return [{"tag": t, "number": n, "text": f"Heading {n}"}
                    for t, n in self.numbers[self.url]]
        if script == M.FIGURE_KINDS_JS:
            return [{"kind": "image", "alt": "Diagram"}] if self.url == TOPIC["url"] else []
        if script == S.REWRITE_JS:
            return "<p>body</p>"
        return None

    def pdf(self, **_):
        return make_pdf(self.body if self.url.endswith("_body.html") else [["front"]])

    def query_selector(self, *_):
        return None

    def add_style_tag(self, **_):
        pass

    wait_for_function = wait_for_timeout = lambda self, *a, **k: None


class RendererCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        site = root / "site"
        for item in (COVER, SECTION, TOPIC):
            (site / item["url"]).mkdir(parents=True, exist_ok=True)
            (site / item["url"] / "index.html").write_text("<head></head>")
        (site / "javascripts").mkdir()
        (site / "javascripts" / "mathjax.js").write_text("")
        (root / "manifest.json").write_text(json.dumps([COVER, SECTION, TOPIC]))
        self.out = root / "pdfs"
        self.out.mkdir()
        server = mock.Mock(server_address=("127.0.0.1", 1))
        for p in (mock.patch.multiple(M, SITE=site, OUT=self.out,
                                      MANIFEST=root / "manifest.json",
                                      start_server=lambda: server),
                  mock.patch.dict(os.environ)):
            p.start()
            self.addCleanup(p.stop)
        for name in ("PDF_ALLOW_MISSING_MARKERS", "PDF_LIMIT", "PDF_NO_GS",
                     "PDF_VOLUME", "FIT_WIDE_TABLES"):
            os.environ.pop(name, None)

    def outline(self, pdf: str) -> dict[str, int]:
        """Bookmark title -> 1-based body page (front matter is 3 sheets)."""
        reader = PdfReader(self.out / pdf)

        def walk(items):
            for it in items:
                if isinstance(it, list):
                    yield from walk(it)
                else:
                    yield it.title, reader.get_destination_page_number(it) - 2
        return dict(walk(reader.outline))


class SingleRenderTests(RendererCase):
    BODY = [["Welcome"], ["§H:1§"], ["filler"], ["§H:1.1§"], ["Figure 1. Diagram"]]

    def render(self, body):
        page = FakePage(body, {SECTION["url"]: [("h1", "1")], TOPIC["url"]: [("h1", "1.1")]})
        pw = mock.MagicMock()
        pw.return_value.__enter__.return_value.chromium.launch.return_value \
            .new_page.return_value = page
        out = io.StringIO()
        with mock.patch.object(S, "sync_playwright", pw), contextlib.redirect_stdout(out):
            S.main()
        return page, out.getvalue()

    def test_complete_document_keeps_exact_destinations(self):
        page, _ = self.render(self.BODY)
        marks = self.outline("zensical-manual.pdf")
        self.assertEqual((marks["Site"], marks["1 Alpha"], marks["1.1 Topic 1"]), (1, 2, 4))
        self.assertIn('<span class="pg">4</span>', page.front["__stoc.html"])
        self.assertIn('<span class="pg">5</span>', page.front["__stof.html"])

    def test_missing_heading_fails_without_writing(self):
        with self.assertRaisesRegex(MissingMarkersError, "§H:1.1§"):
            self.render(self.BODY[:3] + [["lost"]] + self.BODY[4:])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_figure_fails_without_writing(self):
        with self.assertRaisesRegex(MissingMarkersError, r"Figure 1\."):
            self.render(self.BODY[:4])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_warning_only_mode_still_builds(self):
        os.environ["PDF_ALLOW_MISSING_MARKERS"] = "1"
        _, log = self.render(self.BODY[:4])
        self.assertIn("WARNING: zensical-manual: 1 required marker(s)", log)
        self.assertTrue((self.out / "zensical-manual.pdf").exists())


class VolumeRenderTests(RendererCase):
    BODY = [["§H:1§"], ["§H:2§"], ["§H:2.1§"], ["Figure 1. Diagram"]]

    def render(self, body, topic=(("h1", "2"), ("h2", "2.1"))):
        page = FakePage(body, {SECTION["url"]: [("h1", "1")], TOPIC["url"]: list(topic)})
        vol = V.group_volumes([COVER, SECTION, TOPIC])[0]
        V.render_volume(page, 1, "http://127.0.0.1:1/", vol, "", "", "today")
        return page

    def test_complete_document_keeps_exact_destinations(self):
        page = self.render(self.BODY)
        marks = self.outline("vol1.pdf")
        self.assertEqual((marks["1 Alpha"], marks["2 Topic 1"], marks["2.1 Heading 2.1"]),
                         (1, 2, 3))
        self.assertIn('<span class="pg">4</span>', page.front["__vtof.html"])

    def test_missing_heading_fails_without_writing(self):
        with self.assertRaisesRegex(MissingMarkersError, "vol1: .*§H:2.1§"):
            self.render(self.BODY[:2] + self.BODY[3:])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_page_without_h1_fails(self):
        with self.assertRaisesRegex(MissingMarkersError, "§H:2§"):
            self.render([["§H:1§"], ["Figure 1. Diagram"]], topic=())

    def test_missing_figure_fails_without_writing(self):
        with self.assertRaisesRegex(MissingMarkersError, r"Figure 1\."):
            self.render(self.BODY[:3])
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
