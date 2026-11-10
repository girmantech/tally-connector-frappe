# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""B3: the Tally voucher type comes from the Sync Rule, and a voucher is cancelled under the type it was posted with."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe

from tally_connector.tally_connector.sync import payment_entry as PE, purchase_invoice as PI
from tally_connector.tally_connector.tests.test_document_lifecycle import (
	PAYLOAD,
	LifecycleCase,
	payment_golden,
	read,
)


class TypeCase(LifecycleCase):
	rule = ""

	def type_rule(self, voucher_type="", document=None):
		from tally_connector.tally_connector.tests.helpers import configure_settings

		return configure_settings(
			tally_company="POC Test Company",
			erpnext_company="",
			sync_rules=[
				{
					"document": document or self.rule,
					"direction": "ERPNext to Tally",
					"enabled": 1,
					"tally_voucher_type": voucher_type,
				}
			],
		)


class TestPurchase(TypeCase):
	source_doctype = "Purchase Invoice"
	rule = "Purchase Invoice"

	def sync(self):
		self.doc()
		payload = json.loads(read("real_TSL-00047.payload.json"))
		with patch.object(PI, "build_purchase_invoice_payload", return_value=payload):
			return PI.sync_purchase_invoice(self.name, trigger="auto")

	def test_empty_means_the_standard_type_and_the_same_bytes(self):
		self.type_rule("")
		self.sync()
		row = self.log_row()
		self.assertEqual(row.request_xml, read("real_TSL-00047.xml"))
		self.assertEqual(json.loads(row.payload)["voucher_type"], "Purchase")

	def test_the_rules_type_changes_exactly_the_two_places_that_name_it(self):
		self.type_rule("Purchase GST")
		self.sync()
		row = self.log_row()
		expected = (
			read("real_TSL-00047.xml")
			.replace('VCHTYPE="Purchase"', 'VCHTYPE="Purchase GST"')
			.replace("<VOUCHERTYPENAME>Purchase<", "<VOUCHERTYPENAME>Purchase GST<")
		)
		self.assertEqual(row.request_xml, expected)
		self.assertEqual(json.loads(row.payload)["voucher_type"], "Purchase GST")

	def test_spaces_are_trimmed_and_special_characters_escaped(self):
		self.type_rule("  Purchase & GST ")
		self.sync()
		self.assertIn('VCHTYPE="Purchase &amp; GST"', self.log_row().request_xml)

	def test_a_stored_payload_renders_its_own_type(self):
		payload = {**json.loads(read("real_TSL-00047.payload.json")), "voucher_type": "Purchase GST"}
		self.assertEqual(PI.purchase_voucher_from_payload(payload).voucher_type, "Purchase GST")
		del payload["voucher_type"]
		self.assertEqual(PI.purchase_voucher_from_payload(payload).voucher_type, "Purchase")

	def test_cancel_uses_the_type_it_was_posted_with_even_if_the_rule_changed(self):
		self.type_rule("Purchase GST")
		self.sync()
		frappe.db.set_value("Tally Sync Log", self.log_row().name, {"status": "Synced", "tally_masterid": "65"})
		self.type_rule("Purchase Other")
		PI.cancel_purchase_invoice(self.name)
		self.assertIn('VCHTYPE="Purchase GST" ACTION="Cancel"', self.log_row().request_xml)

	def test_a_row_from_before_this_step_cancels_as_the_standard_type(self):
		self.type_rule("Purchase GST")
		self.synced_row("65")
		PI.cancel_purchase_invoice(self.name)
		self.assertIn('VCHTYPE="Purchase" ACTION="Cancel"', self.log_row().request_xml)


class TestPayment(TypeCase):
	source_doctype = "Payment Entry"
	rule = "Payment Entry (Pay)"

	def sync(self):
		self.doc(amended_from="", payment_type="Pay")
		with patch.object(PE, "build_payment_payload", return_value=PAYLOAD):
			return PE.sync_payment_entry(self.name, trigger="auto")

	def test_empty_means_the_standard_type_and_the_same_bytes(self):
		self.type_rule("")
		self.sync()
		self.assertEqual(self.log_row().request_xml, payment_golden())

	def test_the_rule_for_the_documents_payment_type_is_used(self):
		self.type_rule("Bank Payment")
		self.sync()
		expected = (
			payment_golden()
			.replace('VCHTYPE="Payment"', 'VCHTYPE="Bank Payment"')
			.replace("<VOUCHERTYPENAME>Payment<", "<VOUCHERTYPENAME>Bank Payment<")
		)
		self.assertEqual(self.log_row().request_xml, expected)

	def test_no_rule_for_this_document_falls_back_to_the_standard_type(self):
		self.type_rule("Purchase GST", document="Purchase Invoice")
		self.sync()
		self.assertEqual(self.log_row().request_xml, payment_golden())


class TestValidation(TypeCase):
	source_doctype = "Purchase Invoice"

	def test_a_master_cannot_have_a_voucher_type(self):
		with self.assertRaises(frappe.ValidationError):
			self.type_rule("Purchase GST", document="Supplier")

	def test_an_inbound_rule_cannot_have_a_voucher_type(self):
		from tally_connector.tally_connector.tests.helpers import configure_settings

		with self.assertRaises(frappe.ValidationError):
			configure_settings(
				sync_rules=[
					{
						"document": "Payment Entry (Pay)",
						"direction": "Tally to ERPNext",
						"enabled": 1,
						"tally_voucher_type": "Bank Payment",
					}
				]
			)

	def test_spaces_alone_are_not_a_type(self):
		self.type_rule("   ", document="Supplier")


if __name__ == "__main__":
	import unittest

	unittest.main()
