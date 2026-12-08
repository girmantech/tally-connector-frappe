# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
E2 and F2: a Sales Invoice becomes a Tally Sales voucher, its return a Credit Note.

fixtures/sales holds the four messages posted to POC through this renderer (verified on TallyPrime): Sales with CGST and SGST, Sales with a stock line and IGST, and a Credit Note
against each. Tally stored each with the ledgers as sent, and the Credit Notes lowered the bills.
"""

import json
import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector import hooks
from tally_connector.tally_connector.custom_fields import CUSTOM_FIELDS
from tally_connector.tally_connector.doctype.tally_settings.tally_settings import VOUCHER_DOCUMENTS
from tally_connector.tally_connector.sync import documents, mapping, stock_masters
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync import sales_invoice as SI
from tally_connector.tally_connector.sync.outbox import VOUCHER_DOCTYPES, MappingError
from tally_connector.tally_connector.voucher_model import AGAINST_REF, NEW_REF, BillAllocation
from tally_connector.tally_connector.voucher_renderer import render_import
from tally_connector.tally_connector.xml_builder import purchase_voucher, sales_voucher

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "sales")
POC = "POC Test Company"


def fixture(name):
	with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
		return f.read()


def lines(xml, tag):
	"""(name, ISDEEMEDPOSITIVE, AMOUNT) of each line with this tag, read with a regex, not our parser."""
	out = []
	for block in re.findall(rf"<{re.escape(tag)}>(.*?)</{re.escape(tag)}>", xml, re.S):
		name = re.findall(r"<(?:LEDGERNAME|STOCKITEMNAME)>([^<]*)<", block)
		flag = re.findall(r"<ISDEEMEDPOSITIVE>(\w+)<", block)
		amount = re.findall(r"<AMOUNT>([^<]*)<", block)
		out.append((name[0], flag[0], amount[0]))
	return out


def probe(**kw):
	"""The probe vouchers, built the way the adapter builds them: from a payload with ERPNext's signs."""
	base = dict(
		date="2026-11-19",
		party_ledger="Test Customer 1",
		narration="",
		remote_id="",
		inventory_lines=[],
		ledger_lines=[],
	)
	base.update(kw)
	return sales_voucher(**base)


SALES_GST = probe(
	party_amount=1180.0,
	bill_ref="E2-SI-5773",
	narration="E2 probe E2-SI-5773",
	remote_id="E2PROBE-5773-1",
	voucher_number="E2-SI-5773",
	ledger_lines=[
		{"ledger": "SPIKE Sales", "amount": 1000.0},
		{"ledger": "Output CGST", "amount": 90.0},
		{"ledger": "Output SGST", "amount": 90.0},
	],
)
SALES_STOCK = probe(
	party_amount=1180.0,
	bill_ref="E2-SI-5773-S",
	narration="E2 probe E2-SI-5773-S",
	remote_id="E2PROBE-5773-2",
	voucher_number="E2-SI-5773-S",
	inventory_lines=[
		{
			"item_name": "Test 2",
			"qty": 2,
			"unit": "Nos",
			"rate": 500.0,
			"amount": 1000.0,
			"ledger": "SPIKE Sales",
			"godown": "Main Location",
		}
	],
	ledger_lines=[{"ledger": "Output IGST", "amount": 180.0}],
)
CREDIT_GST = probe(
	voucher_type="Credit Note",
	party_amount=-590.0,
	bill_ref="E2-SI-5773",
	bill_type=AGAINST_REF,
	is_return=True,
	narration="E2 probe credit E2-SI-5773",
	remote_id="E2PROBE-5773-3",
	voucher_number="E2-SI-5773-CN",
	ledger_lines=[
		{"ledger": "SPIKE Sales", "amount": -500.0},
		{"ledger": "Output CGST", "amount": -45.0},
		{"ledger": "Output SGST", "amount": -45.0},
	],
)
CREDIT_STOCK = probe(
	voucher_type="Credit Note",
	party_amount=-590.0,
	bill_ref="E2-SI-5773-S",
	bill_type=AGAINST_REF,
	is_return=True,
	narration="E2 probe credit E2-SI-5773-S",
	remote_id="E2PROBE-5773-4",
	voucher_number="E2-SI-5773-S-CN",
	inventory_lines=[
		{
			"item_name": "Test 2",
			"qty": 1,
			"unit": "Nos",
			"rate": 500.0,
			"amount": -500.0,
			"ledger": "SPIKE Sales",
			"godown": "Main Location",
		}
	],
	ledger_lines=[{"ledger": "Output IGST", "amount": -90.0}],
)


