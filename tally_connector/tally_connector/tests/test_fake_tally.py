# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Tests for the Tally double itself.

The double is only useful if it reproduces the behaviours the connector depends on, so
those behaviours are asserted here rather than assumed by the tests that use it.
"""

import unittest
from unittest.mock import patch

from tally_connector.tally_connector.tally_client import ERROR_PERMANENT, ERROR_TRANSIENT, TallyClient
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.xml_builder import (
	build_ledger_alter_xml,
	build_ledger_create_xml,
	build_payment_voucher_xml,
)

COMPANY = "Test Co"


def make_payment(remote_id: str = "ERPNEXT-Test-Co-ACC-PAY-0001", amount: float = 1000) -> str:
	return build_payment_voucher_xml(
		company=COMPANY,
		date="2026-08-18",
		party_ledger="Acme Supplies",
		cash_ledger="Cash",
		amount=amount,
		narration="ERPNext Payment Entry ACC-PAY-0001",
		remote_id=remote_id,
	)


class FakeTallyTestCase(unittest.TestCase):
	def setUp(self):
		self.tally = FakeTally(company=COMPANY)
		self.client = TallyClient(base_url="https://acme.ngrok-free.app", timeout=10)
		patcher = patch(
			"tally_connector.tally_connector.tally_client.requests.post",
			self.tally,
		)
		patcher.start()
		self.addCleanup(patcher.stop)


class TestVoucherImport(FakeTallyTestCase):
	def test_first_post_creates_and_returns_lastvchid(self):
		result = self.client.post_xml(make_payment())
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.created, 1)
		self.assertEqual(result.altered, 0)
		self.assertTrue(result.guid)
		self.assertEqual(self.tally.voucher_count(), 1)

	def test_remount_alters_and_does_not_duplicate(self):
		"""The idempotency law the outbox relies on: same REMOTEID must not duplicate."""
		first = self.client.post_xml(make_payment())
		second = self.client.post_xml(make_payment())

		self.assertTrue(second.ok, second.error)
		self.assertEqual(second.created, 0)
		self.assertEqual(second.altered, 1)
		self.assertEqual(second.guid, first.guid)
		self.assertEqual(self.tally.voucher_count(), 1)

	def test_different_remote_id_creates_a_second_voucher(self):
		self.client.post_xml(make_payment(remote_id="ERPNEXT-Test-Co-ACC-PAY-0001"))
		self.client.post_xml(make_payment(remote_id="ERPNEXT-Test-Co-ACC-PAY-0002"))
		self.assertEqual(self.tally.voucher_count(), 2)

	def test_wrong_company_is_rejected(self):
		xml = build_payment_voucher_xml(
			company="Some Other Co",
			date="2026-08-18",
			party_ledger="Acme Supplies",
			cash_ledger="Cash",
			amount=500,
			narration="x",
			remote_id="ERPNEXT-Other-1",
		)
		result = self.client.post_xml(xml)
		self.assertFalse(result.ok)
		self.assertIn("not open in Tally", result.error)

	def test_strict_ledgers_produces_lineerror_not_transport_error(self):
		self.tally.strict_ledgers = True
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)
		self.assertIn("Could not find Ledger", result.error)

	def test_strict_ledgers_passes_once_seeded(self):
		self.tally.strict_ledgers = True
		self.tally.seed_ledger("Acme Supplies", parent="Sundry Creditors")
		self.tally.seed_ledger("Cash", parent="Cash-in-Hand")
		result = self.client.post_xml(make_payment())
		self.assertTrue(result.ok, result.error)


class TestMasterImport(FakeTallyTestCase):
	def test_ledger_create_returns_lastmasterid(self):
		xml = build_ledger_create_xml(
			company=COMPANY,
			ledger_name="Acme Supplies",
			parent="Sundry Creditors",
			remote_id="ERPNEXT-LEDGER-Test-Co-Supplier-SUP-0001",
		)
		result = self.client.post_xml(xml)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.created, 1)
		self.assertTrue(result.guid)

	def test_repeat_create_alters_existing_ledger_and_reparents_it(self):
		"""
		Documents the hazard, so a future fix has something to assert against.

		Tally matches masters on NAME, so a blind repeat "Create" carrying PARENT moves an
		existing ledger to a different group. Phase 1 must stop sending PARENT for ledgers
		the connector did not create.
		"""
		self.tally.seed_ledger("Acme Supplies", parent="Creditors - Imports")

		xml = build_ledger_create_xml(
			company=COMPANY,
			ledger_name="Acme Supplies",
			parent="Sundry Creditors",
		)
		result = self.client.post_xml(xml)

		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.altered, 1)
		self.assertEqual(self.tally.ledgers["Acme Supplies"]["parent"], "Sundry Creditors")

	def test_alter_without_name_attribute_creates_a_second_ledger(self):
		"""Tally looks up masters by NAME. Alter whose NAME child is new, with no NAME
		attribute pointing at the existing ledger, creates rather than renames."""
		self.tally.seed_ledger("ABC Traders", parent="Sundry Creditors")
		xml = f"""<ENVELOPE>
	<HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>
	<BODY><IMPORTDATA>
		<REQUESTDESC>
			<REPORTNAME>All Masters</REPORTNAME>
			<STATICVARIABLES><SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY></STATICVARIABLES>
		</REQUESTDESC>
		<REQUESTDATA>
			<TALLYMESSAGE>
				<LEDGER Action="Alter">
					<NAME>ABC Traders Pvt. Ltd.</NAME>
					<PARENT>Sundry Creditors</PARENT>
					<OLDNAME>ABC Traders</OLDNAME>
				</LEDGER>
			</TALLYMESSAGE>
		</REQUESTDATA>
	</IMPORTDATA></BODY>
