"""Unit tests for scripts/audit_transactions.py (offline, no network calls)."""

import datetime
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import audit_transactions as audit  # noqa: E402


class TestAuditTransactions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.clues = audit.load_rules_db(offline=True)

    def _ts(self, y: int, m: int, d: int) -> int:
        return int(datetime.datetime(y, m, d, 12, 0, tzinfo=datetime.timezone.utc).timestamp())

    def test_account_mapping_and_checking_skip(self):
        self.assertIsNone(
            audit.map_account_to_card({"id": "1", "name": "BofA Checking 2150", "org": {"name": "Bank of America"}}, {})
        )
        self.assertIsNone(
            audit.map_account_to_card({"id": "2", "name": "Mark_Yael (5607)", "org": {"name": "Chase Bank"}}, {})
        )
        self.assertEqual(
            audit.map_account_to_card({"id": "3", "name": "Amazon (9584)", "org": {"name": "Chase Bank"}}, {}),
            "Amazon Prime Visa",
        )
        self.assertEqual(
            audit.map_account_to_card({"id": "4", "name": "Visa Signature credit card (9115)", "org": {"name": "AAA Visa Signature"}}, {}),
            "AAA Daily Advantage",
        )
        self.assertEqual(
            audit.map_account_to_card({"id": "5", "name": "Discover it (1510)", "org": {"name": "Capital One"}}, {}),
            "Discover It",
        )

    def test_audit_flags_wrong_card_backup_offer_and_review(self):
        payload = {
            "accounts": [
                {
                    "id": "acc-amazon",
                    "name": "Amazon (9584)",
                    "org": {"name": "Chase Bank", "domain": "www.chase.com"},
                    "transactions": [
                        {
                            "id": "t-ralphs-offer",
                            "posted": self._ts(2026, 12, 2),
                            "amount": "-80.25",
                            "payee": "Ralphs",
                            "description": "RALPHS #0727",
                        },
                        {
                            "id": "t-ralphs-credit",
                            "posted": self._ts(2026, 12, 2),
                            "amount": "8.03",
                            "payee": "Ralphs",
                            "description": "Offer:Ralphs",
                        },
                        {
                            "id": "t-ralphs-no-offer",
                            "posted": self._ts(2026, 12, 4),
                            "amount": "-13.43",
                            "payee": "Ralphs",
                            "description": "RALPHS #0727",
                        },
                    ],
                },
                {
                    "id": "acc-discover",
                    "name": "Discover it (1510)",
                    "org": {"name": "Capital One", "domain": "www.capitalone.com"},
                    "transactions": [
                        {
                            "id": "t-cvs",
                            "posted": self._ts(2026, 12, 4),
                            "amount": "-2.78",
                            "payee": "CVS",
                            "description": "CVS/PHARMACY #09858",
                        },
                        {
                            "id": "t-dining",
                            "posted": self._ts(2026, 12, 11),
                            "amount": "-13.01",
                            "payee": "Panda Express",
                            "description": "PANDA EXPRESS 247",
                        },
                        {
                            "id": "t-unknown",
                            "posted": self._ts(2026, 12, 10),
                            "amount": "-42.00",
                            "payee": "Xyzzy Local",
                            "description": "XYZZY LOCAL 999",
                        },
                    ],
                },
            ]
        }

        findings = audit.audit_accounts(payload, self.db, self.clues, audited_at="2026-12-12 13:45")
        by_key = {(r["Date"], r["Merchant"]): r for r in findings}

        self.assertEqual(by_key[("2026-12-02", "Ralphs")]["Status"], "OK (Offer)")
        self.assertEqual(by_key[("2026-12-02", "Ralphs")]["Missed Cash Back"], "$0.00")
        self.assertEqual(by_key[("2026-12-04", "Ralphs")]["Status"], "Wrong Card")
        self.assertEqual(by_key[("2026-12-04", "Ralphs")]["Recommended Card"], "AAA Daily Advantage")
        self.assertEqual(by_key[("2026-12-04", "Ralphs")]["Missed Cash Back"], "$0.54")

        self.assertEqual(by_key[("2026-12-04", "CVS")]["Status"], "Wrong Card")
        self.assertEqual(by_key[("2026-12-04", "CVS")]["Recommended Card"], "Chase Freedom Flex")
        self.assertEqual(by_key[("2026-12-04", "CVS")]["Missed Cash Back"], "$0.06")

        self.assertEqual(by_key[("2026-12-11", "Panda Express")]["Status"], "Backup OK")
        self.assertEqual(by_key[("2026-12-11", "Panda Express")]["Missed Cash Back"], "$0.26")
        self.assertEqual(by_key[("2026-12-10", "Xyzzy Local")]["Status"], "Review")

        batch = audit.build_gsheets_batch(findings)
        self.assertEqual(batch[0]["op"], "clear")
        self.assertEqual(batch[1]["op"], "write")
        self.assertEqual(batch[1]["data"][0], audit.AUDIT_HEADERS)
        self.assertEqual(len(batch[1]["data"]), 1 + len(findings))


if __name__ == "__main__":
    unittest.main(verbosity=2)
