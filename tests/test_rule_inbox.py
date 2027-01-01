"""Unit tests for scripts/process_rule_inbox.py (offline, no network calls)."""

import datetime
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import audit_transactions as audit  # noqa: E402
import process_rule_inbox as inbox  # noqa: E402

Q4_2026_DATE = datetime.date(2026, 12, 10)


class TestProcessRuleInbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.clues = audit.load_rules_db(offline=True)

    def test_parse_restaurant_exception_sentence(self):
        row = inbox.parse_rule_text(
            "Ca Del Sole is a restaurant",
            self.db,
            self.clues,
            as_of=Q4_2026_DATE,
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["Merchant Name"], "Ca Del Sole")
        self.assertEqual(row["Keywords / Aliases"], "ca del sole")
        self.assertEqual(row["Best Card"], "Chase Freedom Flex")
        self.assertIn("7%", row["Effective Rate"])

    def test_parse_pwa_email_body_with_request_header(self):
        body = (
            "Request: The Venice West is live entertainment\n\n"
            "Suggested Merchant_Overrides row:\n"
            "Merchant Name: The Venice West\n"
        )
        row = inbox.parse_rule_text(body, self.db, self.clues, as_of=Q4_2026_DATE)
        self.assertIsNotNone(row)
        self.assertEqual(row["Merchant Name"], "The Venice West")
        self.assertEqual(row["Best Card"], "Discover It")

    def test_parse_explicit_card_override(self):
        row = inbox.parse_rule_text("Always use AAA Daily Advantage at Local Co-op", self.db, self.clues)
        self.assertIsNotNone(row)
        self.assertEqual(row["Merchant Name"], "Local Co-op")
        self.assertEqual(row["Best Card"], "AAA Daily Advantage")

    def test_build_override_batch_appends_new_updates_existing_and_marks_form_rows(self):
        new_row = inbox.parse_rule_text("Ca Del Sole is a restaurant", self.db, self.clues)
        update_row = inbox.parse_rule_text("Use Fidelity at Valencia Car Wash", self.db, self.clues)
        ops = inbox.build_override_batch(
            [update_row, new_row],
            self.db["merchantOverrides"],
            processed_sheet_rows=[2, 3],
            status_label="Processed (2026-12-12)",
        )

        self.assertEqual(ops[0]["op"], "write")
        self.assertEqual(ops[0]["range"], "Merchant_Overrides!A2:G2")
        self.assertEqual(ops[0]["data"][0][2], "Fidelity Rewards Visa Signature")

        self.assertEqual(ops[1]["op"], "append")
        self.assertEqual(ops[1]["range"], "Merchant_Overrides!A1")
        self.assertEqual(ops[1]["data"][0][0], "Ca Del Sole")
        self.assertEqual(ops[1]["data"][0][6], "Dining / Restaurants")

        self.assertEqual(ops[2]["op"], "write")
        self.assertEqual(ops[2]["range"], "'Form Responses 1'!D2")
        self.assertEqual(ops[2]["data"], [["Processed (2026-12-12)"]])
        self.assertEqual(ops[3]["range"], "'Form Responses 1'!D3")

    def test_fix_me_wrong_category_hint_binds_to_query_not_prefix(self):
        details = '{"type":"fix_me","query":"Gelson\'s","feedback":"Wrong category — this is a grocery store"}'
        row = inbox.parse_rule_text(
            "[FIX ME] Gelson's: Wrong category — this is a grocery store",
            self.db,
            self.clues,
            details_json=details,
            as_of=Q4_2026_DATE,
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["Merchant Name"], "Gelson's")
        self.assertEqual(row["Best Card"], "AAA Daily Advantage")
        self.assertEqual(row["Linked Category"], "Groceries / Supermarkets")


if __name__ == "__main__":
    unittest.main(verbosity=2)
