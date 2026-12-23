"""Synthetic invoice templates and parser isolation boundaries."""
from __future__ import annotations

from base64 import a85encode
from io import BytesIO
import logging
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import pypdf
from pypdf._encryption import AlgV5, PasswordType
from pypdf.constants import UserAccessPermissions
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject
from pypdf.generic import _font

from hestia.budget import gmail_worker as worker
from hestia.budget.gmail_document import extract_document
from hestia.budget.gmail_invoice import ImportedInvoice, extract_invoice, has_provider_invoice_number


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail"
_FIXTURE_ENV = {"HESTIA_BUDGET_RECEIPTS_PARSER_ALLOW_SUBPROCESS": "1"}


def _pdf_text(*lines: bytes) -> bytes:
    return b"BT /F1 12 Tf 14 TL 72 720 Td " + b" T* ".join(b"(" + line + b") Tj" for line in lines) + b" ET"


def _write_pdf(writer: pypdf.PdfWriter) -> bytes:
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _add_pdf_page(writer: pypdf.PdfWriter, data: bytes | None, *, flate: bool = False) -> None:
    page = writer.add_blank_page(width=612, height=792)
    if data is None:
        return
    stream = DecodedStreamObject()
    stream.set_data(data)
    page[NameObject("/Contents")] = writer._add_object(stream.flate_encode() if flate else stream)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }),
        }),
    })


def _pdf_writer(*streams: bytes | None, flate: bool = False) -> pypdf.PdfWriter:
    writer = pypdf.PdfWriter()
    for data in streams:
        _add_pdf_page(writer, data, flate=flate)
    return writer


def _without_free_xref_entry(pdf: bytes) -> bytes:
    # The offsets still address the same objects and xref table after omitting
    # object 0. Only the first subsection's start number and count change.
    before, xref, entries = pdf.partition(b"\nxref\n")
    subsection, _, entries = entries.partition(b"\n")
    first, count = subsection.split()
    assert first == b"0" and entries.startswith(b"0000000000 65535 f \n")
    return before + xref + f"1 {int(count) - 1}\n".encode() + entries.split(b"\n", 1)[1]


class TestGmailInvoice(unittest.TestCase):
    def test_provider_templates_through_the_worker_socket(self):
        templates = {
            "respect-energy.txt": ImportedInvoice("Respect Energy", "7791011327", "RE/09/2026/042", "231.8", "PLN",
                                                  "2026-09-04", "2026-09-25"),
            "pdf_text/orange_invoice.txt": ImportedInvoice("Orange", "5260250995", "26110200000001", "88.1", "PLN",
                                                           "2026-11-14", "2026-11-30"),
            "pdf_text/play_invoice.txt": ImportedInvoice("Play", "9512120077", "F/40000001/11/26", "150.37", "PLN",
                                                         "2026-11-08", "2026-11-23"),
            "pdf_text/tmobile_invoice.txt": ImportedInvoice("T-Mobile", "5261040567", "501234567890", "59.99", "PLN",
                                                            "2026-09-09", "2026-09-23"),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "parse.sock")
            client = worker.ReceiptParserWorker(path)
            self.assertFalse(client.ready())
            sidecar_script = """
import sys
from hestia.budget.gmail_worker import serve

assert 'pypdf' not in sys.modules
sys.path.insert(0, sys.argv[2])
serve(sys.argv[1])
"""
            with subprocess.Popen(
                (sys.executable, "-B", "-c", sidecar_script, path, str(Path(pypdf.__file__).resolve().parents[1])),
                env={}, stderr=subprocess.DEVNULL,
            ) as sidecar:
                try:
                    for _ in range(50):
                        if client.ready():
                            break
                        time.sleep(0.01)
                    self.assertTrue(client.ready())
                    self.assertEqual(stat.S_IMODE(Path(path).stat().st_mode), 0o600)
                    for name, expected in templates.items():
                        with self.subTest(name=name):
                            kind = "html" if name.endswith(".html") else "text"
                            parsed = client.parse(kind, (_FIXTURES / name).read_bytes())
                            self.assertEqual(extract_invoice(parsed), expected)
                            self.assertTrue(has_provider_invoice_number(parsed))
                            self.assertFalse(has_provider_invoice_number(parsed.replace(expected.invoice_number,
                                                                                        "unexpected-format")))
                    with self.assertRaises(worker.WorkerRejected) as rejection:
                        client.parse("html", b"\xff")
                    self.assertEqual(rejection.exception.subcode, "encoding")
                    self.assertEqual(client._exchange(b"H\xff", deadline=time.monotonic() + 1), b"-")
                    writer = _pdf_writer(_pdf_text(
                        b"Orange", b"Numer dokumentu: FV/2026/042", b"Kwota: 12,19 EUR", b"Termin platnosci: 05.02.2026",
                    ), flate=True)
                    permissions = UserAccessPermissions.all() & ~(
                        UserAccessPermissions.EXTRACT | UserAccessPermissions.EXTRACT_TEXT_AND_GRAPHICS
                    )
                    writer.encrypt(user_password="", owner_password="synthetic owner", algorithm="AES-256",
                                   permissions_flag=permissions)
                    parsed = client.parse("pdf", _write_pdf(writer))
                    self.assertEqual(parsed, "Orange\nNumer dokumentu: FV/2026/042\nKwota: 12,19 EUR\n"
                                             "Termin platnosci: 05.02.2026")
                    # Extraction only: this generic layout is not the real Orange template.
                    self.assertIsNone(extract_invoice(parsed))
                    payload = _write_pdf(_pdf_writer(_pdf_text(b"item", *([b"line"] * worker.MAX_TEXT_LINES)),
                                                     _pdf_text(b"Total: 10 PLN"), flate=True))
                    parsed = client.parse("pdf", payload)
                    self.assertTrue(parsed.truncated)
                    self.assertTrue(parsed.endswith("Total: 10 PLN"))
                    self.assertEqual(client._exchange(b"p" + payload, deadline=time.monotonic() + 1),
                                     b"-text_size")
                    with self.assertRaises(worker.WorkerRejected) as rejection:
                        client.parse("pdf", b"%PDF-synthetic")
                    self.assertEqual(rejection.exception.subcode, "invalid_pdf")
                finally:
                    sidecar.terminate()

