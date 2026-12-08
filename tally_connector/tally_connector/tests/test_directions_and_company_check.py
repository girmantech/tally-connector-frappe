# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Each document moves one way only; nothing that names a Tally company is sent before Tally says the
company is loaded (a request naming a company Tally has not loaded hangs Tally); legacy settings are gone.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.doctype.tally_settings.tally_settings import FIXED_DIRECTIONS
from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync.outbox import process_sync_log
from tally_connector.tally_connector.tally_client import build_auth_headers_from_settings
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import isolate_from_workers
from tally_connector.tally_connector.xml_builder import build_payment_voucher_xml, make_remote_id

COMPANY = "POC Test Company"


class _HeldLock:
	def release(self):
		pass


class TestDirections(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)

	def save(self, rows):
		settings = frappe.get_single("Tally Settings")
		settings.enabled = 0
		settings.set("sync_rules", rows)
		settings.save(ignore_permissions=True)
		return {r.document: r.direction for r in settings.sync_rules}

	def test_every_document_gets_its_one_direction_whatever_is_asked(self):
		asked = [
			{
				"document": d,
				"direction": "Tally to ERPNext" if w == "ERPNext to Tally" else "ERPNext to Tally",
				"enabled": 1,
			}
			for d, w in FIXED_DIRECTIONS.items()
		]
		self.assertEqual(self.save(asked), FIXED_DIRECTIONS)

	def test_payments_come_from_tally_and_masters_and_invoices_go_to_it(self):
		got = self.save(
			[
				{"document": d, "enabled": 1}
				for d in ("Payment Entry (Pay)", "Payment Entry (Receive)", "Supplier", "Sales Invoice")
			]
		)
		self.assertEqual(
			got,
			{
				"Payment Entry (Pay)": "Tally to ERPNext",
				"Payment Entry (Receive)": "Tally to ERPNext",
				"Supplier": "ERPNext to Tally",
				"Sales Invoice": "ERPNext to Tally",
			},
		)

	def test_a_payment_rule_cannot_carry_a_voucher_type(self):
		with self.assertRaises(frappe.ValidationError):
			self.save(
				[{"document": "Payment Entry (Pay)", "enabled": 1, "tally_voucher_type": "Bank Payment"}]
			)

	def test_the_migrate_patch_puts_existing_rows_right(self):
		from tally_connector.patches.v1_0 import fix_sync_rule_directions

		self.save([{"document": "Payment Entry (Pay)", "enabled": 1}, {"document": "Supplier", "enabled": 1}])
		frappe.db.sql(
			"update `tabTally Sync Rule` set direction = 'ERPNext to Tally' where parent = 'Tally Settings' and document = 'Payment Entry (Pay)'"
		)
		frappe.db.sql(
			"update `tabTally Sync Rule` set direction = 'Tally to ERPNext' where parent = 'Tally Settings' and document = 'Supplier'"
		)
		fix_sync_rule_directions.execute()
		rows = dict(
			frappe.db.sql(
				"select document, direction from `tabTally Sync Rule` where parent = 'Tally Settings'"
			)
		)
		self.assertEqual(
			(rows["Payment Entry (Pay)"], rows["Supplier"]), ("Tally to ERPNext", "ERPNext to Tally")
		)


