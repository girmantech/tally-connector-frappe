# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Tally Receipt vouchers become Payment Entries (Receive). Shapes from a large client company and
the live POC run: Agst Ref to a Sales Invoice, New Ref advances, TDS and
bank charges as deductions, export receipts in dollars, and many receipts that are not from customers.
"""

from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import mapping
from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.xml_reader import BillAllocation, VoucherLedgerEntry, VoucherRecord

SETTINGS = frappe._dict(tally_company="T", erpnext_company="Co")


def receipt(
	party_amount,
	bills=(),
	debits=(("Bank", 1180.0),),
	currency="",
	party_foreign=0.0,
	party="Customer Ledger",
):
	entries = [
		VoucherLedgerEntry(
			ledger=party,
			amount=-party_amount,
			bills=tuple(bills),
			currency=currency,
			foreign_amount=-party_foreign,
		),
		*(
			VoucherLedgerEntry(ledger=l, amount=a, currency=currency if l == "Bank" else "", foreign_amount=f)
			for l, a, f in ((d[0], d[1], d[2] if len(d) > 2 else 0.0) for d in debits)
		),
	]
	return VoucherRecord(
		guid="G-1",
		voucher_type="Receipt",
		voucher_number="R-1",
		date="2026-11-19",
		party_ledger=party,
		entries=tuple(entries),
	)


def agst(name, amount, foreign=0.0):
	return BillAllocation(
		name=name, bill_type="Agst Ref", amount=amount, signed_amount=-amount, foreign_amount=foreign
	)


class ReceiptCase(IntegrationTestCase):
	receivable_currency = "INR"
	bank_currency = "INR"
	outstanding = 1180.0

	def build(self, voucher):
		real_cached, real_value = frappe.get_cached_value, frappe.db.get_value

		def cached(doctype, name, field=None, *a, **k):
			if doctype == "Company":
				return {"default_currency": "INR", "cost_center": "Main - Co"}.get(field)
			if doctype == "Account":
				return {"Debtors": self.receivable_currency, "Bank Acc": self.bank_currency}.get(name, "INR")
			return real_cached(doctype, name, field, *a, **k)

		def value(doctype, *a, **k):
			if doctype == "Sales Invoice":
				return (self.outstanding, "Debtors")
			return real_value(doctype, *a, **k)

		def bank(ledger, tally_company, company):
			if ledger in ("Bank", "Bank 2"):
				return "Bank Acc"
			raise MappingError("not a bank")

		with ExitStack() as stack:
			for p in (
				patch("frappe.get_cached_value", side_effect=cached),
				patch("frappe.db.get_value", side_effect=value),
				patch.object(P, "resolve_customer", return_value="CUST"),
				patch.object(P, "resolve_bank_account", side_effect=bank),
				patch.object(P, "_deduction_account", side_effect=lambda ledger, *a: f"ACC-{ledger}"),
				patch.object(P, "_receivable_account", return_value="Debtors"),
				patch.object(
					P, "find_sales_invoice", side_effect=lambda customer, company, bill: f"SI-{bill}"
				),
				patch.object(
					mapping,
					"tally_currency",
					side_effect=lambda currency, company: {"USD": "$"}.get(currency, "?"),
				),
			):
				stack.enter_context(p)
			return P.build_receipt_entry(voucher, SETTINGS)


class TestReceiptEntry(ReceiptCase):
	def test_against_a_bill_with_tds_as_a_deduction(self):
		pe = self.build(
			receipt(1180.0, [agst("INV-1", 1180.0)], debits=(("Bank", 1100.0), ("TDS Receivable", 80.0)))
		)
		self.assertEqual(
			(pe.payment_type, pe.party_type, pe.party, pe.paid_from, pe.paid_to),
			("Receive", "Customer", "CUST", "Debtors", "Bank Acc"),
		)
		# What reaches the bank; the deduction comes on top (ERPNext's Receive, found live).
		self.assertEqual((pe.paid_amount, pe.received_amount), (1100.0, 1100.0))
		self.assertEqual([(d.account, d.amount) for d in pe.deductions], [("ACC-TDS Receivable", 80.0)])
		self.assertEqual(
			[(r.reference_doctype, r.reference_name, r.allocated_amount) for r in pe.references],
			[("Sales Invoice", "SI-INV-1", 1180.0)],
		)

	def test_a_new_ref_is_an_unallocated_advance(self):
		pe = self.build(
			receipt(
				500.0,
				[BillAllocation(name="MK 101", bill_type="New Ref", amount=500.0)],
				debits=(("Bank", 500.0),),
			)
		)
		self.assertEqual(pe.references, [])
		self.assertEqual(pe.paid_amount, 500.0)
		self.assertIn("MK 101", pe.remarks)

	def test_an_unknown_bill_type_is_refused(self):
		with self.assertRaisesRegex(MappingError, "Mystery allocations"):
			self.build(
				receipt(
					500.0,
					[BillAllocation(name="X", bill_type="Mystery", amount=500.0)],
					debits=(("Bank", 500.0),),
				)
			)

	def test_more_than_the_invoice_owes_is_refused(self):
		self.outstanding = 1000.0
		with self.assertRaisesRegex(MappingError, "only 1000.0 outstanding"):
			self.build(receipt(1180.0, [agst("INV-1", 1180.0)]))

	def test_two_bank_lines_are_refused(self):
		with self.assertRaisesRegex(MappingError, "more than one bank"):
			self.build(receipt(1180.0, debits=(("Bank", 600.0), ("Bank 2", 580.0))))

	def test_lines_that_do_not_add_up_are_refused(self):
		with self.assertRaisesRegex(MappingError, "do not add up"):
			self.build(receipt(1180.0, debits=(("Bank", 1100.0),)))

	def test_no_bank_line_is_refused(self):
		with self.assertRaisesRegex(MappingError, "No line of this receipt is a mapped Bank/Cash"):
			self.build(receipt(1180.0, debits=(("Suspense", 1180.0),)))


class TestForeignReceipt(ReceiptCase):
	receivable_currency = "USD"
	bank_currency = "USD"
	outstanding = 236.0

	def test_dollars_at_tallys_rate(self):
		voucher = receipt(
			19000.0,
			[agst("FX-1", 19000.0, foreign=200.0)],
			debits=(("Bank", 19000.0, 200.0),),
			currency="$",
			party_foreign=200.0,
		)
		pe = self.build(voucher)
		self.assertEqual(
			(pe.paid_amount, pe.received_amount, pe.source_exchange_rate, pe.target_exchange_rate),
			(200.0, 200.0, 95.0, 95.0),
		)
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in pe.references], [("SI-FX-1", 200.0)]
		)

	def test_a_rupee_line_into_a_dollar_account_is_refused(self):
		with self.assertRaisesRegex(MappingError, "is in USD"):
			self.build(receipt(19000.0, debits=(("Bank", 19000.0),)))

	def test_deductions_in_dollars_are_refused(self):
		voucher = receipt(
			19000.0,
			debits=(("Bank", 18000.0, 189.47), ("Bank Charges", 1000.0)),
			currency="$",
			party_foreign=200.0,
		)
		with self.assertRaisesRegex(MappingError, "Deductions on a foreign currency receipt"):
			self.build(voucher)


class TestWhichReceiptsAreImported(IntegrationTestCase):
	def classify(self, chain, party="Some Ledger"):
		with patch.object(mapping, "ledger_group_chain", return_value=chain):
			return P._is_customer_receipt(receipt(100.0, party=party), "T")

	def test_a_customer_under_sundry_debtors_or_a_group_inside_it(self):
		self.assertTrue(self.classify(["Sundry Debtors", "Current Assets"]))
		self.assertTrue(self.classify(["Sundry Debtors - Export", "Sundry Debtors", "Current Assets"]))

	def test_a_fixed_deposit_or_income_is_not(self):
		self.assertFalse(self.classify(["Fixed Deposits", "Investments"]))
		self.assertFalse(self.classify(["Indirect Incomes"]))

	def test_a_ledger_the_mirror_does_not_know_is_tried(self):
		self.assertTrue(self.classify(None))

	def test_a_skipped_receipt_is_remembered_as_skipped_not_failed(self):
		# A Skipped row, so the daily re-check does not fetch it again; no mail, no Failed row.
		with (
			patch.object(P, "_is_customer_receipt", return_value=False),
			patch.object(P, "_write_inbound_log") as write,
		):
			self.assertEqual(P.process_payment_voucher(receipt(100.0), SETTINGS, side=P.RECEIVE), "skipped")
		self.assertEqual(write.call_args.args[1], "Skipped")
		self.assertIn("customer", write.call_args.kwargs["error"])

	def test_a_receipts_failed_log_is_not_rewritten_on_every_poll(self):
		self.addCleanup(frappe.db.rollback)
		voucher = receipt(100.0)
		with (
			patch("tally_connector.tally_connector.sync.notify.notify_sync_failure"),
			patch("frappe.db.commit"),
		):
			P._write_inbound_log(voucher, "Failed", error="No Customer found", side=P.RECEIVE)
		self.assertIn(
			'"side": "Receive"', frappe.db.get_value("Tally Sync Log", P._find_inbound_log("G-1"), "payload")
		)
		self.assertTrue(P._is_repeat_failure(voucher, "No Customer found"))

	def test_a_pull_checks_only_its_own_side_for_deleted_vouchers(self):
		self.addCleanup(frappe.db.rollback)
		for guid, side in (("G-PAY", None), ("G-RCPT", "Receive")):
			payload = {"date": "2026-11-19", "masterid": guid[-3:]}
			if side:
				payload["side"] = side
			frappe.get_doc(
				{
					"doctype": "Tally Sync Log",
					"reference_doctype": "Payment Entry",
					"direction": "Tally to ERPNext",
					"status": "Synced",
					"tally_guid": guid,
					"payload": frappe.as_json(payload),
				}
			).insert(ignore_permissions=True, ignore_links=True)
		looked = []

		def lookup(client, company, masterid, voucher_date=""):
			# Found and unchanged, so the loop goes on to every candidate.
			looked.append(masterid)
			return frappe._dict(
				state=P.readback.FOUND, shape=frappe._dict(guid={"PAY": "G-PAY", "CPT": "G-RCPT"}[masterid])
			)

		with (
			patch.object(P.readback, "lookup", side_effect=lookup),
			patch.object(P.routing, "log_filter", return_value={}),
		):
			P._flag_deleted_vouchers(None, "T", "2026-11-01", "2026-11-30", set(), side=P.RECEIVE)
		self.assertEqual(looked, ["CPT"], "a receipt pull looks only at receipts")


def payment(rupees, foreign=0.0, currency=""):
	"""A Tally Payment: supplier debited, bank credited, one Agst Ref bill (a client's import payments)."""
	bill = BillAllocation(
		name="IMP-1", bill_type="Agst Ref", amount=rupees, signed_amount=rupees, foreign_amount=foreign
	)
	return VoucherRecord(
		guid="G-PAY",
		voucher_type="Payment",
		voucher_number="P-1",
		date="2026-10-24",
		party_ledger="Import Supplier",
		entries=(
			VoucherLedgerEntry(
				ledger="Import Supplier",
				amount=rupees,
				bills=(bill,),
				currency=currency,
				foreign_amount=foreign,
			),
			VoucherLedgerEntry(
				ledger="SAMPLE BANK EEFC", amount=-rupees, currency=currency, foreign_amount=-foreign
			),
		),
	)


class TestForeignPayment(IntegrationTestCase):
	"""a client pays import suppliers in dollars from an EEFC account."""

	def build(self, voucher, payable_currency="USD", bank_currency="USD", outstanding=10500.0):
		real_cached, real_value = frappe.get_cached_value, frappe.db.get_value

		def cached(doctype, name, field=None, *a, **k):
			if doctype == "Company":
				return {"default_currency": "INR"}.get(field)
			if doctype == "Account":
				return {"Creditors USD": payable_currency, "EEFC": bank_currency}.get(name, "INR")
			return real_cached(doctype, name, field, *a, **k)

		def value(doctype, *a, **k):
			if doctype == "Purchase Invoice":
				return (outstanding, "Creditors USD")
			return real_value(doctype, *a, **k)

		with ExitStack() as stack:
			for p in (
				patch("frappe.get_cached_value", side_effect=cached),
				patch("frappe.db.get_value", side_effect=value),
				patch.object(P, "resolve_supplier", return_value="SUP"),
				patch.object(P, "resolve_bank_account", return_value="EEFC"),
				patch.object(P, "find_purchase_invoice", return_value="PI-USD-1"),
				patch.object(
					mapping,
					"tally_currency",
					side_effect=lambda currency, company: {"USD": "$"}.get(currency, "?"),
				),
			):
				stack.enter_context(p)
			return P.build_payment_entry(voucher, SETTINGS)

	def test_dollars_from_a_dollar_account_at_tallys_rate(self):
		pe = self.build(payment(991998.0, 10500.0, "$"))
		self.assertEqual(
			(pe.paid_from, pe.paid_from_account_currency, pe.paid_to, pe.paid_to_account_currency),
			("EEFC", "USD", "Creditors USD", "USD"),
		)
		self.assertEqual((pe.paid_amount, pe.received_amount), (10500.0, 10500.0))
		self.assertAlmostEqual(pe.source_exchange_rate, 94.476)
		self.assertAlmostEqual(pe.target_exchange_rate, 94.476)
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in pe.references], [("PI-USD-1", 10500.0)]
		)

	def test_rupees_from_a_rupee_bank_to_a_dollar_supplier(self):
		pe = self.build(payment(991998.0, 10500.0, "$"), bank_currency="INR")
		self.assertEqual(
			(pe.paid_amount, pe.source_exchange_rate, pe.received_amount), (991998.0, 1.0, 10500.0)
		)
		self.assertAlmostEqual(pe.target_exchange_rate, 94.476)

	def test_a_rupee_payment_is_as_before(self):
		pe = self.build(payment(5000.0), payable_currency="INR", bank_currency="INR", outstanding=5000.0)
		self.assertEqual(
			(pe.paid_amount, pe.received_amount, pe.source_exchange_rate, pe.target_exchange_rate),
			(5000.0, 5000.0, 1, 1),
		)
		self.assertEqual([r.allocated_amount for r in pe.references], [5000.0])

	def test_a_rupee_line_into_a_dollar_account_is_refused(self):
		with self.assertRaisesRegex(MappingError, "is in USD, but the Tally line is in INR"):
			self.build(payment(5000.0))

	def test_more_dollars_than_the_invoice_owes_is_refused(self):
		with self.assertRaisesRegex(MappingError, "only 9000.0 outstanding"):
			self.build(payment(991998.0, 10500.0, "$"), outstanding=9000.0)