class TestRender(IntegrationTestCase):
	def test_the_builder_writes_exactly_what_tally_accepted(self):
		for voucher, name in (
			(SALES_GST, "sales_gst"),
			(SALES_STOCK, "sales_stock"),
			(CREDIT_GST, "credit_gst"),
			(CREDIT_STOCK, "credit_stock"),
		):
			self.assertEqual(render_import(voucher, POC), fixture(f"{name}_request.xml"), name)

	def test_sales_signs_and_flags(self):
		sent = render_import(SALES_STOCK, POC)
		self.assertEqual(
			lines(sent, "LEDGERENTRIES.LIST"),
			[("Test Customer 1", "Yes", "-1180.00"), ("Output IGST", "No", "180.00")],
		)
		self.assertEqual(lines(sent, "ACCOUNTINGALLOCATIONS.LIST"), [("SPIKE Sales", "No", "1000.00")])
		self.assertIn("<RATE>500/Nos</RATE>", sent)
		self.assertIn("<BILLTYPE>New Ref</BILLTYPE>", sent)

	def test_credit_note_is_the_mirror(self):
		sent = render_import(CREDIT_STOCK, POC)
		self.assertEqual(
			lines(sent, "LEDGERENTRIES.LIST"),
			[("Test Customer 1", "No", "590.00"), ("Output IGST", "Yes", "-90.00")],
		)
		self.assertEqual(lines(sent, "ACCOUNTINGALLOCATIONS.LIST"), [("SPIKE Sales", "Yes", "-500.00")])
		self.assertIn("<BILLTYPE>Agst Ref</BILLTYPE>", sent)

	def test_every_voucher_balances(self):
		for voucher in (SALES_GST, SALES_STOCK, CREDIT_GST, CREDIT_STOCK):
			total = sum(l.amount for l in voucher.ledger_lines) + sum(
				l.amount for l in voucher.inventory_lines
			)
			self.assertAlmostEqual(total, 0.0)

	def test_a_purchase_still_sends_no_voucher_number(self):
		pv = purchase_voucher(
			date="2026-11-19",
			party_ledger="P",
			party_amount=10,
			bill_ref="B",
			narration="",
			ledger_lines=[{"ledger": "E", "amount": 10}],
		)
		self.assertNotIn("VOUCHERNUMBER", render_import(pv, POC))
		self.assertIn("<VOUCHERNUMBER>E2-SI-5773</VOUCHERNUMBER>", render_import(SALES_GST, POC))


def row(name, code, qty, net, **extra):
	data = dict(
		name=name,
		idx=1,
		item_code=code,
		stock_qty=qty,
		base_net_amount=net,
		warehouse="W",
		income_account="Income",
	)
	data.update(extra)
	return frappe._dict(data)


def tax(amount, account="Tax", gst="cgst"):
	return frappe._dict(account_head=account, base_tax_amount_after_discount_amount=amount, gst_tax_type=gst)