class TestGmailWorker(unittest.TestCase):
    def test_pdf_page_limit_and_empty_text(self):
        pages = [None] * worker.MAX_PDF_PAGES
        self.assertEqual(worker._render(b"P" + _write_pdf(_pdf_writer(*pages))), b"+")
        self.assertEqual(worker._render(b"P" + _write_pdf(_pdf_writer(*pages, None))), b"-pages")
        pdf = _write_pdf(_pdf_writer(_pdf_text(b"First page"), None, _pdf_text(b"Last page")))
        self.assertEqual(worker._render(b"P" + pdf), b"+First page\nLast page")

    def test_pdf_allows_only_empty_user_passwords(self):
        for algorithm, user_password, owner_password, expected in (
            ("AES-256", "", "synthetic owner", b"+Synthetic invoice"),
            ("AES-256", "", None, b"+Synthetic invoice"),
            ("AES-128", "", None, b"+Synthetic invoice"),
            ("AES-256", "synthetic user", "synthetic owner", b"-encrypted"),
        ):
            with self.subTest(algorithm=algorithm, empty_user=not user_password, explicit_owner=owner_password is not None):
                writer = _pdf_writer(_pdf_text(b"Synthetic invoice"), flate=True)
                writer.encrypt(user_password=user_password, owner_password=owner_password, algorithm=algorithm)
                self.assertEqual(worker._render(b"P" + _write_pdf(writer)), expected)

    def test_pdf_rejects_empty_owner_password_with_nonempty_user_password(self):
        writer = _pdf_writer(_pdf_text(b"Synthetic invoice"))
        generate_values = AlgV5.generate_values

        def generate_with_empty_owner(revision, user_password, _owner_password, *args):
            # PdfWriter substitutes the user password for an empty owner password.
            return generate_values(revision, user_password, b"", *args)

        with patch.object(AlgV5, "generate_values", side_effect=generate_with_empty_owner):
            writer.encrypt(user_password="synthetic user", owner_password="", algorithm="AES-256")
        pdf = _write_pdf(writer)
        self.assertEqual(pypdf.PdfReader(BytesIO(pdf), strict=True).decrypt(b""), PasswordType.OWNER_PASSWORD)
        self.assertEqual(worker._render(b"P" + pdf), b"-encrypted")

    def test_pdf_allows_nonzero_xref_subsection_in_strict_mode(self):
        pdf = _without_free_xref_entry(_write_pdf(_pdf_writer(_pdf_text(b"Synthetic invoice"))))
        with self.assertLogs("pypdf._reader", level="WARNING") as warnings:
            reader = pypdf.PdfReader(BytesIO(pdf), strict=True)
            self.assertEqual(reader.pages[0].extract_text(), "Synthetic invoice")
        self.assertIn("Xref table not zero-indexed.", warnings.output[0])
        with self.assertNoLogs("pypdf", level="WARNING"):
            self.assertEqual(worker._render(b"P" + pdf), b"+Synthetic invoice")

    def test_pdf_allows_cff_encoding_fallback(self):
        writer = _pdf_writer(_pdf_text(b"Synthetic invoice"))
        font = writer.pages[0]["/Resources"]["/Font"]["/F1"]
        cff = DecodedStreamObject()
        cff[NameObject("/Subtype")] = NameObject("/Type1C")
        font[NameObject("/FontDescriptor")] = DictionaryObject({
            NameObject("/FontFile3"): writer._add_object(cff),
        })
        pdf = _write_pdf(writer)
        with patch.object(_font, "HAS_FONTTOOLS", False):
            with self.assertLogs("pypdf._cmap", level="WARNING") as warnings:
                reader = pypdf.PdfReader(BytesIO(pdf), strict=True)
                self.assertEqual(reader.pages[0].extract_text(), "Synthetic invoice")
            self.assertIn("fontTools is required to fully parse the encoding of a CFF Type1 font", warnings.output[0])
            with self.assertNoLogs("pypdf", level="WARNING"):
                self.assertEqual(worker._render(b"P" + pdf), b"+Synthetic invoice")

    def test_pdf_keeps_unrecognized_warning_templates_fail_closed(self):
        pdf = _write_pdf(_pdf_writer(_pdf_text(b"Synthetic invoice")))
        allowed_message = "Xref table not zero-indexed. ID numbers for objects will be corrected."
        logger = logging.getLogger("pypdf._reader")
        for log in (
            lambda: logger.warning("%s", allowed_message),
            lambda: logger.error(allowed_message),
            lambda: logging.getLogger("pypdf.filters").warning(allowed_message),
        ):
            with patch.object(pypdf.PdfReader, "read", side_effect=log), self.assertNoLogs("pypdf", level="WARNING"):
                self.assertEqual(worker._render(b"P" + pdf), b"-invalid_pdf")

    def test_pdf_rejects_raw_and_decompressed_stream_overflow(self):
        oversized = b" " * (worker.MAX_PDF_STREAM_BYTES + 1)
        for flate, expected in ((False, b"-pdf_limit"), (True, b"-stream_size")):
            with self.subTest(flate=flate):
                pdf = _write_pdf(_pdf_writer(oversized, flate=flate))
                self.assertLess(len(pdf), worker.MAX_PDF_BYTES)
                self.assertEqual(worker._render(b"P" + pdf), expected)

        writer = _pdf_writer(oversized, flate=True)
        del writer.pages[0]["/Resources"]
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-stream_size")

    def test_pdf_supports_bounded_ascii85_streams(self):
        writer = _pdf_writer(a85encode(_pdf_text(b"Synthetic text"), adobe=True, wrapcol=17))
        writer.pages[0]["/Contents"][NameObject("/Filter")] = NameObject("/ASCII85Decode")
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"+Synthetic text")

        writer = _pdf_writer(b"z" * (worker.MAX_PDF_STREAM_BYTES // 4 + 1) + b"~>")
        writer.pages[0]["/Contents"][NameObject("/Filter")] = NameObject("/ASCII85Decode")
        pdf = _write_pdf(writer)
        self.assertLess(len(pdf), worker.MAX_PDF_STREAM_BYTES)
        self.assertEqual(worker._render(b"P" + pdf), b"-stream_size")

    def test_pdf_rejects_aggregate_decompressed_overflow(self):
        stream = b" " * worker.MAX_PDF_STREAM_BYTES
        pdf = _write_pdf(_pdf_writer(stream, stream, flate=True))
        self.assertEqual(worker._render(b"P" + pdf), b"+")
        for flate in (False, True):
            with self.subTest(flate=flate):
                writer = _pdf_writer(stream, stream, flate=True)
                _add_pdf_page(writer, b"q Q", flate=flate)
                self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-stream_size")

    def test_pdf_counts_a_stream_once_that_several_pages_share(self):
        writer = _pdf_writer(b" " * worker.MAX_PDF_STREAM_BYTES, b"", b"", flate=True)
        for page in writer.pages[1:]:
            page[NameObject("/Contents")] = writer.pages[0].raw_get("/Contents")
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"+")

    def test_pdf_rejects_filter_output_above_stream_limit(self):
        writer = _pdf_writer(b"\x00" * worker.MAX_PDF_STREAM_BYTES)
        contents = writer.pages[0]["/Contents"]
        # pypdf's pure-Python CCITT filter adds a TIFF header to the encoded bytes.
        contents[NameObject("/Filter")] = NameObject("/CCITTFaxDecode")
        pdf = _write_pdf(writer)
        self.assertLess(len(pdf), worker.MAX_PDF_BYTES)
        self.assertEqual(worker._render(b"P" + pdf), b"-stream_size")

    def test_pdf_applies_stream_budget_to_cross_reference_streams(self):
        original = _write_pdf(_pdf_writer(None))
        incremental = pypdf.PdfWriter(BytesIO(original), incremental=True)
        incremental.add_metadata({"/Subject": "Synthetic update"})
        pdf = _write_pdf(incremental)
        self.assertEqual(worker._render(b"P" + pdf), b"+")
        with patch.object(worker, "MAX_PDF_DECOMPRESSED_BYTES", 1):
            self.assertEqual(worker._render(b"P" + pdf), b"-stream_size")

    def test_pdf_bounds_flate_trailing_whitespace(self):
        writer = _pdf_writer(_pdf_text(b"Synthetic invoice"), flate=True)
        contents = writer.pages[0]["/Contents"]
        encoded = contents._data
        max_padding = b" \t\r\n\f\0" * 5 + b"\r\n"
        for trailing, expected in (
            (b"\n", b"+Synthetic invoice"),
            (b"\r\n", b"+Synthetic invoice"),
            (max_padding, b"+Synthetic invoice"),
            (max_padding + b" ", b"-invalid_pdf"),
            (b"\r\ntrailing bytes\n", b"-invalid_pdf"),
            (b"\v", b"-invalid_pdf"),
        ):
            with self.subTest(trailing=trailing):
                contents._data = encoded + trailing
                self.assertEqual(worker._render(b"P" + _write_pdf(writer)), expected)
        contents._data = encoded[:-1]
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-invalid_pdf")

    def test_pdf_rejects_external_streams(self):
        writer = _pdf_writer(_pdf_text(b"External invoice"))
        writer.pages[0]["/Contents"][NameObject("/F")] = TextStringObject("https://example.test/content")
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-unsupported")

    def test_pdf_rejects_nested_page_tree_and_content(self):
        writer = _pdf_writer(_pdf_text(b"Visible invoice"))
        node = writer.pages[0].indirect_reference
        pages = writer.root_object["/Pages"]
        for _ in range(worker.MAX_PDF_RECURSION + 1):
            parent = DictionaryObject({
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject([node]),
                NameObject("/Count"): NumberObject(1),
            })
            parent_ref = writer._add_object(parent)
            node.get_object()[NameObject("/Parent")] = parent_ref
            node = parent_ref
        pages[NameObject("/Kids")] = ArrayObject([node])
        node.get_object()[NameObject("/Parent")] = pages.indirect_reference
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-pdf_limit")

        brackets = worker.MAX_PDF_RECURSION + 1
        nested = b"BT /F1 12 Tf " + b"[" * brackets + b"(Hidden)" + b"]" * brackets + b" TJ ET"
        self.assertEqual(worker._render(b"P" + _write_pdf(_pdf_writer(nested))), b"-invalid_pdf")

    def test_pdf_rejects_malformed_input(self):
        truncated = _write_pdf(_pdf_writer(_pdf_text(b"Synthetic invoice"))).removesuffix(b"%%EOF\n")
        for data in (b"%PDF-1.7\n", b"%PDF-1.7\n%%EOF", b"%PDF-synthetic", truncated):
            with self.subTest(data=data):
                self.assertEqual(worker._render(b"P" + data), b"-invalid_pdf")
        writer = _pdf_writer(None)
        writer.pages[0][NameObject("/Contents")] = NumberObject(1)
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-invalid_pdf")

    def test_long_pdf_keeps_the_invoice_header_and_final_page(self):
        summary = (b"Invoice number: EXAMPLE-2026-17", b"Date of issue: 2026-11-20", b"Seller: example.test")
        amount = b"Do zap\x80aty: 19,27 PLN"
        itemisation = (b"Itemisation line",) * (worker.MAX_TEXT_LINES + 1)
        for starts_with_amount in (True, False):
            with self.subTest(starts_with_amount=starts_with_amount):
                opening = (*summary, amount) if starts_with_amount else summary
                closing = (b"Payment summary",) if starts_with_amount else (b"Payment summary", amount)
                writer = _pdf_writer(_pdf_text(*opening), _pdf_text(*itemisation),
                                     _pdf_text(b"More itemisation"), _pdf_text(*closing), flate=True)
                for page in writer.pages:
                    page["/Resources"]["/Font"]["/F1"][NameObject("/Encoding")] = DictionaryObject({
                        NameObject("/BaseEncoding"): NameObject("/WinAnsiEncoding"),
                        NameObject("/Differences"): ArrayObject([NumberObject(128), NameObject("/lslash")]),
                    })
                payload = _write_pdf(writer)
                response = worker._render(b"d" + payload)
                parsed = worker._validate_output(response, allow_truncated=True)
                self.assertTrue(parsed.truncated)
                self.assertEqual(len(parsed.splitlines()), worker.MAX_TEXT_LINES)
                self.assertIn("Do zapłaty: 19,27 PLN", parsed)
                self.assertIn("Payment summary", parsed)
                invoice = extract_document(parsed, merchant="example.test", pdf=True)
                self.assertEqual((invoice.invoice_number, invoice.amount, invoice.issue_date),
                                 ("EXAMPLE-2026-17", "19.27", "2026-11-20"))

    def test_legacy_pdf_requests_reject_truncated_text(self):
        payload = _write_pdf(_pdf_writer(_pdf_text(b"An item", b"a" * worker.MAX_TEXT_BYTES), flate=True))
        for kind in (b"p", b"P"):
            with self.subTest(kind=kind):
                self.assertEqual(worker._render(kind + payload), b"-text_size")

    def test_pdf_text_byte_limit_drops_whole_lines(self):
        first = b"a" * (worker.MAX_TEXT_BYTES - 1)
        oversized = b"b" * (worker.MAX_TEXT_BYTES + 1)
        pdf = _write_pdf(_pdf_writer(_pdf_text(first, b"No room for this"),
                                     _pdf_text(b"Omitted", oversized, b"Total: 10 PLN")))
        self.assertEqual(worker._render(b"d" + pdf), b"~Total: 10 PLN")

    def test_pdf_reserves_the_bottom_of_the_last_page_for_payment(self):
        first = ["Invoice number: SYN-042", "Date of issue: 2026-11-20"] + ["Page one item"] * 219
        middle = ["Page two item"] * 220
        last = ["Final page top"] * 51 + ["Final page item"] * 99 + ["Do zapłaty: 4 100,00 zł"]
        for pages in ((first, middle, last), (first + middle + last,)):
            with self.subTest(page_count=len(pages)):
                pdf = _write_pdf(_pdf_writer(*[None] * len(pages)))
                with patch.object(pypdf.PageObject, "extract_text", side_effect=["\n".join(page) for page in pages]):
                    parsed = worker._validate_output(worker._render(b"d" + pdf), allow_truncated=True)
                self.assertTrue(parsed.truncated)
                self.assertEqual(len(parsed.splitlines()), worker.MAX_TEXT_LINES)
                self.assertEqual(parsed.splitlines()[-1], "Do zapłaty: 4 100,00 zł")
                self.assertNotIn("Final page top", parsed)
                invoice = extract_document(parsed, merchant="vendor.example.test", pdf=True)
                self.assertEqual((invoice.invoice_number, invoice.amount), ("SYN-042", "4100"))

    def test_pdf_tail_byte_budget_keeps_whole_utf8_lines(self):
        first = "a" * (worker.MAX_TEXT_BYTES - 1)
        final = "ż" * (worker._PDF_LAST_PAGE_BYTES // 2) + "\nDo zapłaty: 4 100,00 zł"
        pdf = _write_pdf(_pdf_writer(None, None))
        with patch.object(pypdf.PageObject, "extract_text", side_effect=[first, final]):
            self.assertEqual(worker._render(b"d" + pdf), "~Do zapłaty: 4 100,00 zł".encode())

    def test_pdf_skips_middle_text_extraction_when_front_is_full(self):
        itemisation = (b"Itemisation line",) * worker.MAX_TEXT_LINES
        writer = _pdf_writer(_pdf_text(*itemisation), _pdf_text(b"Discarded details"), _pdf_text(b"Total: 10 PLN"))
        with patch.object(pypdf.PageObject, "extract_text", side_effect=pypdf.PageObject.extract_text,
                          autospec=True) as extract:
            response = worker._render(b"d" + _write_pdf(writer))
        self.assertTrue(response.startswith(b"~"))
        self.assertIn(worker.PDF_TRUNCATION_MARKER.encode("ascii"), response)
        self.assertTrue(response.endswith(b"\nTotal: 10 PLN"))
        self.assertEqual([call.args[0].indirect_reference.idnum for call in extract.call_args_list],
                         [writer.pages[i].indirect_reference.idnum for i in (0, 2)])
        blank_tail = _pdf_writer(_pdf_text(*itemisation, b"Overflow"), None)
        blank_response = worker._render(b"d" + _write_pdf(blank_tail))
        self.assertTrue(blank_response.startswith(b"~"))
        self.assertTrue(blank_response.endswith(b"\n" + worker.PDF_TRUNCATION_MARKER.encode("ascii")))

    def test_pdf_discards_text_without_skipping_stream_validation(self):
        itemisation = (b"Itemisation line",) * (worker.MAX_TEXT_LINES + 1)
        writer = _pdf_writer(_pdf_text(*itemisation), None, _pdf_text(b"Total: 10 PLN"))
        writer.pages[1][NameObject("/Contents")] = NumberObject(1)
        self.assertEqual(worker._render(b"d" + _write_pdf(writer)), b"-invalid_pdf")
        oversized = b" " * (worker.MAX_PDF_STREAM_BYTES + 1)
        writer = _pdf_writer(_pdf_text(*itemisation), oversized, _pdf_text(b"Total: 10 PLN"), flate=True)
        self.assertEqual(worker._render(b"d" + _write_pdf(writer)), b"-stream_size")

    def test_pdf_text_keeps_visible_normalization_and_combining_limit(self):
        with patch.object(pypdf.PageObject, "extract_text", return_value="e\u0301\r\n\tExample\0\rlast"):
            pdf = _write_pdf(_pdf_writer(None))
            self.assertEqual(worker._render(b"d" + pdf), "+é\nExample\nlast".encode())
        with patch.object(pypdf.PageObject, "extract_text", return_value="e" + "\u0301" * 9):
            self.assertEqual(worker._render(b"d" + pdf), b"-combining_marks")

    def test_pdf_resource_error_subcodes_exclude_exception_details(self):
        pdf = _write_pdf(_pdf_writer(None))
        for error, expected in (
            (RecursionError("synthetic private detail"), b"-pdf_recursion"),
            (MemoryError("synthetic private detail"), b"-memory"),
        ):
            with self.subTest(error=type(error)), patch.object(pypdf.PdfReader, "read", side_effect=error):
                self.assertEqual(worker._render(b"P" + pdf), expected)

    def test_pdf_does_not_resolve_actions(self):
        writer = _pdf_writer(_pdf_text(b"Visible invoice"))
        launch = DictionaryObject({
            NameObject("/S"): NameObject("/Launch"),
            NameObject("/F"): TextStringObject("https://example.test/action"),
        })
        javascript = DictionaryObject({
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert('Hidden JavaScript')"),
        })
        writer.root_object[NameObject("/OpenAction")] = launch
        writer.pages[0][NameObject("/AA")] = DictionaryObject({NameObject("/O"): javascript})
        self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"+Visible invoice")

    def test_pdf_rejects_cyclic_forms_without_logging_their_contents(self):
        writer = _pdf_writer(b"/SyntheticForm Do")
        form = DecodedStreamObject()
        form.set_data(b"/SyntheticForm Do")
        form[NameObject("/Subtype")] = NameObject("/Form")
        xobjects = DictionaryObject({NameObject("/SyntheticForm"): writer._add_object(form)})
        resources = writer.pages[0]["/Resources"]
        resources[NameObject("/XObject")] = xobjects
        form[NameObject("/Resources")] = resources
        with self.assertNoLogs("pypdf", level="WARNING"):
            self.assertEqual(worker._render(b"P" + _write_pdf(writer)), b"-invalid_pdf")

    def test_timed_out_client_disconnect_kills_real_parser_child(self):
        runnable = """
import os
from pathlib import Path
import sys
import time
from hestia.budget import gmail_worker as worker

def hang(_request):
    Path(sys.argv[2]).write_text(str(os.getpid()))
    time.sleep(20)
    return b'+late'

worker._render = hang
worker.serve(sys.argv[1])
"""
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "parse.sock")
            marker = Path(directory) / "child.pid"
            client = worker.ReceiptParserWorker(path)
            with subprocess.Popen((sys.executable, "-B", "-c", runnable, path, str(marker)),
                                  env={}, stderr=subprocess.DEVNULL) as sidecar:
                try:
                    for _ in range(50):
                        if client.ready():
                            break
                        time.sleep(0.01)
                    self.assertTrue(client.ready())
                    with patch.object(worker, "PARSE_TIMEOUT_SECONDS", 1.0):
                        with self.assertRaises(worker.WorkerUnavailable) as unavailable:
                            client.parse("text", b"synthetic slow fixture")
                        self.assertEqual(unavailable.exception.subcode, "timeout")
                        self.assertTrue(client.ready())
                    child = int(marker.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(child, 0)
                finally:
                    sidecar.terminate()

    def test_worker_suppresses_active_html_and_preserves_forward_headers(self):
        markup = b"""<div>Begin forwarded message:</div>
        <div>From: Invoice &lt;billing@example.test&gt;</div><br><br>
        <div>A<style>invisible</style><svg><template>hidden</template></svg>
        <!-- invisible --><noscript><div>none</div></noscript><iframe>network</iframe><object>plugin</object>
        <img src="cid:mail" alt="read"/><embed src="https://example.test/x">B</div>
        <p>https://example.test/x cid:local data:;base64,AAAA javascript:alert(1)</p>"""
        rendered = worker._validate_output(worker._render(b"H" + markup))
        self.assertIn("Begin forwarded message:\nFrom: Invoice <billing@example.test>\n", rendered)
        self.assertIn("A B", rendered)
        for unwanted in ("invisible", "hidden", "none", "network", "plugin", "example.test/x", "alert(1)", "base64"):
            self.assertNotIn(unwanted, rendered)
        plain = "z\u0307\r\na\u200b\x07\tB\rEND"
        self.assertEqual(worker._validate_output(worker._render(b"T" + plain.encode())), "ż\na B\nEND")

    def test_request_and_response_bounds(self):
        for kind, body, subcode in (
            (b"X", b"a", "unsupported"), (b"T", None, "payload_type"), (b"H", b"", "empty"),
            (b"P", b"not PDF", "mime"), (b"P", b" \n%PDF-1.7", "mime"),
            (b"P", b"\xef\xbb\xbf%PDF-1.7", "mime"),
            (b"H", b"a" * (worker.MAX_HTML_BYTES + 1), "size"),
            (b"P", b"%PDF-" + b"x" * worker.MAX_PDF_BYTES, "size"),
        ):
            with self.subTest(kind=kind, subcode=subcode):
                with self.assertRaises(worker.WorkerRejected) as rejection:
                    worker._validate_request(kind, body)
                self.assertEqual(rejection.exception.subcode, subcode)
        for result in (b"???", b"-synthetic detail", b"+\xff", b"+\0", b"+" + b"X" * (worker.MAX_TEXT_BYTES + 1),
                       b"+" + b"\n" * worker.MAX_TEXT_LINES):
            with self.subTest(result=result[:10]):
                with self.assertRaises(worker.WorkerUnavailable) as unavailable:
                    worker._validate_output(result)
                self.assertEqual(unavailable.exception.subcode, "protocol")
        for value, expected in (
            ("x" * (worker.MAX_TEXT_BYTES + 1), b"-text_size"),
            ("é" * (worker.MAX_TEXT_BYTES // 2 + 1), b"-text_size"),
            ("x\n" * (worker.MAX_TEXT_LINES + 1), b"-text_lines"),
            ("x" + "\u0301" * 9, b"-combining_marks"),
        ):
            with self.subTest(value=value[:10]):
                self.assertEqual(worker._render(b"T" + value.encode()), expected)
        self.assertEqual(worker._render(b"H\xff"), b"-encoding")
        with self.assertRaises(worker.WorkerRejected):
            worker.ReceiptParserWorker().parse("unknown", b"invalid")
        with self.assertRaises(worker.PDFUnsupported) as unsupported:
            worker._validate_output(b"!")
        self.assertEqual(unsupported.exception.subcode, "unsupported")

    def test_worker_exception_subcodes_accept_only_fixed_values(self):
        for error_type, default in ((worker.WorkerRejected, "parser_rejected"),
                                    (worker.WorkerUnavailable, "transport"),
                                    (worker.PDFUnsupported, "unsupported")):
            for value in ("synthetic private detail", ["mime"]):
                with self.subTest(error=error_type, value=value):
                    error = error_type("unchanged", subcode=value)
                    self.assertEqual(str(error), "unchanged")
                    self.assertEqual(error.subcode, default)

    def test_client_legacy_fallback_preserves_deadline_and_rejection(self):
        client = worker.ReceiptParserWorker()
        with patch.object(client, "_exchange", side_effect=(b"-", b"+fixture")) as exchange:
            self.assertEqual(client.parse("text", b"fixture"), "fixture")
        self.assertEqual([call.args for call in exchange.call_args_list], [(b"tfixture",), (b"Tfixture",)])
        self.assertEqual(exchange.call_args_list[0].kwargs, exchange.call_args_list[1].kwargs)

        with patch.object(client, "_exchange", return_value=b"-") as exchange:
            with self.assertRaises(worker.WorkerRejected) as rejection:
                client.parse("text", b"fixture")
        self.assertEqual(rejection.exception.subcode, "parser_rejected")
        self.assertEqual(exchange.call_count, 2)

        with patch.object(client, "_exchange", return_value=b"-encoding") as exchange:
            with self.assertRaises(worker.WorkerRejected) as rejection:
                client.parse("text", b"\xff")
        self.assertEqual(rejection.exception.subcode, "encoding")
        exchange.assert_called_once()

    def test_pdf_truncation_wire_format_in_both_rollout_orders(self):
        client = worker.ReceiptParserWorker()
        payload = b"%PDF-synthetic"
        for responses, kinds, truncated in (
            ((b"~fixture",), (b"d",), True),
            ((b"+fixture",), (b"d",), False),
            ((b"-", b"+fixture"), (b"d", b"p"), False),
            ((b"-", b"-", b"+fixture"), (b"d", b"p", b"P"), False),
        ):
            with self.subTest(kinds=kinds), patch.object(client, "_exchange", side_effect=responses) as exchange:
                result = client.parse("pdf", payload)
                self.assertEqual(result, "fixture")
                self.assertIs(result.truncated, truncated)
                self.assertEqual([call.args[0] for call in exchange.call_args_list], [kind + payload for kind in kinds])
                self.assertEqual(len({call.kwargs["deadline"] for call in exchange.call_args_list}), 1)
        with self.assertRaises(worker.WorkerUnavailable) as unavailable:
            worker._validate_output(b"~fixture")
        self.assertEqual(unavailable.exception.subcode, "protocol")

    def test_transport_subcodes(self):
        client = worker.ReceiptParserWorker()
        for error, expected in ((TimeoutError, "timeout"), (worker.WorkerRejected, "protocol"),
                                (ConnectionRefusedError, "connection")):
            with self.subTest(error=error), patch.object(worker.socket, "socket"), \
                 patch.object(worker, "_read_frame", side_effect=error):
                with self.assertRaises(worker.WorkerUnavailable) as unavailable:
                    client.parse("text", b"fixture")
                self.assertEqual(unavailable.exception.subcode, expected)

    def test_framing_and_deadline(self):
        with self.assertRaises(TimeoutError):
            worker._remaining(time.monotonic() - 1)
        reader, writer = socket.socketpair()
        deadline = time.monotonic() + 1
        with reader, writer:
            writer.sendall((0).to_bytes(4, "big"))
            with self.assertRaises(worker.WorkerRejected) as rejection:
                worker._read_frame(reader, 9, deadline)
            self.assertEqual(rejection.exception.subcode, "empty")
            writer.sendall((10).to_bytes(4, "big"))
            with self.assertRaises(worker.WorkerRejected) as rejection:
                worker._read_frame(reader, 9, deadline)
            self.assertEqual(rejection.exception.subcode, "size")
            writer.close()
            with self.assertRaises(worker.WorkerUnavailable) as unavailable:
                worker._read_frame(reader, 9, deadline)
            self.assertEqual(unavailable.exception.subcode, "worker_eof")
        with patch.object(worker.ReceiptParserWorker, "_exchange", return_value=b"-"):
            self.assertFalse(worker.ReceiptParserWorker().ready())

    def test_readiness_probe_times_out_when_the_socket_stays_silent(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = str(Path(directory) / "silent.sock")
            listener.bind(path)
            listener.listen(1)
            started = time.monotonic()
            self.assertFalse(worker.ReceiptParserWorker(path).ready())
            self.assertLess(time.monotonic() - started, 2)

    @patch.object(worker, "time")
    def test_supervisor_kills_child_on_timeout_and_peer_disconnect(self, clock):
        listener, client = MagicMock(), MagicMock()
        reader, writer = MagicMock(), MagicMock()
        clock.monotonic.return_value = 100.0
        deadline = 101.0
        with patch.object(worker.socket, "socketpair", return_value=(reader, writer)), \
             patch.object(worker.os, "fork", return_value=1), \
             patch.object(worker, "_read_frame", side_effect=(b"Tfixture", b"+fixture")), \
             patch.object(worker, "_send_frame") as send, \
             patch.object(worker.select, "select", return_value=([reader], [], [])), \
             patch.object(worker, "_kill_and_wait") as cleanup:
            worker._serve_request(listener, client, deadline)
        send.assert_called_once_with(client, b"+fixture", deadline)
        cleanup.assert_called_once_with(1)
        for reason, ready in (("timeout", []), ("peer disconnect", [client, reader])):
            with self.subTest(reason=reason), \
                 patch.object(worker.socket, "socketpair", return_value=(reader, writer)), \
                 patch.object(worker.os, "fork", return_value=2), \
                 patch.object(worker, "_read_frame", return_value=b"Tfixture"), \
                 patch.object(worker, "_send_frame") as send, \
                 patch.object(worker.select, "select", return_value=(ready, [], [])) as select, \
                 patch.object(worker.os, "kill") as kill, \
                 patch.object(worker.os, "waitpid") as wait:
                worker._serve_request(listener, client, deadline)
                select.assert_called_once_with((client, reader), (), (), 1.0)
                send.assert_not_called()
                kill.assert_called_once_with(2, signal.SIGKILL)
                wait.assert_called_once_with(2, 0)
        with patch.object(worker.os, "kill", side_effect=ProcessLookupError), patch.object(worker.os, "waitpid") as wait:
            worker._kill_and_wait(3)
        wait.assert_called_once_with(3, 0)

    def test_supervisor_ping_and_parser_child(self):
        listener, client, reader, writer = (MagicMock() for _ in range(4))
        deadline = time.monotonic() + 1
        with patch.object(worker, "_read_frame", return_value=b"?"), patch.object(worker, "_send_frame") as send:
            worker._serve_request(listener, client, deadline)
        send.assert_called_once_with(client, b"+", deadline)
        with patch.object(worker, "_read_frame", return_value=b"Tfixture"), \
             patch.object(worker, "_send_frame") as send, \
             patch.object(worker.socket, "socketpair", return_value=(reader, writer)), \
             patch.object(worker.os, "fork", return_value=0), \
             patch.object(worker.os, "_exit", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                worker._serve_request(listener, client, deadline)
        send.assert_called_once_with(writer, b"+fixture", deadline)
        for connection in (listener, client, reader):
            connection.close.assert_called_once()

    def test_pdf_parser_child_leaves_memory_headroom_for_the_supervisor(self):
        listener, client, reader, writer = (MagicMock() for _ in range(4))
        request = b"P" + _write_pdf(_pdf_writer(_pdf_text(b"Synthetic invoice")))
        deadline = time.monotonic() + 1
        with patch.object(worker.resource, "setrlimit") as set_limit, patch.object(worker, "_send_frame") as send:
            worker._parser_child(listener, client, reader, writer, request, deadline)
        set_limit.assert_called_once_with(worker.resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
        send.assert_called_once_with(writer, b"+Synthetic invoice", deadline)

    def test_diagnostic_pdf_child_preserves_legacy_reply_and_sandbox(self):
        deadline = time.monotonic() + 1
        for kind, expected in ((b"P", b"-"), (b"p", b"-invalid_pdf"), (b"d", b"-invalid_pdf")):
            with self.subTest(kind=kind):
                listener, client, reader, writer = (MagicMock() for _ in range(4))
                with patch.object(worker.resource, "setrlimit") as set_limit, patch.object(worker, "_send_frame") as send:
                    worker._parser_child(listener, client, reader, writer, kind + b"%PDF-synthetic", deadline)
                set_limit.assert_called_once_with(worker.resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
                send.assert_called_once_with(writer, expected, deadline)

    def test_supervisor_survives_a_rejected_client(self):
        listener, first, second = MagicMock(), MagicMock(), MagicMock()
        listener.__enter__.return_value = listener
        listener.accept.side_effect = ((first, None), (second, None), StopIteration)
        with patch.object(worker.Path, "unlink"), patch.object(worker.os, "umask"), \
             patch.object(worker.socket, "socket", return_value=listener), \
             patch.object(worker, "_serve_request", side_effect=(worker.WorkerRejected, None)) as serve:
            with self.assertRaises(StopIteration):
                worker.serve("/synthetic.sock")
        self.assertEqual([call.args[1] for call in serve.call_args_list], [first, second])

    def test_fixture_only_subprocess_without_inherited_environment(self):
        environment = _FIXTURE_ENV | {"FAKE_SECRET": "not propagated"}
        for production, configured in ((True, environment), (False, {})):
            with self.assertRaises(worker.WorkerUnavailable):
                worker.parse_fixture("orange.html", production=production, environ=configured)
        with patch.dict(os.environ, environment, clear=False):
            rendered = worker.parse_fixture("orange.html", production=False)
        self.assertIn("Orange Polska", rendered)
        self.assertNotIn("not propagated", rendered)
        for invalid in ("../orange.html", "/orange.html", "not.html", "play.txt"):
            with self.assertRaises(worker.WorkerRejected):
                worker.parse_fixture(invalid, production=False, environ=environment)
        with tempfile.TemporaryDirectory() as directory, patch.object(worker, "_FIXTURE_ROOT", Path(directory)):
            root = Path(directory)
            (root / "directory.html").mkdir()
            (root / "symlink.html").symlink_to(_FIXTURES / "orange.html")
            (root / "fake.pdf").write_bytes(b"not a PDF")
            for invalid in ("directory.html", "symlink.html", "fake.pdf"):
                with self.assertRaises(worker.WorkerRejected):
                    worker.parse_fixture(invalid, production=False, environ=environment)
        with patch.object(worker.subprocess, "Popen", side_effect=OSError):
            with self.assertRaises(worker.WorkerUnavailable):
                worker.parse_fixture("orange.html", production=False, environ=environment)

    def test_fixture_subprocess_limits_and_forced_stop(self):
        process = MagicMock()
        process.communicate.side_effect = (subprocess.TimeoutExpired("synthetic", 5), (b"", b""))
        with patch.object(worker.subprocess, "Popen", return_value=process) as spawn:
            with self.assertRaises(worker.WorkerUnavailable):
                worker.parse_fixture("orange.html", production=False, environ=_FIXTURE_ENV)
        self.assertEqual(spawn.call_args.kwargs["env"], {})
        process.kill.assert_called_once()
        process.communicate.side_effect = None
        process.communicate.return_value = (b"+ignored", b"")
        process.returncode = 1
        with patch.object(worker.subprocess, "Popen", return_value=process):
            with self.assertRaises(worker.WorkerUnavailable):
                worker.parse_fixture("orange.html", production=False, environ=_FIXTURE_ENV)
        stdout = BytesIO()
        with patch.object(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(b"<p>hello</p>"))), \
             patch.object(worker.sys, "stdout", SimpleNamespace(buffer=stdout)), \
             patch.object(worker.resource, "setrlimit") as set_limit:
            worker._fixture_child(b"H")
        self.assertEqual(stdout.getvalue(), b"+hello")
        self.assertEqual([call.args[1] for call in set_limit.call_args_list],
                         [(256 * 1024 * 1024,) * 2, (5, 5), (0, 0), (32, 32)])
