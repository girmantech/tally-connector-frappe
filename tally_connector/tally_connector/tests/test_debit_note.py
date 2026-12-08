# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
F1: a return Purchase Invoice becomes a Tally Debit Note.

The shape was posted to POC through this renderer (MASTERID 117):
fixtures/debit_note holds that request and Tally's export of it.
"""

import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import documents, mapping, stock_masters
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.voucher_model import (
	AGAINST_REF,
	NEW_REF,
	BatchAllocation,
	BillAllocation,
	InventoryLine,
	LedgerLine,
	TallyVoucher,
)
from tally_connector.tally_connector.voucher_renderer import render_import

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "debit_note")


def fixture(name):
	with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
		return f.read()


def lines(xml, tag):
	"""(name, ISDEEMEDPOSITIVE, AMOUNT) of each direct line with this tag, read with a regex, not our parser."""
	out = []
	for block in re.findall(rf"<{re.escape(tag)}>(.*?)</{re.escape(tag)}>", xml, re.S):
		name = re.findall(r"<(?:LEDGERNAME|STOCKITEMNAME)>([^<]*)<", block)
		flag = re.findall(r"<ISDEEMEDPOSITIVE>(\w+)<", block)
		amount = re.findall(r"<AMOUNT>([^<]*)<", block)
		out.append((name[0], flag[0], amount[0]))
	return out


PROBE_DN = TallyVoucher(
	voucher_type="Debit Note",
	date="2026-11-02",
	narration="SPIKE-F1-DE85 debit note",
	party_ledger="Abc Supplier",
	remote_id="ERPNEXT-SPIKE-F1-DE85-DN",
	reference="SPIKE-F1-DE85-DN",
	outward=True,
	inventory_lines=(
		InventoryLine(
			"SPIKE Batch Item",
			2,
			"Nos",
			100,
			-200.0,
			"SPIKE Purchase",
			"Main Location",
			(
				BatchAllocation("SPIKE-F1-DE85-A", 1, -100.0, "2026-01-01", "2028-01-31"),
				BatchAllocation("SPIKE-F1-DE85-B", 1, -100.0, "2026-02-01", "2028-02-29"),
			),
		),
	),
	ledger_lines=(
		LedgerLine("Abc Supplier", 235.6, True, (BillAllocation("SPIKE-F1-DE85-BILL", 235.6, AGAINST_REF),)),
		LedgerLine("Input IGST", -36.0),
		LedgerLine("Rounded Off", 0.4),
	),
)


class TestRender(IntegrationTestCase):
	def test_renderer_still_writes_what_was_posted(self):
		self.assertEqual(render_import(PROBE_DN, "POC Test Company"), fixture("dn_request.xml"))

	def test_tally_stored_every_line_as_sent(self):
		sent = render_import(PROBE_DN, "POC Test Company")
		stored = fixture("dn_export.xml")
		self.assertEqual(
			sorted(lines(sent, "LEDGERENTRIES.LIST")),
			sorted(lines(stored, "LEDGERENTRIES.LIST")),
		)
		self.assertEqual(
			lines(sent, "ACCOUNTINGALLOCATIONS.LIST"), lines(stored, "ACCOUNTINGALLOCATIONS.LIST")
		)

	def test_outward_flags(self):
		sent = render_import(PROBE_DN, "C")
		self.assertEqual(
			lines(sent, "LEDGERENTRIES.LIST"),
			[
				("Abc Supplier", "Yes", "-235.60"),
				("Input IGST", "No", "36.00"),
				("Rounded Off", "No", "-0.40"),
			],
		)
		self.assertIn(
			"<STOCKITEMNAME>SPIKE Batch Item</STOCKITEMNAME>\n\t\t\t\t\t\t\t<ISDEEMEDPOSITIVE>No<", sent
		)
		self.assertIn("<BILLTYPE>Agst Ref</BILLTYPE>", sent)
		self.assertIn("<RATE>100/Nos</RATE>", sent)  # positive, though the amount is a credit

	def test_stock_going_out_sends_no_batch_dates(self):
		sent = render_import(PROBE_DN, "C")
		self.assertNotIn("<MFDON>", sent)
		self.assertNotIn("<EXPIRYPERIOD>", sent)
		self.assertIn("<BATCHNAME>SPIKE-F1-DE85-A</BATCHNAME>", sent)
		inward = render_import(TallyVoucher(**{**PROBE_DN.__dict__, "outward": False}), "C")
		self.assertIn("<MFDON>20260101</MFDON>", inward)


def row(name, code, qty, net, **extra):
	data = dict(
		name=name,
		idx=1,
		item_code=code,
		stock_qty=qty,
		base_net_amount=net,
		warehouse="W",
		expense_account="Stock",
		landed_cost_voucher_amount=0,
	)
	data.update(extra)
	return frappe._dict(data)


def tax(amount, account="Tax"):
	return frappe._dict(
		category="Total",
		account_head=account,
		base_tax_amount_after_discount_amount=amount,
		add_deduct_tax="Add",
	)


class PayloadCase(IntegrationTestCase):
	original_log = ("LOG-ORIG", "Synced", '{"bill_ref": "SUP-BILL-7"}')

	def build(self, rows=None, taxes=None, total=-236.0, is_return=1, update_stock=1, stock=1, **extra):
		rows = rows if rows is not None else [row("R1", "A", -2.0, -200.0)]
		taxes = taxes if taxes is not None else (tax(-36.0),)
		# A SimpleNamespace, because dict.items would hide the field of that name.
		pi = SimpleNamespace(
			name="PI-RET-1",
			docstatus=1,
			is_return=is_return,
			is_paid=0,
			company="X",
			items=rows,
			taxes=list(taxes),
			update_stock=update_stock,
			supplier="S",
			base_rounded_total=total,
			base_grand_total=total,
			**{
				"currency": "INR",
				"remarks": "",
				"bill_no": "",
				"bill_date": None,
				"posting_date": "2026-11-02",
				"return_against": "PI-1",
				**extra,
			},
		)
		pi.get = lambda field, default=None: getattr(pi, field, default)
		real_cached, real_value = frappe.get_cached_value, frappe.db.get_value
		log, status, stored = self.original_log

		def cached(doctype, name, field=None, *a, **k):
			if doctype == "Company":
				return {
					"default_currency": "INR",
					"enable_perpetual_inventory": 0,
					"round_off_account": "RO",
				}.get(field)
			if doctype == "Item":
				return stock if field == "is_stock_item" else 0
			return real_cached(doctype, name, field, *a, **k)

		def value(doctype, *a, **k):
			if doctype == "Tally Sync Log":
				return (status, stored)
			return real_value(doctype, *a, **k)

		refs = {"Stock": "Purchase", "Tax": "Input IGST", "RO": "Rounded Off"}
		with (
			patch("frappe.get_cached_value", side_effect=cached),
			patch("frappe.db.get_value", side_effect=value),
			patch.object(PI, "find_log", side_effect=lambda doctype, name: log) as find,
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch.object(
				mapping,
				"resolve_mapped_ledgers",
				side_effect=lambda items, tally_company=None: {r: refs[r[1]] for r in items},
			),
			patch.object(mapping, "assert_gst_ledgers"),
			patch.object(mapping, "resolve_godown", return_value=""),
			patch.object(PI, "_assert_purchase_ledgers"),
			patch.object(PI, "_queue_missing_masters", return_value=["LOG-ITEM"]),
			patch.object(PI, "_row_batches", return_value=[]),
			patch.object(stock_masters, "resolve_stock_item", side_effect=lambda code: (code, "Nos")),
			patch(
				"tally_connector.tally_connector.sync.masters.resolve_party_ledger_name", return_value="Party"
			),
		):
			payload = PI.build_purchase_invoice_payload(pi, frappe._dict(tally_company="T"))
		self.find = find
		return payload


class TestPayload(PayloadCase):
	def test_return_against_a_synced_bill(self):
		payload = self.build()
		self.assertEqual(payload["party_amount"], -236.0)
		self.assertEqual(
			(payload["bill_ref"], payload["bill_type"], payload["is_return"]), ("SUP-BILL-7", AGAINST_REF, 1)
		)
		line = payload["inventory_lines"][0]
		self.assertEqual((line["qty"], line["rate"], line["amount"]), (2.0, 100.0, -200.0))
		self.assertEqual(payload["ledger_lines"], [{"ledger": "Input IGST", "amount": -36.0}])
		self.assertEqual(payload["depends_on_logs"], ["LOG-ITEM"])
		self.find.assert_called_once_with("Purchase Invoice", "PI-1")

	def test_the_voucher_it_becomes(self):
		voucher = PI.purchase_voucher_from_payload({**self.build(), "voucher_type": "Debit Note"})
		self.assertTrue(voucher.outward)
		party = voucher.ledger_lines[0]
		self.assertEqual(
			(party.amount, party.bills), (236.0, (BillAllocation("SUP-BILL-7", 236.0, AGAINST_REF),))
		)
		self.assertEqual(voucher.inventory_lines[0].amount, -200.0)
		total = sum(l.amount for l in voucher.ledger_lines) + sum(l.amount for l in voucher.inventory_lines)
		self.assertAlmostEqual(total, 0.0)

	def test_waits_for_an_original_not_yet_synced(self):
		self.original_log = ("LOG-ORIG", "Pending", '{"bill_ref": "SUP-BILL-7"}')
		self.assertEqual(self.build()["depends_on_logs"], ["LOG-ORIG", "LOG-ITEM"])

	def test_refused_when_the_original_never_went_to_tally(self):
		self.original_log = ("", None, None)
		with self.assertRaisesRegex(MappingError, "PI-1 is not in Tally"):
			self.build()

	def test_standalone_debit_note_opens_its_own_bill(self):
		payload = self.build(return_against=None, bill_no="DN-9")
		self.assertEqual((payload["bill_ref"], payload["bill_type"]), ("DN-9", NEW_REF))
		self.find.assert_not_called()

	def test_a_debit_note_that_keeps_its_own_outstanding_opens_its_own_bill(self):
		# ERPNext leaves the invoice's outstanding alone, so Tally's bill must not fall either. The
		# supplier's bill number is copied from the invoice, so the bill is the Debit Note's own name.
		payload = self.build(update_outstanding_for_self=1, bill_no="SUP-BILL-7")
		self.assertEqual(
			(payload["bill_ref"], payload["bill_type"], payload["is_return"]), ("PI-RET-1", NEW_REF, 1)
		)
		self.assertEqual(payload["depends_on_logs"], ["LOG-ITEM"])
		self.find.assert_not_called()
		party = PI.purchase_voucher_from_payload({**payload, "voucher_type": "Debit Note"}).ledger_lines[0]
		self.assertEqual(party.bills, (BillAllocation("PI-RET-1", 236.0, NEW_REF),))

	def test_stock_return_without_update_stock_refused(self):
		with self.assertRaisesRegex(MappingError, "Update Stock on"):
			self.build(update_stock=0)

	def test_service_only_return_without_update_stock_goes(self):
		payload = self.build(update_stock=0, stock=0)
		self.assertEqual(payload["inventory_lines"], [])
		self.assertEqual(
			{l["ledger"]: l["amount"] for l in payload["ledger_lines"]},
			{"Purchase": -200.0, "Input IGST": -36.0},
		)

	def test_return_with_a_positive_total_refused(self):
		with self.assertRaisesRegex(MappingError, "below zero"):
			self.build(total=236.0)

	def test_a_debit_note_carries_its_number(self):
		# a client's Debit Note type numbers by hand; Tally refuses a voucher with no number (EXCEPTIONS 1).
		from tally_connector.tally_connector.voucher_renderer import render_import

		payload = self.build()
		self.assertEqual(payload["voucher_number"], "PI-RET-1")
		voucher = PI.purchase_voucher_from_payload({**payload, "voucher_type": "Debit Note"})
		self.assertEqual(voucher.voucher_number, "PI-RET-1")
		self.assertIn("<VOUCHERNUMBER>PI-RET-1</VOUCHERNUMBER>", render_import(voucher, "T"))

	def test_a_purchase_sends_no_number(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		payload = self.build(rows=[row("R1", "A", 2.0, 200.0)], taxes=[tax(36.0)], total=236.0, is_return=0)
		self.assertNotIn("voucher_number", payload)
		voucher = PI.purchase_voucher_from_payload({**payload, "voucher_type": "Purchase"})
		self.assertNotIn("<VOUCHERNUMBER>", render_import(voucher, "T"))

	def test_a_purchase_keeps_its_payload(self):
		payload = self.build(rows=[row("R1", "A", 2.0, 200.0)], taxes=[tax(36.0)], total=236.0, is_return=0)
		self.assertNotIn("is_return", payload)
		self.assertNotIn("bill_type", payload)
		self.assertEqual(payload["bill_ref"], "PI-RET-1")
		voucher = PI.purchase_voucher_from_payload({**payload, "voucher_type": "Purchase"})
		self.assertFalse(voucher.outward)
		self.assertEqual(voucher.ledger_lines[0].bills[0].bill_type, NEW_REF)


class TestRule(IntegrationTestCase):
	def setUp(self):
		self.adapter = documents.adapter_for("Purchase Invoice")

	def doc(self, is_return):
		return frappe._dict(doctype="Purchase Invoice", is_return=is_return)

	def test_rule_document(self):
		self.assertEqual(self.adapter.rule_document(self.doc(1)), "Debit Note")
		self.assertEqual(self.adapter.rule_document(self.doc(0)), "Purchase Invoice")

	def test_standard_and_custom_types(self):
		rules = frappe._dict(
			sync_rules=[
				frappe._dict(
					document="Purchase Invoice",
					direction="ERPNext to Tally",
					tally_voucher_type="Purchase GST",
				),
			]
		)
		self.assertEqual(self.adapter.voucher_type(rules, self.doc(1)), "Debit Note")
		self.assertEqual(self.adapter.voucher_type(rules, self.doc(0)), "Purchase GST")
		rules.sync_rules.append(
			frappe._dict(document="Debit Note", direction="ERPNext to Tally", tally_voucher_type="DN GST")
		)
		self.assertEqual(self.adapter.voucher_type(rules, self.doc(1)), "DN GST")

	def test_a_debit_note_rule_with_no_type_posts_a_debit_note(self):
		rules = frappe._dict(
			sync_rules=[
				frappe._dict(document="Debit Note", direction="ERPNext to Tally", tally_voucher_type=" ")
			]
		)
		self.assertEqual(self.adapter.voucher_type(rules, self.doc(1)), "Debit Note")

	def test_hook_follows_the_debit_note_rule(self):
		with patch.object(
			documents, "is_rule_enabled", side_effect=lambda document, direction: document == "Debit Note"
		):
			self.assertTrue(documents._hook_applies(self.adapter, self.doc(1)))
			self.assertFalse(documents._hook_applies(self.adapter, self.doc(0)))

	def test_settings_accept_a_debit_note_type(self):
		from tally_connector.tally_connector.doctype.tally_settings.tally_settings import VOUCHER_DOCUMENTS

		self.assertIn("Debit Note", VOUCHER_DOCUMENTS)
		options = frappe.get_meta("Tally Sync Rule").get_field("document").options.split("\n")
		self.assertIn("Debit Note", options)


class TestForeignPurchase(PayloadCase):
	"""An import bill in dollars goes to Tally in dollars, like the export side."""

	def usd(self, rows=None, taxes=None, total=10620.0, is_return=0, **extra):
		rows = rows if rows is not None else [row("R1", "A", 10.0, 9000.0, net_amount=100.0)]
		taxes = (
			taxes
			if taxes is not None
			else [
				frappe._dict(
					category="Total",
					account_head="Tax",
					base_tax_amount_after_discount_amount=1620.0,
					tax_amount_after_discount_amount=18.0,
					add_deduct_tax="Add",
					gst_tax_type="igst",
				)
			]
		)
		with (
			patch.object(mapping, "tally_currency", return_value="$") as currency,
			patch.object(mapping, "tally_base_currency", return_value="₹") as base_currency,
		):
			payload = self.build(
				rows=rows,
				taxes=taxes,
				total=total,
				is_return=is_return,
				currency="USD",
				conversion_rate=90.0,
				bill_no="IMP-7",
				**extra,
			)
		currency.assert_called_once_with("USD", "T")
		self.assertEqual(base_currency.call_args.args[1], "T")
		self.assertEqual(payload["base_currency"], "₹")
		return payload

	def test_goods_in_dollars_gst_in_rupees_supplier_without_gst(self):
		payload = self.usd()
		self.assertEqual(
			(payload["currency"], payload["conversion_rate"], payload["party_foreign_amount"]),
			("$", 90.0, 100.0),
		)
		self.assertEqual(payload["inventory_lines"][0]["foreign_amount"], 100.0)
		self.assertEqual(payload["ledger_lines"], [{"ledger": "Input IGST", "amount": 1620.0}])

	def test_valuation_charges_keep_stock_and_dollars_at_one_rate(self):
		# Perpetual inventory: freight $5 (₹450) is in the stock value and credited back on its own ledger.
		freight = frappe._dict(
			category="Valuation and Total",
			account_head="Tax",
			base_tax_amount_after_discount_amount=450.0,
			tax_amount_after_discount_amount=5.0,
			add_deduct_tax="Add",
			gst_tax_type="",
		)
		with (
			patch.object(PI, "_stock_ledger_values", return_value={("R1", "W"): 9450.0}),
			patch.object(PI, "_stock_line_amount", return_value=9450.0),
		):
			payload = self.usd(taxes=[freight], total=9450.0)
		line = payload["inventory_lines"][0]
		self.assertEqual((line["amount"], line["foreign_amount"]), (9450.0, 105.0))
		self.assertEqual(payload["ledger_lines"], [], "the freight added and credited back nets to nothing")
		self.assertEqual(payload["party_foreign_amount"], 105.0, "the supplier is owed goods and freight")

	def test_a_valuation_only_charge_is_not_owed_to_the_supplier(self):
		# Customs-like: in the stock value, not in the bill. Credited on its own ledger, in dollars too.
		duty = frappe._dict(
			category="Valuation",
			account_head="Tax",
			base_tax_amount_after_discount_amount=450.0,
			tax_amount_after_discount_amount=5.0,
			add_deduct_tax="Add",
			gst_tax_type="",
		)
		with (
			patch.object(PI, "_stock_ledger_values", return_value={("R1", "W"): 9450.0}),
			patch.object(PI, "_stock_line_amount", return_value=9450.0),
		):
			payload = self.usd(taxes=[duty], total=9000.0)
		self.assertEqual(
			payload["ledger_lines"], [{"ledger": "Input IGST", "amount": -450.0, "foreign_amount": -5.0}]
		)
		self.assertEqual(payload["party_foreign_amount"], 100.0)

	def test_a_dollar_debit_note_keeps_its_signs(self):
		taxes = [
			frappe._dict(
				category="Total",
				account_head="Tax",
				base_tax_amount_after_discount_amount=-162.0,
				tax_amount_after_discount_amount=-1.8,
				add_deduct_tax="Add",
				gst_tax_type="igst",
			)
		]
		payload = self.usd(
			rows=[row("R1", "A", -1.0, -900.0, net_amount=-10.0)], taxes=taxes, total=-1062.0, is_return=1
		)
		self.assertEqual(
			(payload["inventory_lines"][0]["foreign_amount"], payload["party_foreign_amount"]), (-10.0, -10.0)
		)

	def test_the_voucher_in_tallys_own_form(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		xml = render_import(
			PI.purchase_voucher_from_payload({**self.usd(), "voucher_type": "Purchase"}), "Co"
		)
		for text in (
			"<RATE>10.00 $ = ₹ 900.00/Nos</RATE>",
			"<AMOUNT>-100.00 $ @ ₹ 90/ $ = -₹ 9000.00</AMOUNT>",
			"<AMOUNT>100.00 $ @ ₹ 106.2/ $ = ₹ 10620.00</AMOUNT>",
			"<AMOUNT>-1620.00</AMOUNT>",
		):
			self.assertIn(text, xml)