class PayloadCase(IntegrationTestCase):
	original_log = ("LOG-ORIG", "Synced", '{"bill_ref": "BILL-AS-SENT-1"}')

	def build(
		self, rows=None, taxes=None, total=1180.0, is_return=0, update_stock=1, stock=1, batch=0, **extra
	):
		rows = rows if rows is not None else [row("R1", "A", 2.0, 1000.0)]
		taxes = taxes if taxes is not None else (tax(180.0),)
		fields = dict(
			name="SINV-9",
			docstatus=1,
			is_return=is_return,
			is_pos=0,
			is_internal_customer=0,
			write_off_amount=0,
			loyalty_amount=0,
			currency="INR",
			company="X",
			items=rows,
			taxes=list(taxes),
			update_stock=update_stock,
			customer="C",
			base_rounded_total=total,
			base_grand_total=total,
			remarks="",
			posting_date="2026-11-19",
			return_against="SINV-1" if is_return else None,
		)
		fields.update({k: v for k, v in extra.items() if k != "batches_out"})
		si = SimpleNamespace(**fields)
		si.get = lambda field, default=None: getattr(si, field, default)
		real_cached, real_value = frappe.get_cached_value, frappe.db.get_value
		log, status, stored = self.original_log

		def cached(doctype, name, field=None, *a, **k):
			if doctype == "Company":
				return {"default_currency": "INR", "round_off_account": "RO"}.get(field)
			if doctype == "Item":
				return {"is_stock_item": stock, "has_batch_no": batch}.get(field, 0)
			return real_cached(doctype, name, field, *a, **k)

		def value(doctype, *a, **k):
			if doctype == "Tally Sync Log":
				return (status, stored)
			return real_value(doctype, *a, **k)

		refs = {"Income": "SPIKE Sales", "Tax": "Output CGST", "RO": "Rounded Off"}
		with (
			patch("frappe.get_cached_value", side_effect=cached),
			patch("frappe.db.get_value", side_effect=value),
			patch.object(SI, "find_log", side_effect=lambda doctype, name: log) as find,
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch.object(
				mapping,
				"resolve_mapped_ledgers",
				side_effect=lambda items, tally_company=None: {r: refs[r[1]] for r in items},
			),
			patch.object(mapping, "assert_gst_ledgers") as gst,
			patch.object(mapping, "resolve_godown", return_value=""),
			patch.object(SI, "_assert_sales_ledgers") as sales_ledgers,
			patch.object(PI, "queue_missing_masters", return_value=["LOG-CUSTOMER"]) as masters,
			patch.object(SI, "_row_batches", return_value=extra.get("batches_out", [])),
			patch.object(SI, "_assert_batch_in_tally") as batch_check,
			patch.object(stock_masters, "resolve_stock_item", side_effect=lambda code: (code, "Nos")),
			patch(
				"tally_connector.tally_connector.sync.masters.resolve_party_ledger_name", return_value="Party"
			),
		):
			payload = SI.build_sales_invoice_payload(si, frappe._dict(tally_company="T"))
		self.find, self.gst, self.sales_ledgers, self.masters, self.batch_check = (
			find,
			gst,
			sales_ledgers,
			masters,
			batch_check,
		)
		return payload