</ENVELOPE>"""
		result = self.client.post_xml(xml)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.created, 1)
		self.assertIn("ABC Traders", self.tally.ledgers)
		self.assertIn("ABC Traders Pvt. Ltd.", self.tally.ledgers)

	def test_alter_with_name_attribute_renames_the_ledger(self):
		self.tally.seed_ledger("ABC Traders", parent="Sundry Creditors")
		xml = build_ledger_alter_xml(
			company=COMPANY,
			ledger_name="ABC Traders Pvt. Ltd.",
			parent="Sundry Creditors",
			old_name="ABC Traders",
		)
		result = self.client.post_xml(xml)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.altered, 1)
		self.assertNotIn("ABC Traders", self.tally.ledgers)
		self.assertIn("ABC Traders Pvt. Ltd.", self.tally.ledgers)


class TestFailureInjection(FakeTallyTestCase):
	def test_tunnel_offline_is_transient(self):
		self.tally.offline = True
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)
		self.assertEqual(result.http_status, 404)

	def test_timeout_is_transient(self):
		self.tally.raise_timeout = True
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)

	def test_connection_refused_is_transient(self):
		self.tally.raise_connection_error = True
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)

	def test_502_is_transient(self):
		self.tally.force_status = 502
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)

	def test_401_is_auth(self):
		self.tally.force_status = 401
		result = self.client.post_xml(make_payment())
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, "auth")


class TestConnectionProbe(FakeTallyTestCase):
	def test_test_connection_reports_open_company(self):
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.company, COMPANY)

	def test_test_connection_flags_wrong_open_company(self):
		result = self.client.test_connection(expected_company="Another Co")
		self.assertFalse(result.ok)
		self.assertIn("Another Co", result.error)
		# Fails because a *different* company is loaded -- not because none answered.
		self.assertIn(f"Loaded companies: {COMPANY}", result.error)


class TestCollectionExport(FakeTallyTestCase):
	def test_ledger_collection_returns_seeded_ledgers(self):
		self.tally.seed_ledger(
			"Acme Supplies",
			parent="Creditors - Imports",
			gstin="27AABCU9603R1ZM",
			is_billwise=True,
			aliases=["Acme"],
		)
		from tally_connector.tally_connector.xml_builder import build_ledgers_collection_xml
		from tally_connector.tally_connector.xml_reader import parse_ledgers

		result = self.client.post_xml(build_ledgers_collection_xml(COMPANY))
		self.assertTrue(result.ok, result.error)
		rows = parse_ledgers(result.raw)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].name, "Acme Supplies")
		self.assertEqual(rows[0].parent, "Creditors - Imports")
		self.assertTrue(rows[0].is_billwise)
		self.assertEqual(rows[0].gstin, "27AABCU9603R1ZM")
		self.assertIn("Acme", rows[0].aliases)

	def test_group_collection_returns_seeded_groups(self):
		self.tally.seed_group("Sundry Creditors", parent="Current Liabilities")
		from tally_connector.tally_connector.xml_builder import build_groups_collection_xml
		from tally_connector.tally_connector.xml_reader import parse_groups

		result = self.client.post_xml(build_groups_collection_xml(COMPANY))
		self.assertTrue(result.ok, result.error)
		rows = parse_groups(result.raw)
		self.assertTrue(any(r.name == "Sundry Creditors" for r in rows))

	def test_company_info_export_still_works(self):
		from tally_connector.tally_connector.xml_builder import build_current_company_xml

		result = self.client.post_xml(build_current_company_xml())
		self.assertTrue(result.ok, result.error)
		self.assertIn("CompanyInfo", self.tally.requests[-1]["body"])


if __name__ == "__main__":
	unittest.main()