class TestCompanyCheckBeforeAPush(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		for p in (
			patch("tally_connector.tally_connector.tally_client.requests.post", self.tally),
			patch("frappe.db.commit"),
			patch("tally_connector.tally_connector.sync.outbox.set_source_fields"),
			patch("tally_connector.tally_connector.sync.outbox._acquire_push_lock", return_value=_HeldLock()),
			patch("frappe.sendmail"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(circuit.close_circuit)
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled, settings.tally_company, settings.tally_base_url = (
			1,
			COMPANY,
			"http://127.0.0.1:9000",
		)
		settings.save(ignore_permissions=True)
		name = f"ACC-PAY-CC-{frappe.generate_hash(length=6)}"
		self.log = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": name,
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"attempts": 0,
				"payload": "{}",
				"request_xml": build_payment_voucher_xml(
					company=COMPANY,
					date="2026-08-18",
					party_ledger="P",
					cash_ledger="Cash",
					amount=10,
					narration=name,
					remote_id=make_remote_id(COMPANY, name),
				),
			}
		).insert(ignore_permissions=True, ignore_links=True)

	def sent(self):
		return [r["body"] for r in self.tally.requests]

	def test_a_company_that_is_not_loaded_holds_the_row_and_nothing_naming_it_is_sent(self):
		self.tally.loaded_companies = ["Another Co"]
		result = process_sync_log(self.log.name, force=True)
		self.log.reload()
		self.assertFalse(result.ok)
		self.assertEqual((self.log.status, self.log.attempts), ("Pending", 0))
		self.assertIn("not loaded in Tally", self.log.error_message)
		self.assertEqual(len(self.sent()), 1)
		self.assertNotIn("SVCURRENTCOMPANY", self.sent()[0])
		self.assertFalse(circuit.is_open(), "Tally answered: not an outage")

	def test_no_answer_at_all_is_an_outage(self):
		self.tally.offline = True
		result = process_sync_log(self.log.name, force=True)
		self.log.reload()
		self.assertEqual((result.ok, self.log.status, self.log.attempts), (False, "Pending", 0))
		self.assertTrue(circuit.is_open())

	def test_a_loaded_company_is_pushed_as_before(self):
		result = process_sync_log(self.log.name, force=True)
		self.assertTrue(result.ok, result.error)
		self.assertNotIn("SVCURRENTCOMPANY", self.sent()[0], "the check comes first")
		self.assertTrue(any("Import Data" in body for body in self.sent()[1:]))


class TestCompanyCheckElsewhere(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		self.tally = FakeTally(company=COMPANY)
		self.tally.loaded_companies = ["Another Co"]
		p = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		p.start()
		self.addCleanup(p.stop)
		settings = frappe.get_single("Tally Settings")
		settings.enabled, settings.tally_company, settings.tally_base_url = (
			1,
			COMPANY,
			"http://127.0.0.1:9000",
		)
		settings.save(ignore_permissions=True)

	def test_discovery_stops_before_naming_the_company(self):
		from tally_connector.tally_connector.sync.discovery import run_discovery

		with self.assertRaises(frappe.ValidationError) as caught:
			run_discovery()
		self.assertIn("not loaded", str(caught.exception))
		self.assertEqual(len(self.tally.requests), 1)
		self.assertNotIn("SVCURRENTCOMPANY", self.tally.requests[0]["body"])

	def test_the_balance_report_says_so(self):
		from tally_connector.tally_connector.sync import balance_compare as BC

		with patch.object(BC, "tally_company_for", lambda c: COMPANY):
			with self.assertRaises(BC.TallyUnavailable) as caught:
				BC.compare("_Test Company", "2026-03-31", ["Supplier"])
		self.assertIn("not loaded", str(caught.exception))


class TestLegacySettingsAreGone(IntegrationTestCase):
	def test_the_fields_are_gone(self):
		meta = frappe.get_meta("Tally Settings")
		for field in (
			"connection_mode",
			"host",
			"port",
			"tunnel_auth_header_name_2",
			"tunnel_auth_header_value_2",
		):
			self.assertFalse(meta.has_field(field), field)

	def test_one_custom_header_is_sent(self):
		settings = frappe._dict(
			auth_type="Custom Header", tunnel_auth_header_name="X-Key", tunnel_auth_header_name_2="X-Old"
		)
		with patch("tally_connector.tally_connector.tally_client._get_password_field", lambda s, f: "secret"):
			self.assertEqual(build_auth_headers_from_settings(settings), {"X-Key": "secret"})