class TestPayload(PayloadCase):
	def test_a_sale(self):
		payload = self.build()
		self.assertEqual(
			(payload["party_amount"], payload["bill_ref"], payload["voucher_number"]),
			(1180.0, "SINV-9", "SINV-9"),
		)
		self.assertNotIn("is_return", payload)
		line = payload["inventory_lines"][0]
		self.assertEqual(
			(line["qty"], line["rate"], line["amount"], line["ledger"]), (2.0, 500.0, 1000.0, "SPIKE Sales")
		)
		self.assertEqual(payload["ledger_lines"], [{"ledger": "Output CGST", "amount": 180.0}])
		self.assertEqual(payload["depends_on_logs"], ["LOG-CUSTOMER"])
		self.masters.assert_called_once_with("C", ["A"], party_doctype="Customer")
		self.gst.assert_called_once()
		self.sales_ledgers.assert_called_once_with({"Income": "SPIKE Sales"}, "T", "Sales Accounts")
		self.find.assert_not_called()

	def test_the_voucher_a_sale_becomes(self):
		voucher = SI.sales_voucher_from_payload({**self.build(), "voucher_type": "Sales"})
		self.assertTrue(voucher.outward)
		party = voucher.ledger_lines[0]
		self.assertEqual((party.amount, party.bills), (1180.0, (BillAllocation("SINV-9", 1180.0, NEW_REF),)))
		self.assertEqual(voucher.inventory_lines[0].amount, -1000.0)
		self.assertEqual(voucher.voucher_number, "SINV-9")

	def test_a_credit_note_against_a_synced_invoice(self):
		payload = self.build(
			rows=[row("R1", "A", -1.0, -500.0)], taxes=[tax(-90.0)], total=-590.0, is_return=1
		)
		# The name Tally holds, as stored when the invoice was sent, not recomputed from the invoice.
		self.assertEqual(
			(payload["bill_ref"], payload["bill_type"], payload["is_return"]),
			("BILL-AS-SENT-1", AGAINST_REF, 1),
		)
		self.assertEqual(payload["inventory_lines"][0]["amount"], -500.0)
		voucher = SI.sales_voucher_from_payload({**payload, "voucher_type": "Credit Note"})
		self.assertFalse(voucher.outward)
		self.assertEqual(voucher.ledger_lines[0].amount, -590.0)
		self.assertEqual(voucher.inventory_lines[0].amount, 500.0)
		self.find.assert_called_once_with("Sales Invoice", "SINV-1")

	def test_a_credit_note_that_keeps_its_own_outstanding_opens_its_own_bill(self):
		# Update Outstanding for Self (ERPNext ticks it by default on a new return): the invoice's bill
		# stays as it is in ERPNext, so in Tally the Credit Note is a bill of its own, not Agst Ref.
		self.original_log = ("", None, None)
		payload = self.build(
			rows=[row("R1", "A", -1.0, -500.0)],
			taxes=[tax(-90.0)],
			total=-590.0,
			is_return=1,
			update_outstanding_for_self=1,
		)
		self.assertEqual(
			(payload["bill_ref"], payload["bill_type"], payload["is_return"]), ("SINV-9", NEW_REF, 1)
		)
		self.assertEqual(payload["depends_on_logs"], ["LOG-CUSTOMER"])
		self.find.assert_not_called()
		party = SI.sales_voucher_from_payload({**payload, "voucher_type": "Credit Note"}).ledger_lines[0]
		self.assertEqual(party.bills, (BillAllocation("SINV-9", -590.0, NEW_REF),))

	def test_credit_note_waits_for_an_original_not_yet_synced(self):
		self.original_log = ("LOG-ORIG", "Pending", '{"bill_ref": "BILL-AS-SENT-1"}')
		payload = self.build(
			rows=[row("R1", "A", -1.0, -500.0)], taxes=[tax(-90.0)], total=-590.0, is_return=1
		)
		self.assertEqual(payload["depends_on_logs"], ["LOG-ORIG", "LOG-CUSTOMER"])

	def test_credit_note_refused_when_the_invoice_never_went_to_tally(self):
		self.original_log = ("", None, None)
		with self.assertRaisesRegex(MappingError, "SINV-1 is not in Tally"):
			self.build(rows=[row("R1", "A", -1.0, -500.0)], taxes=[tax(-90.0)], total=-590.0, is_return=1)

	def test_stock_credit_note_without_update_stock_refused(self):
		with self.assertRaisesRegex(MappingError, "Update Stock on"):
			self.build(
				rows=[row("R1", "A", -1.0, -500.0)],
				taxes=[tax(-90.0)],
				total=-590.0,
				is_return=1,
				update_stock=0,
			)

	def test_service_only_sale_has_no_stock_line(self):
		payload = self.build(stock=0)
		self.assertEqual(payload["inventory_lines"], [])
		self.assertEqual(
			{l["ledger"]: l["amount"] for l in payload["ledger_lines"]},
			{"SPIKE Sales": 1000.0, "Output CGST": 180.0},
		)
		self.masters.assert_called_once_with("C", [], party_doctype="Customer")

	def test_rounding_goes_to_round_off(self):
		payload = self.build(total=1180.4)
		self.assertIn({"ledger": "Rounded Off", "amount": 0.4}, payload["ledger_lines"])

	def test_unbalanced_refused(self):
		with self.assertRaisesRegex(MappingError, "does not balance"):
			self.build(total=1300.0)

	def test_a_sale_from_a_batch_is_checked_a_return_is_not(self):
		batches = [{"batch": "B1", "qty": 2.0, "amount": 1000.0, "mfg_date": "", "expiry_date": ""}]
		self.build(batch=1, batches_out=batches)
		self.batch_check.assert_called_once_with("A", "B1", "T")
		self.build(
			rows=[row("R1", "A", -1.0, -500.0)],
			taxes=[tax(-90.0)],
			total=-590.0,
			is_return=1,
			batch=1,
			batches_out=batches,
		)
		self.batch_check.assert_not_called()

	def test_refusals(self):
		for extra, message in (
			({"is_pos": 1}, "POS"),
			({"is_internal_customer": 1}, "Internal transfers"),
			({"write_off_amount": 5}, "Write Off"),
			({"loyalty_amount": 5}, "loyalty"),
			# A foreign currency invoice goes in its currency, unless Tally does not have it.
			({"currency": "USD"}, "not among Tally company"),
			({"docstatus": 0}, "Submit the Sales Invoice"),
		):
			with self.subTest(extra=extra), self.assertRaisesRegex(MappingError, message):
				self.build(**extra)
		with self.assertRaisesRegex(MappingError, "Income Account is missing"):
			self.build(rows=[row("R1", "A", 2.0, 1000.0, income_account="")])
		with self.assertRaisesRegex(MappingError, "below zero"):
			self.build(rows=[row("R1", "A", -1.0, -500.0)], taxes=[tax(-90.0)], total=590.0, is_return=1)


