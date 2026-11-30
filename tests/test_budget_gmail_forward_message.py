"""Original envelope extraction from synthetic forward messages."""

from datetime import datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
import re
import unittest

from hestia.budget.gmail_message import _parse_forward_date
from hestia.budget.gmail_trust import forward_sender_domain, unwrap_trusted_forward


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"


class GmailForwardEnvelopeTests(unittest.TestCase):
    def test_manual_forward_fixtures_use_example_test_mailboxes(self):
        for fixture in sorted(_FIXTURES.glob("*.eml")):
            with self.subTest(fixture=fixture.name):
                domains = re.findall(rb"[\w.+-]+@([\w.-]+)", fixture.read_bytes())
                self.assertTrue(domains)
                self.assertTrue(all(domain == b"example.test" or domain.endswith(b".example.test")
                                    for domain in domains))

    def test_inline_and_attached_forwards_extract_original_headers_and_body(self):
        cases = (
            ("inline_en", "Fri, Nov 20, 2026 at 3:27 PM", "Example purchase confirmation EN", "Amount paid: 17.25 PLN"),
            ("inline_pl", "pt., 20 lis 2026 o 15:27", "Przykładowe potwierdzenie zakupu PL", "Kwota zapłacona: 17,25 PLN"),
            ("inline_outlook", "Friday, November 20, 2026 3:27 PM", "Example purchase confirmation Outlook",
             "Amount paid: 17.25 PLN"),
            ("attached_message", "Fri, 20 Nov 2026 15:27:00 +0100", "Example purchase confirmation attachment",
             "Amount paid: 17.25 PLN"),
        )
        for filename, date, subject, body in cases:
            with self.subTest(fixture=filename):
                outer = BytesParser(policy=policy.default).parsebytes((_FIXTURES / f"{filename}.eml").read_bytes())
                original, manual = unwrap_trusted_forward(outer)
                self.assertTrue(manual)
                self.assertEqual(original["From"].addresses[0].addr_spec, "billing@merchant.example.test")
                self.assertEqual(forward_sender_domain(original), "merchant.example.test")
                self.assertEqual(dict(original.raw_items())["Date"], date)
                self.assertEqual(str(original["Subject"]), subject)
                self.assertEqual(_parse_forward_date(date).replace(tzinfo=None), datetime(2026, 11, 20, 15, 27))
                self.assertIn(body, original.get_content())
                self.assertNotIn("999", original.get_content())
                self.assertIsNone(original["Authentication-Results"])

    def test_outlook_polish_headers_and_duplicate_date_aliases(self):
        outer = BytesParser(policy=policy.default).parsebytes((_FIXTURES / "inline_outlook.eml").read_bytes())
        body = (outer.get_content().replace("Original Message", "Wiadomość oryginalna")
                .replace("From:", "Od:").replace("Sent:", "Wysłano:").replace("Subject:", "Temat:"))
        outer.set_content(body)
        original, manual = unwrap_trusted_forward(outer)
        self.assertTrue(manual)
        self.assertEqual(dict(original.raw_items())["Date"], "Friday, November 20, 2026 3:27 PM")
        outer.set_content(body.replace("Wysłano:", "Date: Thu, 19 Nov 2026 15:27:00 +0100\nWysłano:"))
        self.assertIsNone(unwrap_trusted_forward(outer))
