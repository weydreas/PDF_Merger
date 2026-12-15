"""Synthetic tests for the separate 2.0 mode, without external API."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, DictionaryObject, ArrayObject

from document_router import DocumentClass
from pdf_merger import process
from pdf_merger_v2 import MODE_DIR, page_category, process_v2, main


def make_pdf(path, kinds):
    writer = PdfWriter()
    for width, kind in kinds:
        page = writer.add_blank_page(width=width, height=100)
        if kind != "blank":
            data = b"0 0 m 50 50 l S" if kind == "graphic" else b"BT /F1 12 Tf 10 50 Td (" + kind.encode("ascii") + b") Tj ET"
            stream = DecodedStreamObject()
            stream.set_data(data)
            page[NameObject("/Contents")] = writer._add_object(stream)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    with path.open("wb") as file:
        writer.write(file)
    writer.close()


class V2Tests(unittest.TestCase):
    def setUp(self):
        # Match the existing legacy suite: capture Unicode independently of
        # the test runner console code page, without changing any assertions.
        for capture in (redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            capture.__enter__()
            self.addCleanup(capture.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # process_v2 canonicalizes its inputs. Windows TEMP can use an 8.3
        # alias; resolve the fixture too, so mocks use actual source identity.
        self.root = Path(tmp.name).resolve()
        self.input = self.root / "input"
        self.output = self.root / "output"
        self.input.mkdir()
        self.output.mkdir()
        self.env = self.root / ".env"
        self.env.write_text("PDF_MERGER_API_KEY=test-only-key\n", encoding="utf-8")
        self.lab = self.input / "2026-01-02-lab.pdf"
        self.study = self.input / "2026-01-01-study.pdf"
        self.undated = self.input / "unknown.pdf"
        make_pdf(self.lab, [(101, "result"), (102, "reference"), (103, "blank")])
        make_pdf(self.study, [(201, "graphic"), (202, "reference"), (203, "blank"), (204, "uncertain")])
        make_pdf(self.undated, [(301, "result")])

    def page_reply(self, cfg, text, **kwargs):
        return {"category": "reference_only" if text.strip() == "reference" else "retain"}

    def documents(self, paths, *args, **kwargs):
        self.assertEqual(len(paths), 2)
        self.assertEqual({p.resolve() for p in paths}, {self.lab, self.study})
        return {p: DocumentClass("lab", "Анализы", "test") if p.samefile(self.lab)
                else DocumentClass("study", "ЭКГ", "test") for p in paths}

    def widths(self, path):
        return [int(p.mediabox.width) for p in PdfReader(str(path)).pages]

    def test_isolated_runs_and_exact_page_coverage(self):
        original = {p: p.read_bytes() for p in self.input.iterdir()}
        legacy = self.output / "Анализы"
        legacy.mkdir()
        old = legacy / "2026.01.02-Анализы.pdf"
        old.write_bytes(self.lab.read_bytes())
        old_bytes = old.read_bytes()
        with patch("pdf_merger_v2.request_classification", side_effect=self.page_reply), patch(
                "pdf_merger_v2.classify_documents_with_ai", side_effect=self.documents):
            first = process_v2(self.input, self.output, env_file=self.env)
            second = process_v2(self.input, self.output, env_file=self.env)
        self.assertNotEqual(first, second)
        self.assertEqual(self.widths(first / "Пустые_страницы.pdf"), [203, 103])
        self.assertEqual(self.widths(first / "Информационные_страницы.pdf"), [202, 102])
        lab_output = first / "Анализы" / "2026.01.02-Анализы.pdf"
        self.assertTrue(lab_output.is_file(), [str(p.relative_to(first)) for p in first.rglob("*.pdf")])
        self.assertEqual(self.widths(lab_output), [101])
        self.assertEqual(self.widths(first / "Обследования" / "2026.01.01-ЭКГ.pdf"), [201, 204])
        self.assertEqual(self.widths(first / "На_проверку" / "Без-даты-0001.pdf"), [301])
        report = json.loads((first / "Состав_страниц.json").read_text(encoding="utf-8"))
        self.assertEqual(report["input_pages"], 8)
        self.assertEqual(report["output_pages"], 8)
        self.assertEqual(len({(p["source"], p["source_page"]) for p in report["pages"]}), 8)
        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertEqual({p: p.read_bytes() for p in self.input.iterdir()}, original)

    def test_failure_does_not_publish_partial_run(self):
        with patch("pdf_merger_v2.request_classification", side_effect=ValueError("API error")):
            with self.assertRaises(ValueError):
                process_v2(self.input, self.output, env_file=self.env)
        self.assertEqual(list((self.output / MODE_DIR).iterdir()), [])

    def test_invalid_page_answer_and_graphics_are_retained(self):
        pages = PdfReader(str(self.study)).pages
        with patch("pdf_merger_v2.request_classification", return_value={"category": "blank"}) as api:
            self.assertEqual(page_category(pages[0], None), "retain")
            api.assert_not_called()
            self.assertEqual(page_category(pages[1], None), "retain")
            self.assertEqual(page_category(pages[2], None), "blank")
            self.assertEqual(api.call_count, 1)

    def test_legacy_offline_stays_separate(self):
        with patch("pdf_merger_v2.request_classification") as api:
            result = process(self.input, self.output)
        api.assert_not_called()
        self.assertFalse((self.output / MODE_DIR).exists())
        self.assertGreater(result.groups_written, 0)

    def test_mid_write_failure_does_not_publish_or_change_old_results(self):
        old = self.output / "legacy.pdf"
        old.write_bytes(self.lab.read_bytes())
        before = old.read_bytes()
        from pdf_merger import _write_atomic
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated write failure")
            return _write_atomic(*args, **kwargs)

        with patch("pdf_merger_v2.request_classification", side_effect=self.page_reply), patch(
                "pdf_merger_v2.classify_documents_with_ai", side_effect=self.documents), patch(
                "pdf_merger_v2._write_atomic", side_effect=fail_second):
            with self.assertRaises(OSError):
                process_v2(self.input, self.output, env_file=self.env)
        self.assertEqual(calls, 2)
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(list((self.output / MODE_DIR).iterdir()), [])

    def test_changed_source_never_publishes(self):
        def changed_documents(paths, *args, **kwargs):
            make_pdf(self.lab, [(999, "result"), (102, "reference"), (103, "blank")])
            return self.documents(paths, *args, **kwargs)

        with patch("pdf_merger_v2.request_classification", side_effect=self.page_reply), patch(
                "pdf_merger_v2.classify_documents_with_ai", side_effect=changed_documents):
            with self.assertRaisesRegex(ValueError, "Исходный PDF изменился"):
                process_v2(self.input, self.output, env_file=self.env)
        self.assertEqual(list((self.output / MODE_DIR).iterdir()), [])

    def test_annotated_blank_is_not_discarded(self):
        writer = PdfWriter()
        self.addCleanup(writer.close)
        page = writer.add_blank_page(width=100, height=100)
        page[NameObject("/Annots")] = ArrayObject()
        with patch("pdf_merger_v2.request_classification") as api:
            self.assertEqual(page_category(page, None), "retain")
            api.assert_not_called()

    def test_cli_utf8_even_with_legacy_console_encoding(self):
        for path in self.input.iterdir():
            path.unlink()
        make_pdf(self.lab, [(111, "blank")])
        script = Path(__file__).resolve().parents[1] / "pdf_merger_v2.py"
        run = subprocess.run([sys.executable, str(script), "--input-dir", str(self.input),
                              "--output-dir", str(self.output), "--env-file", str(self.env),
                              "--allow-ai"], env=dict(os.environ, PYTHONIOENCODING="cp1252",
                                                       PDF_MERGER_API_KEY="test-only-key"),
                             capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", errors="replace"))
        self.assertIn("баланс 1 = 1", run.stdout.decode("utf-8"))
        self.assertEqual(len(list((self.output / MODE_DIR).glob("run-*"))), 1)

    def test_cli_requires_explicit_ai_consent(self):
        with self.assertRaises(SystemExit) as exc:
            main(["--input-dir", str(self.input), "--output-dir", str(self.output)])
        self.assertEqual(exc.exception.code, 2)
        self.assertFalse((self.output / MODE_DIR).exists())

    def test_all_blank_document_has_no_empty_main_pdf(self):
        for path in self.input.iterdir():
            path.unlink()
        make_pdf(self.lab, [(111, "blank"), (112, "blank")])
        with patch("pdf_merger_v2.request_classification") as api:
            run = process_v2(self.input, self.output, env_file=self.env)
        api.assert_not_called()
        self.assertEqual(self.widths(run / "Пустые_страницы.pdf"), [111, 112])
        self.assertEqual(len(list(run.rglob("*.pdf"))), 1)