class TestBatchInTally(IntegrationTestCase):
	"""The guard reads real Sync Log rows."""

	def setUp(self):
		frappe.db.delete("Tally Sync Log", {"reference_name": ["like", "E2-BATCH-%"]})
		self.addCleanup(
			lambda: frappe.db.delete("Tally Sync Log", {"reference_name": ["like", "E2-BATCH-%"]})
		)

	def log(self, doctype, name, status="Synced", company=POC, item="Batch Item", batch="LOT-1", is_return=0):
		payload = {"inventory_lines": [{"item_name": item, "batches": [{"batch": batch, "qty": 1}]}]}
		if is_return:
			payload["is_return"] = 1
		row = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": doctype,
				"reference_name": name,
				"direction": "ERPNext to Tally",
				"status": status,
				"tally_company": company,
				"payload": frappe.as_json(payload, indent=2),
			}
		)
		row.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("Tally Sync Log", row.name, "tally_company", company)

	def test_a_batch_bought_through_the_connector_can_be_sold(self):
		self.log("Purchase Invoice", "E2-BATCH-PI")
		SI._assert_batch_in_tally("Batch Item", "LOT-1", POC)

	def test_a_batch_never_sent_is_refused(self):
		with self.assertRaisesRegex(MappingError, "never sent to Tally"):
			SI._assert_batch_in_tally("Batch Item", "LOT-1", POC)

	def test_what_does_not_count(self):
		self.log("Purchase Invoice", "E2-BATCH-PEND", status="Pending")
		self.log("Purchase Invoice", "E2-BATCH-OTHER", company="Other Co")
		self.log("Purchase Invoice", "E2-BATCH-ITEM", item="Another Item")
		self.log("Sales Invoice", "E2-BATCH-SALE")  # a sale took it out, it did not bring it in
		with self.assertRaises(MappingError):
			SI._assert_batch_in_tally("Batch Item", "LOT-1", POC)
		self.log("Sales Invoice", "E2-BATCH-CN", is_return=1)  # a Credit Note brought it back in
		SI._assert_batch_in_tally("Batch Item", "LOT-1", POC)

	def test_like_wildcards_in_names_are_literal(self):
		self.log("Purchase Invoice", "E2-BATCH-W", batch="LOTX1")
		for wildcard in ("LOT%1", "LOT_1"):
			with self.subTest(batch=wildcard), self.assertRaises(MappingError):
				SI._assert_batch_in_tally("Batch Item", wildcard, POC)
		SI._assert_batch_in_tally("Batch Item", "LOTX1", POC)


