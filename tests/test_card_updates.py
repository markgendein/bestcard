"""Offline unit tests for scripts/check_card_updates.py and card-updates workflows."""

import datetime
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_card_updates as cu  # noqa: E402


class _FakeSheetsClient:
    def __init__(self, ranges: dict[str, list[list[str]]]):
        self.ranges = ranges
        self.applied_batches: list[list[dict]] = []

    def read_range(self, spreadsheet_id: str, a1_range: str) -> list[list[str]]:
        return self.ranges.get(a1_range, [])

    def apply_batch(self, spreadsheet_id: str, ops: list[dict]) -> int:
        self.applied_batches.append(ops)
        return len(ops)


class TestCheckCardUpdates(unittest.TestCase):
    def _base_matrices(self):
        return {
            "Cards": [
                ["Card Name", "Issuer", "Bonus Categories & Multipliers", "Annual Fee"],
                ["Discover It", "Discover", "Q4 2026 old categories", "$0"],
                ["Chase Freedom Flex", "Chase", "Q4 2026 dining", "$0"],
            ],
            "Category_Rules": [
                ["Category", "#1 Best Card", "#1 Earn Rate"],
                ["Department Stores", "OnePay CashRewards Card", "3% through Jan 31, 2027"],
            ],
            "Merchant_Overrides": [
                ["Merchant Name", "Best Card", "Effective Rate"],
                ["Costco", "AAA Daily Advantage", "3%"],
            ],
        }

    def test_source_authority_verification_and_downgrade(self):
        auth, note = cu.classify_source_authority(
            ["https://www.discover.com/credit-cards/cash-back/cashback-calendar.html"],
            "Cards",
            "Discover It",
            readable_official_urls={"https://www.discover.com/credit-cards/cash-back/cashback-calendar.html"},
        )
        self.assertEqual(auth, "Official Issuer")
        self.assertIn("discover.com", note)

        # Third-party blog is downgraded to Non-Issuer with explicit warning note
        auth2, note2 = cu.classify_source_authority(
            ["https://www.doctorofcredit.com/q1-2027-categories/"],
            "Cards",
            "Discover It",
        )
        self.assertEqual(auth2, "Non-Issuer")
        self.assertIn("doctorofcredit.com", note2)
        self.assertIn("Not from official issuer", note2)

        # Mismatched issuer domain (e.g. chase.com cited for Discover It) is NOT Official Issuer
        auth3, _ = cu.classify_source_authority(
            ["https://www.chase.com/personal/credit-cards"],
            "Cards",
            "Discover It",
        )
        self.assertEqual(auth3, "Non-Issuer")

        # Redirect wrapper URL is downgraded to Non-Issuer
        auth4, _ = cu.classify_source_authority(
            ["https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc123"],
            "Cards",
            "Chase Freedom Flex",
        )
        self.assertEqual(auth4, "Non-Issuer")

    def test_dedupes_rejected_applied_pending_and_supersedes_replaced_pending(self):
        matrices = self._base_matrices()
        rejected_id = cu.make_update_id("Cards", "Discover It", "Annual Fee", "$95")
        old_pending_id = cu.make_update_id(
            "Cards", "Discover It", "Bonus Categories & Multipliers", "Q1 2027 draft"
        )
        existing_updates = [
            {
                "Update ID": rejected_id,
                "Target Tab": "Cards",
                "Target Key": "Discover It",
                "Field": "Annual Fee",
                "Proposed Value": "$95",
                "Status": "Rejected",
            },
            {
                "Update ID": old_pending_id,
                "Target Tab": "Cards",
                "Target Key": "Discover It",
                "Field": "Bonus Categories & Multipliers",
                "Proposed Value": "Q1 2027 draft",
                "Status": "Pending",
            },
        ]

        raw_proposals = [
            # Should be deduped (previously Rejected)
            {
                "target_tab": "Cards",
                "target_key": "Discover It",
                "field": "Annual Fee",
                "proposed_value": "$95",
                "source_urls": ["https://www.discover.com/"],
            },
            # Should be added AND supersede row 3 (old Pending for same slot)
            {
                "change_type": "Quarterly Category",
                "target_tab": "Cards",
                "target_key": "Discover It",
                "field": "Bonus Categories & Multipliers",
                "proposed_value": "Q1 2027: Grocery, Home Improvement, Dept Stores",
                "effective_window": "Q1 2027",
                "summary": "Official Q1 2027 calendar",
                "source_name": "Discover",
                "source_urls": ["https://www.discover.com/credit-cards/cash-back/cashback-calendar.html"],
            },
            # Invalid tab -> filtered
            {
                "target_tab": "Audit_Findings",
                "target_key": "CVS",
                "field": "Status",
                "proposed_value": "OK",
            },
            # Invalid field -> filtered
            {
                "target_tab": "Cards",
                "target_key": "Discover It",
                "field": "Nonexistent Column",
                "proposed_value": "abc",
            },
            # No-op diff -> filtered
            {
                "target_tab": "Cards",
                "target_key": "Discover It",
                "field": "Annual Fee",
                "proposed_value": "$0",
            },
        ]

        new_rows, superseded, stats = cu.validate_and_build_proposals(
            raw_proposals,
            matrices,
            existing_updates,
            detected_at="2027-01-01T15:00:00Z",
        )
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["deduped"], 1)
        self.assertEqual(stats["superseded"], 1)
        self.assertEqual(stats["invalid"], 3)
        self.assertEqual(stats["official"], 1)
        self.assertEqual(superseded, [3])
        self.assertEqual(len(new_rows), 1)
        self.assertEqual(len(new_rows[0]), len(cu.PROPOSED_UPDATE_HEADERS))
        self.assertEqual(new_rows[0][14], "Pending")

    def test_run_card_update_check_never_writes_to_live_tabs(self):
        matrices = self._base_matrices()
        fake = _FakeSheetsClient(
            {
                "Cards!A1:Z200": matrices["Cards"],
                "Category_Rules!A1:Z200": matrices["Category_Rules"],
                "Merchant_Overrides!A1:Z500": matrices["Merchant_Overrides"],
                "'Proposed_Updates'!A1:Q500": [cu.PROPOSED_UPDATE_HEADERS],
            }
        )
        summary = cu.run_card_update_check(
            fake,
            "FAKE_ID",
            "",
            today=datetime.date(2027, 1, 1),
            raw_proposals_override=[
                {
                    "change_type": "Quarterly Category",
                    "target_tab": "Category_Rules",
                    "target_key": "Department Stores",
                    "field": "#1 Best Card",
                    "proposed_value": "Discover It",
                    "effective_window": "Q1 2027",
                    "summary": "Q1 2027 5% Department Stores active",
                    "source_name": "Doctor of Credit",
                    "source_urls": ["https://www.doctorofcredit.com/q1-2027/"],
                }
            ],
        )
        self.assertEqual(summary["stats"]["added"], 1)
        self.assertEqual(summary["stats"]["non_issuer"], 1)
        self.assertEqual(len(fake.applied_batches), 1)
        for op in fake.applied_batches[0]:
            self.assertIn("Proposed_Updates", op["range"])

    def test_card_updates_workflow_template_matches_bestcard_sync(self):
        tpl = (ROOT / "scripts" / "github-actions-template" / "card-updates.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/check_card_updates.py", tpl)
        self.assertIn("GOOGLE_SERVICE_ACCOUNT_JSON", tpl)
        self.assertIn("GEMINI_API_KEY", tpl)
        sync_wf = ROOT.parent / "bestcard-sync" / ".github" / "workflows" / "card-updates.yml"
        if sync_wf.is_file():
            self.assertEqual(tpl, sync_wf.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
