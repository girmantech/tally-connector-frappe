# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
D4: stock lines carry the value ERPNext put in stock, and the voucher still balances like GL.

The figures come from a real submitted PI:
SPK-B net 1000.00 stock 1063.64, SPK-N net 99.99 stock 106.35, Valuation 50, Valuation and Total 20,
Total 55, party 1175.00. GL: stock Dr 1169.99, freight Cr 50 net, tax Dr 55, round off Dr 0.01.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import mapping, stock_masters
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync.outbox import MappingError


def row(name, code, net, **extra):
	data = dict(
		name=name,
		idx=1,
		item_code=code,
		stock_qty=10.0,
		base_net_amount=net,
		warehouse="W",
		expense_account="Stock",
		landed_cost_voucher_amount=0,
	)
	data.update(extra)
	return frappe._dict(data)


def tax(category, amount, account="Freight", deduct=False):
	return frappe._dict(
		category=category,
		account_head=account,
		base_tax_amount_after_discount_amount=amount,
		add_deduct_tax="Deduct" if deduct else "Add",
	)


REAL_ROWS = (("R1", "SPK-B", 1000.0), ("R2", "SPK-N", 99.99))
REAL_SLE = [
	{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 1063.64},
	{"voucher_detail_no": "R2", "warehouse": "W", "stock_value_difference": 106.35},
]
REAL_TAXES = (tax("Valuation", 50), tax("Valuation and Total", 20), tax("Total", 55, account="Tax"))