class TestWiring(IntegrationTestCase):
	def setUp(self):
		self.adapter = documents.adapter_for("Sales Invoice")

	def test_rule_document_and_types(self):
		self.assertEqual(self.adapter.rule_document(frappe._dict(is_return=1)), "Credit Note")
		self.assertEqual(self.adapter.rule_document(frappe._dict(is_return=0)), "Sales Invoice")
		self.assertEqual(self.adapter.standard_voucher_type(frappe._dict(is_return=1)), "Credit Note")
		self.assertEqual(self.adapter.standard_voucher_type(frappe._dict(is_return=0)), "Sales")
		rules = frappe._dict(
			sync_rules=[
				frappe._dict(
					document="Sales Invoice", direction="ERPNext to Tally", tally_voucher_type="GST Sales"
				)
			]
		)
		self.assertEqual(self.adapter.voucher_type(rules, frappe._dict(is_return=0)), "GST Sales")
		self.assertEqual(self.adapter.voucher_type(rules, frappe._dict(is_return=1)), "Credit Note")

	def test_registered_everywhere(self):
		self.assertIn("Sales Invoice", VOUCHER_DOCTYPES)
		self.assertTrue({"Sales Invoice", "Credit Note"} <= set(VOUCHER_DOCUMENTS))
		events = hooks.doc_events["Sales Invoice"]
		self.assertIn("tally_connector.tally_connector.sync.sales_invoice.on_submit", events["on_submit"])
		self.assertIn("tally_connector.tally_connector.sync.sales_invoice.on_cancel", events["on_cancel"])
		self.assertEqual(
			events["after_insert"], "tally_connector.tally_connector.sync.sales_invoice.on_insert"
		)
		self.assertEqual(hooks.doctype_js["Sales Invoice"][0], "public/js/tally_form.js")
		self.assertIn("public/js/tally_sales_invoice.js", hooks.doctype_js["Sales Invoice"])
		self.assertIn("tally_sync_status", [f["fieldname"] for f in CUSTOM_FIELDS["Sales Invoice"]])
		options = frappe.get_meta("Tally Sync Rule").get_field("document").options.split("\n")
		self.assertTrue({"Sales Invoice", "Credit Note"} <= set(options))


