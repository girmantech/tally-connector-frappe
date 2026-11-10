# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Regression tests for cancel handling (docs/PHASE_0A_IMPLEMENTATION.md item 5).

The defect: cancelling a synced Payment Entry only wrote a note, so the voucher stayed
live in Tally forever. Combined with amend -- which produces a new document name and so a
new REMOTEID -- an amended payment was counted twice: the original still live, plus the
amendment as a second voucher.

Cancel identity is MASTERID (the LASTVCHID stored as tally_guid), matching the proven
shape in tally_erpnext. REMOTEID alone is unproven for cancel.
"""

import unittest
from unittest.mock import patch

from tally_connector.tally_connector.tally_client import TallyClient
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.xml_builder import (
	build_payment_voucher_xml,
	build_voucher_cancel_xml,
	make_remote_id,
)

COMPANY = "Test Co"


class TestCancelEnvelope(unittest.TestCase):
	def test_cancel_xml_uses_masterid(self):
		xml = build_voucher_cancel_xml(
			company=COMPANY,
			master_id="42",
			remote_id="ERPNEXT-Test-Co-ACC-PAY-0001",
		)
		self.assertIn('ACTION="Cancel"', xml)
		self.assertIn("<MASTERID>42</MASTERID>", xml)
		self.assertIn('REMOTEID="ERPNEXT-Test-Co-ACC-PAY-0001"', xml)
		self.assertIn("<ISCANCELLED>Yes</ISCANCELLED>", xml)
		self.assertIn("<VOUCHERTYPENAME>Payment</VOUCHERTYPENAME>", xml)
		self.assertIn(f"<SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>", xml)

	def test_cancel_requires_master_id(self):
		with self.assertRaises(ValueError):
			build_voucher_cancel_xml(company=COMPANY, master_id="")

	def test_cancel_works_without_remote_id(self):
		xml = build_voucher_cancel_xml(company=COMPANY, master_id="7")
		self.assertIn("<MASTERID>7</MASTERID>", xml)
		self.assertNotIn("REMOTEID=", xml)

	def test_cancel_honours_voucher_type(self):
		xml = build_voucher_cancel_xml(
			company=COMPANY,
			master_id="9",
			voucher_type="Journal",
		)
		self.assertIn('VCHTYPE="Journal"', xml)
		self.assertIn("<VOUCHERTYPENAME>Journal</VOUCHERTYPENAME>", xml)


class TestCancelAgainstTally(unittest.TestCase):
	def setUp(self):
		self.tally = FakeTally(company=COMPANY)
		self.client = TallyClient(base_url="https://acme.ngrok-free.app", timeout=10)
		patcher = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		patcher.start()
		self.addCleanup(patcher.stop)

	def _post_payment(self, pe_name: str, amount: float = 1000):
		remote_id = make_remote_id(COMPANY, pe_name)
		result = self.client.post_xml(
			build_payment_voucher_xml(
				company=COMPANY,
				date="2026-08-18",
				party_ledger="Acme Supplies",
				cash_ledger="Cash",
				amount=amount,
				narration=f"ERPNext Payment Entry {pe_name}",
				remote_id=remote_id,
			)
		)
		return remote_id, result

	def _cancel(self, master_id: str, remote_id: str = ""):
		return self.client.post_xml(
			build_voucher_cancel_xml(
				company=COMPANY,
				master_id=master_id,
				remote_id=remote_id,
			)
		)

	def test_cancel_voids_the_voucher_in_tally(self):
		remote_id, created = self._post_payment("ACC-PAY-0001")
		self.assertTrue(created.ok, created.error)
		self.assertFalse(self.tally.vouchers[remote_id]["cancelled"])

		result = self._cancel(created.guid, remote_id=remote_id)

		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.guid, created.guid, "cancel must target the same voucher")
		self.assertTrue(self.tally.vouchers[remote_id]["cancelled"])

	def test_cancel_by_masterid_alone_is_refused(self):
		# Live, POC Test Company, 2026-11-01: Tally finds the voucher by the REMOTEID it was
		# posted with. A MASTERID alone fails with "The date 0-0-0 is Out of Range!" and cancels nothing.
		remote_id, created = self._post_payment("ACC-PAY-0001")
		result = self._cancel(created.guid)
		self.assertFalse(result.ok)
		self.assertIn("out of range", result.error.lower())
		self.assertFalse(self.tally.vouchers[remote_id]["cancelled"])

	def test_cancel_keeps_the_voucher_rather_than_deleting_it(self):
		"""Tally keeps a cancelled voucher; the audit trail survives on both sides."""
		remote_id, created = self._post_payment("ACC-PAY-0001")
		self._cancel(created.guid, remote_id=remote_id)
		self.assertEqual(self.tally.voucher_count(include_cancelled=True), 1)
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 0)

	def test_cancel_of_unknown_voucher_fails_rather_than_silently_passing(self):
		result = self._cancel("99999", remote_id="ERPNEXT-Test-Co-NOPE")
		self.assertFalse(result.ok)
		self.assertIn("out of range", result.error.lower())

	def test_amend_lifecycle_leaves_exactly_one_live_voucher(self):
		"""
		The double-count regression.

		ERPNext amend cancels ACC-PAY-0001 and submits ACC-PAY-0001-1. Previously both
		vouchers ended up live in Tally. Now the original is cancelled, so Tally holds two
		vouchers of which exactly one is live -- mirroring ERPNext.
		"""
		original_id, original = self._post_payment("ACC-PAY-0001", amount=1000)
		self._cancel(original.guid, remote_id=original_id)
		amended_id, amended = self._post_payment("ACC-PAY-0001-1", amount=1500)

		self.assertTrue(amended.ok, amended.error)
		self.assertNotEqual(amended_id, original_id)
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 1)
		self.assertTrue(self.tally.vouchers[original_id]["cancelled"])
		self.assertFalse(self.tally.vouchers[amended_id]["cancelled"])

	def test_retrying_a_cancel_is_idempotent(self):
		"""At-least-once job delivery means the cancel can arrive twice."""
		remote_id, created = self._post_payment("ACC-PAY-0001")
		first = self._cancel(created.guid, remote_id=remote_id)
		second = self._cancel(created.guid, remote_id=remote_id)

		self.assertTrue(second.ok, second.error)
		self.assertEqual(second.guid, first.guid)
		self.assertEqual(self.tally.voucher_count(include_cancelled=True), 1)


class TestRemoteIdStability(unittest.TestCase):
	def test_remote_id_is_stable_for_the_same_document(self):
		self.assertEqual(
			make_remote_id(COMPANY, "ACC-PAY-0001"),
			make_remote_id(COMPANY, "ACC-PAY-0001"),
		)

	def test_amended_document_gets_its_own_identity(self):
		"""
		Deliberate: the amendment is a separate voucher, and the original is cancelled.

		Keying both on the original document instead would make cancel and re-create two
		operations on one voucher, so an out-of-order retry could leave the live amendment
		cancelled. Separate identities make the two pushes independent.
		"""
		self.assertNotEqual(
			make_remote_id(COMPANY, "ACC-PAY-0001"),
			make_remote_id(COMPANY, "ACC-PAY-0001-1"),
		)


class _FakeMeta:
	def has_field(self, name):
		return name in {"tally_sync_status", "tally_guid", "tally_last_error"}


class _FakePE:
	def __init__(self, *, amended_from="", status="Synced", guid="19"):
		self.amended_from = amended_from
		self.tally_sync_status = status
		self.tally_guid = guid
		self.tally_last_error = "old"
		self.meta = _FakeMeta()
		self.doctype = "Payment Entry"
		self.name = "ACC-PAY-0001-1"
		self._new = True

	def get(self, field):
		return getattr(self, field, None)

	def set(self, field, value):
		setattr(self, field, value)

	def is_new(self):
		return self._new


class TestAmendCopiesIdentity(unittest.TestCase):
	def test_strip_clears_fields_copied_from_cancelled_original(self):
		from tally_connector.tally_connector.sync.outbox import strip_copied_tally_identity

		doc = _FakePE(amended_from="ACC-PAY-0001")
		self.assertTrue(strip_copied_tally_identity(doc))
		self.assertEqual(doc.tally_sync_status, "")
		self.assertEqual(doc.tally_guid, "")
		self.assertEqual(doc.tally_last_error, "")

	def test_strip_does_nothing_when_not_an_amendment(self):
		from tally_connector.tally_connector.sync.outbox import strip_copied_tally_identity

		doc = _FakePE(amended_from="")
		self.assertFalse(strip_copied_tally_identity(doc))
		self.assertEqual(doc.tally_guid, "19")


if __name__ == "__main__":
	unittest.main()