class TestPayload(IntegrationTestCase):
	def build(
		self, rows=None, taxes=REAL_TAXES, sle=REAL_SLE, perpetual=1, update_stock=1, total=1175.0, **pi_extra
	):
		rows = rows if rows is not None else [row(*r) for r in REAL_ROWS]
		# A SimpleNamespace, because dict.items would hide the field of that name.
		pi = SimpleNamespace(
			name="PI-1",
			docstatus=1,
			is_return=0,
			is_paid=0,
			currency="INR",
			company="X",
			items=rows,
			taxes=list(taxes),
			update_stock=update_stock,
			supplier="S",
			base_rounded_total=total,
			base_grand_total=total,
			remarks="",
			bill_no="",
			bill_date=None,
			posting_date="2026-10-15",
			**pi_extra,
		)
		pi.get = lambda field, default=None: getattr(pi, field, default)
		real_cached, real_all = frappe.get_cached_value, frappe.get_all

		def cached(doctype, name, field=None, *a, **k):
			if doctype == "Company":
				return {
					"default_currency": "INR",
					"enable_perpetual_inventory": perpetual,
					"round_off_account": "RO",
				}.get(field)
			if doctype == "Item":
				return 1 if field == "is_stock_item" else 0
			return real_cached(doctype, name, field, *a, **k)

		def get_all(doctype, *a, **k):
			if doctype == "Stock Ledger Entry":
				self.sle_filters = k["filters"]
				return [frappe._dict(e) for e in sle]
			return real_all(doctype, *a, **k)

		refs = {"Stock": "Purchase", "Freight": "Freight Inward", "Tax": "Input Tax", "RO": "Rounded Off"}

		def mapped(items, tally_company=None):
			return {r: refs[r[1]] for r in items}

		with (
			patch("frappe.get_cached_value", side_effect=cached),
			patch("frappe.get_all", side_effect=get_all),
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch.object(mapping, "resolve_mapped_ledgers", side_effect=mapped),
			patch.object(mapping, "assert_gst_ledgers"),
			patch.object(mapping, "resolve_godown", return_value=""),
			patch.object(PI, "_assert_purchase_ledgers"),
			patch.object(PI, "_queue_missing_masters", return_value=[]),
			patch.object(stock_masters, "resolve_stock_item", side_effect=lambda code: (code, "Nos")),
			patch(
				"tally_connector.tally_connector.sync.masters.resolve_party_ledger_name", return_value="Party"
			),
		):
			return PI.build_purchase_invoice_payload(pi, frappe._dict(tally_company="T"))

	def lines(self, payload):
		return (
			{l["item_code"]: l["amount"] for l in payload["inventory_lines"]},
			{l["ledger"]: l["amount"] for l in payload["ledger_lines"]},
		)

	def assertBalanced(self, payload):
		total = sum(l["amount"] for l in payload["inventory_lines"]) + sum(
			l["amount"] for l in payload["ledger_lines"]
		)
		self.assertAlmostEqual(total, payload["party_amount"], places=2)

	def test_real_pi_ties_to_its_gl(self):
		payload = self.build()
		stock, ledgers = self.lines(payload)
		self.assertEqual(stock, {"SPK-B": 1063.64, "SPK-N": 106.35})
		self.assertEqual(ledgers, {"Freight Inward": -50.0, "Input Tax": 55.0, "Rounded Off": 0.01})
		self.assertBalanced(payload)
		self.assertAlmostEqual(payload["inventory_lines"][0]["rate"], 106.364)

	def test_reads_only_this_vouchers_live_entries(self):
		self.build()
		self.assertEqual(
			self.sle_filters, {"voucher_type": "Purchase Invoice", "voucher_no": "PI-1", "is_cancelled": 0}
		)

	def test_valuation_and_total_alone_leaves_no_ledger_line(self):
		rows = [row("R1", "A", 100.0)]
		payload = self.build(
			rows,
			taxes=[tax("Valuation and Total", 18)],
			total=118.0,
			sle=[{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 118.0}],
		)
		self.assertEqual(self.lines(payload), ({"A": 118.0}, {}))

	def test_deducted_valuation_tax_goes_the_other_way(self):
		rows = [row("R1", "A", 100.0)]
		payload = self.build(
			rows,
			taxes=[tax("Valuation", 10, deduct=True)],
			total=100.0,
			sle=[{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 90.0}],
		)
		self.assertEqual(self.lines(payload), ({"A": 90.0}, {"Freight Inward": 10.0}))
		self.assertBalanced(payload)

	def test_no_valuation_tax_matches_the_old_payload(self):
		rows = [row("R1", "A", 100.0)]
		taxes = [tax("Total", 18, account="Tax")]
		sle = [{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 100.0}]
		new = self.build(rows, taxes=taxes, total=118.0, sle=sle)
		old = self.build(rows, taxes=taxes, total=118.0, perpetual=0)
		self.assertEqual(new, old)

	def test_not_perpetual_uses_row_amounts_and_skips_valuation_only(self):
		payload = self.build(
			perpetual=0, total=1174.99, taxes=[tax("Valuation", 50), tax("Total", 75, account="Tax")]
		)
		stock, ledgers = self.lines(payload)
		self.assertEqual(stock, {"SPK-B": 1000.0, "SPK-N": 99.99})
		self.assertEqual(ledgers, {"Input Tax": 75.0})

	def test_receipt_based_pi_uses_row_amounts(self):
		payload = self.build(
			update_stock=0, total=1174.99, taxes=[tax("Valuation", 50), tax("Total", 75, account="Tax")]
		)
		self.assertEqual(self.lines(payload)[0], {"SPK-B": 1000.0, "SPK-N": 99.99})

	def test_opening_and_internal_use_row_amounts(self):
		for extra in ({"is_opening": "Yes"}, {"is_internal_supplier": 1}):
			with self.subTest(extra=extra):
				payload = self.build(total=1174.99, taxes=[tax("Total", 75, account="Tax")], **extra)
				self.assertEqual(self.lines(payload)[0], {"SPK-B": 1000.0, "SPK-N": 99.99})

	def test_rejected_warehouse_entry_is_not_counted(self):
		sle = [
			*REAL_SLE,
			{"voucher_detail_no": "R1", "warehouse": "Rejected", "stock_value_difference": 999.0},
		]
		self.assertEqual(self.lines(self.build(sle=sle))[0]["SPK-B"], 1063.64)

	def test_several_entries_on_one_row_add_up(self):
		sle = [
			{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 1000.0},
			{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 63.64},
			REAL_SLE[1],
		]
		self.assertEqual(self.lines(self.build(sle=sle))[0]["SPK-B"], 1063.64)

	def test_landed_cost_added_later_stays_out(self):
		rows = [row("R1", "SPK-B", 1000.0, landed_cost_voucher_amount=200.0), row("R2", "SPK-N", 99.99)]
		sle = [{**REAL_SLE[0], "stock_value_difference": 1263.64}, REAL_SLE[1]]
		payload = self.build(rows, sle=sle)
		self.assertEqual(self.lines(payload)[0]["SPK-B"], 1063.64)
		self.assertBalanced(payload)

	def test_row_with_no_entry_refused(self):
		with self.assertRaisesRegex(MappingError, "no Stock Ledger Entry"):
			self.build(sle=REAL_SLE[:1])

	def test_stock_that_does_not_tie_refused(self):
		sle = [{**REAL_SLE[0], "stock_value_difference": 1500.0}, REAL_SLE[1]]
		with self.assertRaisesRegex(MappingError, "does not balance"):
			self.build(sle=sle)

	def test_batches_split_the_stock_value(self):
		rows = [row("R1", "B", 1000.0)]
		sle = [{"voucher_detail_no": "R1", "warehouse": "W", "stock_value_difference": 1063.64}]
		captured = {}

		def batches(r, pi, qty, amount):
			captured["amount"] = amount
			return []

		with patch.object(PI, "_row_batches", side_effect=batches):
			self.build(rows, taxes=[tax("Valuation", 63.64)], sle=sle, total=1000.0)
		self.assertEqual(captured["amount"], 1063.64)