class TestForeignCurrency(PayloadCase):
	"""A USD invoice goes to Tally in dollars, the way a client's own export vouchers are."""

	def usd(self, rows=None, taxes=None, total=None, base="₹", **extra):
		rows = rows if rows is not None else [row("R1", "A", 10.0, 9000.0, net_amount=100.0)]
		taxes = (
			taxes
			if taxes is not None
			else [
				frappe._dict(
					account_head="Tax",
					base_tax_amount_after_discount_amount=1620.0,
					tax_amount_after_discount_amount=18.0,
					gst_tax_type="igst",
				)
			]
		)
		with (
			patch.object(mapping, "tally_currency", return_value="$") as currency,
			patch.object(mapping, "tally_base_currency", return_value=base) as base_currency,
		):
			payload = self.build(
				rows=rows, taxes=taxes, total=total or 10620.0, currency="USD", conversion_rate=90.0, **extra
			)
		currency.assert_called_once_with("USD", "T")
		self.assertEqual(base_currency.call_args.args[1], "T")
		return payload

	def test_items_in_dollars_gst_in_rupees_party_without_gst(self):
		payload = self.usd()
		self.assertEqual((payload["currency"], payload["conversion_rate"]), ("$", 90.0))
		self.assertEqual(payload["inventory_lines"][0]["foreign_amount"], 100.0)
		self.assertEqual(
			payload["ledger_lines"], [{"ledger": "Output CGST", "amount": 1620.0}], "GST stays in rupees"
		)
		self.assertEqual((payload["party_amount"], payload["party_foreign_amount"]), (10620.0, 100.0))

	def test_a_row_without_gst_type_on_a_tally_gst_ledger_stays_in_rupees(self):
		# A company whose GST Settings do not list the account: no gst_tax_type, but Tally's ledger is GST.
		frappe.get_doc(
			{
				"doctype": "Tally Ledger",
				"tally_company": "T",
				"ledger_name": "Output CGST",
				"unique_key": "T::Output CGST",
				"tax_type": "GST",
				"gst_duty_head": "CGST",
				"is_present": 1,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.db.rollback)
		row_ = frappe._dict(
			account_head="Tax",
			base_tax_amount_after_discount_amount=1620.0,
			tax_amount_after_discount_amount=18.0,
			gst_tax_type="",
		)
		payload = self.usd(taxes=[row_])
		self.assertEqual(payload["ledger_lines"], [{"ledger": "Output CGST", "amount": 1620.0}])
		self.assertEqual(payload["party_foreign_amount"], 100.0)

	def test_a_charge_that_is_not_gst_goes_in_dollars(self):
		freight = frappe._dict(
			account_head="Tax",
			base_tax_amount_after_discount_amount=450.0,
			tax_amount_after_discount_amount=5.0,
			gst_tax_type="",
		)
		payload = self.usd(taxes=[freight], total=9450.0)
		self.assertEqual(
			payload["ledger_lines"], [{"ledger": "Output CGST", "amount": 450.0, "foreign_amount": 5.0}]
		)
		self.assertEqual(payload["party_foreign_amount"], 105.0)

	def test_batches_share_the_dollars_in_proportion(self):
		batches = [
			{"batch": "B1", "qty": 4.0, "amount": 3000.0},
			{"batch": "B2", "qty": 6.0, "amount": 6000.0},
		]
		payload = self.usd(batches_out=batches, batch=1)
		self.assertEqual(
			[b["foreign_amount"] for b in payload["inventory_lines"][0]["batches"]], [33.33, 66.67]
		)

	def test_the_last_batch_takes_the_rounding(self):
		third = [{"batch": f"B{i}", "qty": 1.0, "amount": 3000.0} for i in range(3)]
		payload = self.usd(batches_out=third, batch=1)
		self.assertEqual(
			[b["foreign_amount"] for b in payload["inventory_lines"][0]["batches"]], [33.33, 33.33, 33.34]
		)

	def test_a_credit_note_keeps_its_signs(self):
		rows = [row("R1", "A", -1.0, -900.0, net_amount=-10.0)]
		taxes = [
			frappe._dict(
				account_head="Tax",
				base_tax_amount_after_discount_amount=-162.0,
				tax_amount_after_discount_amount=-1.8,
				gst_tax_type="igst",
			)
		]
		payload = self.usd(rows=rows, taxes=taxes, total=-1062.0, is_return=1)
		self.assertEqual(
			(payload["inventory_lines"][0]["foreign_amount"], payload["party_foreign_amount"]), (-10.0, -10.0)
		)

	def test_the_voucher_in_tallys_own_form(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		xml = render_import(SI.sales_voucher_from_payload({**self.usd(), "voucher_type": "Sales"}), "Co")
		for text in (
			"<RATE>10.00 $ = ₹ 900.00/Nos</RATE>",
			"<AMOUNT>100.00 $ @ ₹ 90/ $ = ₹ 9000.00</AMOUNT>",
			"<AMOUNT>-100.00 $ @ ₹ 106.2/ $ = -₹ 10620.00</AMOUNT>",
			"<AMOUNT>1620.00</AMOUNT>",
		):
			self.assertIn(text, xml)

	def test_the_company_currency_is_written_as_tally_names_it(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		payload = self.usd(base="AED")
		self.assertEqual(payload["base_currency"], "AED")
		xml = render_import(SI.sales_voucher_from_payload({**payload, "voucher_type": "Sales"}), "Co")
		for text in (
			"<RATE>10.00 $ = AED 900.00/Nos</RATE>",
			"<AMOUNT>100.00 $ @ AED 90/ $ = AED 9000.00</AMOUNT>",
		):
			self.assertIn(text, xml)
		self.assertNotIn("₹", xml)

	def test_a_payload_queued_before_keeps_the_rupee(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		payload = {**self.usd(base="AED"), "voucher_type": "Sales"}
		payload.pop("base_currency")
		self.assertIn(
			"<AMOUNT>100.00 $ @ ₹ 90/ $ = ₹ 9000.00</AMOUNT>",
			render_import(SI.sales_voucher_from_payload(payload), "Co"),
		)

	def test_a_currency_name_is_escaped_in_the_xml(self):
		from tally_connector.tally_connector.voucher_renderer import render_import

		xml = render_import(
			SI.sales_voucher_from_payload({**self.usd(base="A&B"), "voucher_type": "Sales"}), "Co"
		)
		self.assertIn("<AMOUNT>100.00 $ @ A&amp;B 90/ $ = A&amp;B 9000.00</AMOUNT>", xml)
		self.assertNotIn("A&B", xml)

	def test_an_rupee_invoice_is_unchanged(self):
		payload = self.build()
		self.assertNotIn("currency", payload)
		self.assertNotIn("foreign_amount", payload["inventory_lines"][0])


class TestTallyCurrency(IntegrationTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		for name, formal in (("$", "US Dollar"), ("€", "Euro"), ("₹", "INR")):
			frappe.get_doc(
				{
					"doctype": "Tally Currency",
					"tally_company": "FX Co",
					"currency_name": name,
					"expanded_symbol": formal,
					"is_present": 1,
					"unique_key": f"FX Co::{name}",
				}
			).insert(ignore_permissions=True)

	def test_erpnexts_symbol_finds_tallys_currency(self):
		self.assertEqual(mapping.tally_currency("USD", "FX Co"), "$")
		self.assertEqual(mapping.tally_currency("EUR", "FX Co"), "€")

	def test_a_tally_currency_named_otherwise_is_found_by_its_code(self):
		# ERPNext's Currency Name is the ISO code; a client's Tally writes "INR" as the rupee's formal name.
		frappe.get_doc(
			{
				"doctype": "Tally Currency",
				"tally_company": "FX Co 2",
				"currency_name": "USD$",
				"expanded_symbol": "USD",
				"is_present": 1,
				"unique_key": "FX Co 2::USD$",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(mapping.tally_currency("USD", "FX Co 2"), "USD$")

	def test_an_unknown_currency_is_refused(self):
		with self.assertRaisesRegex(MappingError, "not among Tally company FX Co"):
			mapping.tally_currency("JPY", "FX Co")

	def test_the_companys_own_currency_is_found_like_any_other(self):
		company = frappe.get_all("Company", filters={"default_currency": "INR"}, pluck="name", limit=1)[0]
		frappe.get_doc(
			{
				"doctype": "Tally Currency",
				"tally_company": "FX Co 3",
				"currency_name": "Rs.",
				"expanded_symbol": "INR",
				"is_present": 1,
				"unique_key": "FX Co 3::Rs.",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(mapping.tally_base_currency(company, "FX Co 3"), "Rs.")
		self.assertEqual(mapping.tally_base_currency(company, "FX Co"), "₹")

	def test_a_tally_without_it_gets_erpnexts_symbol_then_the_rupee(self):
		values = {("Company", "Gulf Co", "default_currency"): "AED", ("Currency", "AED", "symbol"): "AED"}
		with (
			patch.object(
				mapping.frappe,
				"get_cached_value",
				side_effect=lambda dt, name, field, *a, **k: values.get((dt, name, field)),
			),
			patch.object(mapping, "tally_currency", side_effect=MappingError("absent")),
		):
			self.assertEqual(mapping.tally_base_currency("Gulf Co", "FX Co"), "AED")
			values[("Currency", "AED", "symbol")] = ""
			self.assertEqual(mapping.tally_base_currency("Gulf Co", "FX Co"), "₹")
