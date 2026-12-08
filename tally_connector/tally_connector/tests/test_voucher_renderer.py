# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
B1.1 golden tests: voucher_renderer must write the same bytes the hand-written builders wrote.

The expectations are files captured before the renderer existed (tests/fixtures/golden):
the requests really sent to TallyPrime (read from the dev site's Sync Logs) and 13 synthetic
cases produced by the old builders. Nothing here recomputes an expectation with the code under test.
"""

import glob
import json
import os
import unittest

from tally_connector.tally_connector import voucher_model as M
from tally_connector.tally_connector import voucher_renderer as R
from tally_connector.tally_connector.xml_builder import (
	build_payment_voucher_xml,
	build_purchase_voucher_xml,
	build_voucher_cancel_xml,
	purchase_voucher,
)

GOLDEN = os.path.join(os.path.dirname(__file__), "fixtures", "golden")


def read(path):
	with open(path, encoding="utf-8", newline="") as f:
		return f.read()


def purchase_from_kwargs(*, company, **kw):
	"""kwargs of the old build_purchase_voucher_xml -> model, through the production adapter (B1.2)."""
	return purchase_voucher(**kw)


def payment_from_kwargs(*, company, date, party_ledger, cash_ledger, amount, narration, remote_id=""):
	return M.TallyVoucher(
		voucher_type="Payment",
		date=date,
		narration=narration,
		party_ledger=party_ledger,
		remote_id=remote_id,
		view=M.ACCOUNTING_VIEW,
		ledger_lines=(M.LedgerLine(party_ledger, amount, is_party=True), M.LedgerLine(cash_ledger, -amount)),
	)


def render_case(case):
	kw = dict(case["kwargs"])
	if case["builder"] == "purchase":
		return R.render_import(purchase_from_kwargs(**kw), kw["company"])
	if case["builder"] == "payment":
		return R.render_import(payment_from_kwargs(**kw), kw["company"])
	cancel = M.VoucherCancel(
		master_id=kw["master_id"],
		voucher_type=kw.get("voucher_type", "Payment"),
		remote_id=kw.get("remote_id", ""),
	)
	return R.render_cancel(cancel, kw["company"])


CASES = json.loads(read(os.path.join(GOLDEN, "synthetic_cases.json")))


class TestSyntheticGolden(unittest.TestCase):
	def test_every_case_is_byte_identical(self):
		self.assertEqual(len(CASES), 13)
		for case in CASES:
			with self.subTest(case["name"]):
				self.assertEqual(render_case(case), case["expected"])

	def test_the_cases_cover_the_branches(self):
		kinds = {c["builder"] for c in CASES}
		self.assertEqual(kinds, {"purchase", "payment", "cancel"})
		blob = "".join(c["expected"] for c in CASES)
		for needle in (
			"Item Invoice",
			"Accounting Invoice",
			"<REFERENCEDATE>",
			"Cold Store",
			"Main Location",
			"&amp;",
			"&quot;",
			"&lt;",
		):
			self.assertIn(needle, blob)


class TestPurchaseWrapperGolden(unittest.TestCase):
	def test_build_purchase_voucher_xml_still_returns_the_old_bytes(self):
		cases = [c for c in CASES if c["builder"] == "purchase"]
		self.assertEqual(len(cases), 8)
		for case in cases:
			with self.subTest(case["name"]):
				self.assertEqual(build_purchase_voucher_xml(**case["kwargs"]), case["expected"])

	def test_the_purchase_invoice_path_renders_every_real_payload_to_the_stored_request(self):
		from tally_connector.tally_connector.sync.purchase_invoice import purchase_voucher_from_payload

		for path in sorted(glob.glob(os.path.join(GOLDEN, "real_*.xml"))):
			payload = json.loads(read(path[:-4] + ".payload.json"))
			if payload.get("operation") == "cancel":
				continue
			with self.subTest(os.path.basename(path)):
				out = R.render_import(purchase_voucher_from_payload(payload), payload["company"])
				self.assertEqual(out, read(path))

	def test_the_model_amounts_follow_one_convention(self):
		v = purchase_voucher(
			date="2026-11-01",
			party_ledger="P",
			party_amount=118,
			bill_ref="B",
			narration="n",
			inventory_lines=[
				{"item_name": "I", "qty": 1, "unit": "Nos", "rate": 100, "amount": 100, "ledger": "Buy"}
			],
			ledger_lines=[{"ledger": "GST", "amount": 18}],
		)
		party = v.ledger_lines[0]
		self.assertEqual((party.ledger, party.amount, party.is_party), ("P", -118, True))
		self.assertEqual(party.bills[0].amount, -118)
		self.assertEqual(v.ledger_lines[1].amount, 18)
		self.assertEqual(v.inventory_lines[0].amount, 100)
		self.assertEqual(
			sum(l.amount for l in v.ledger_lines) + sum(l.amount for l in v.inventory_lines),
			0,
			"debits = credits",
		)


class TestPaymentAndCancelWrappersGolden(unittest.TestCase):
	def test_payment_and_cancel_builders_still_return_the_old_bytes(self):
		fns = {"payment": build_payment_voucher_xml, "cancel": build_voucher_cancel_xml}
		cases = [c for c in CASES if c["builder"] in fns]
		self.assertEqual(len(cases), 5)
		for case in cases:
			with self.subTest(case["name"]):
				self.assertEqual(fns[case["builder"]](**case["kwargs"]), case["expected"])

	def test_a_cancel_without_a_master_id_is_still_refused(self):
		with self.assertRaises(ValueError):
			build_voucher_cancel_xml(company="Co", master_id="")

	def test_a_payment_with_a_bad_date_is_still_refused(self):
		with self.assertRaises(ValueError):
			build_payment_voucher_xml(
				company="Co", date="31/12/2026", party_ledger="P", cash_ledger="Cash", amount=1, narration="n"
			)


class TestRealRequestsGolden(unittest.TestCase):
	def test_every_request_really_sent_to_tally_is_reproduced(self):
		files = sorted(glob.glob(os.path.join(GOLDEN, "real_*.xml")))
		self.assertEqual(len(files), 8)
		for path in files:
			with self.subTest(os.path.basename(path)):
				payload = json.loads(read(path[:-4] + ".payload.json"))
				if payload.get("operation") == "cancel":
					out = R.render_cancel(
						M.VoucherCancel(payload["master_id"], "Purchase", payload["remote_id"]),
						payload["company"],
					)
				else:
					keys = (
						"company date party_ledger party_amount bill_ref narration remote_id "
						"supplier_invoice_no supplier_invoice_date inventory_lines ledger_lines"
					).split()
					out = R.render_import(
						purchase_from_kwargs(**{k: payload[k] for k in keys}), payload["company"]
					)
				self.assertEqual(out, read(path))


class TestRefusals(unittest.TestCase):
	def voucher(self, **kw):
		args = dict(voucher_type="Purchase", date="2026-11-01", narration="n", party_ledger="P")
		return M.TallyVoucher(**{**args, **kw})

	def test_a_gst_header_on_an_accounting_view_is_refused_not_dropped(self):
		with self.assertRaises(NotImplementedError):
			R.render_import(
				self.voucher(view=M.ACCOUNTING_VIEW, gst=M.GstHeader(party_gstin="09AAACA1111A1ZQ")), "Co"
			)

	def test_the_gst_header_on_an_invoice(self):
		# The tags and order of a client's own Debit Note; Tally keeps them as sent.
		header = M.GstHeader(
			registration_type="Regular",
			state="Dadra & Nagar Haveli and Daman & Diu",
			country="India",
			party_gstin="26AAACZ1234K1ZZ",
			place_of_supply="Maharashtra",
		)
		xml = R.render_import(self.voucher(gst=header), "Co")
		expected = [
			"GSTREGISTRATIONTYPE>Regular<",
			"STATENAME>Dadra &amp; Nagar Haveli and Daman &amp; Diu<",
			"COUNTRYOFRESIDENCE>India<",
			"PARTYGSTIN>26AAACZ1234K1ZZ<",
			"PLACEOFSUPPLY>Maharashtra<",
		]
		positions = [xml.index(tag) for tag in expected]
		self.assertEqual(positions, sorted(positions))
		self.assertLess(xml.index("PLACEOFSUPPLY>"), xml.index("<ISINVOICE>"))

	def test_an_empty_header_writes_nothing(self):
		self.assertEqual(
			R.render_import(self.voucher(gst=M.GstHeader()), "Co"), R.render_import(self.voucher(), "Co")
		)

	def test_stock_lines_in_an_accounting_view_are_refused(self):
		stock = M.InventoryLine("I", 1, "Nos", 1, 1, "P")
		with self.assertRaises(NotImplementedError):
			R.render_import(self.voucher(view=M.ACCOUNTING_VIEW, inventory_lines=(stock,)), "Co")

	def test_a_cancel_needs_a_master_id(self):
		with self.assertRaises(ValueError):
			R.render_cancel(M.VoucherCancel(master_id="  "), "Co")

	def test_a_missing_date_is_refused(self):
		with self.assertRaises(ValueError):
			R.render_import(self.voucher(date=""), "Co")


class TestModelDrivenOutput(unittest.TestCase):
	"""What the model controls, beyond the golden bytes."""

	def test_the_party_line_is_written_before_other_ledger_lines_whatever_the_order_given(self):
		v = M.TallyVoucher(
			"Purchase",
			"2026-11-01",
			"n",
			"P",
			ledger_lines=(
				M.LedgerLine("Tax", 18),
				M.LedgerLine("P", -118, is_party=True, bills=(M.BillAllocation("B", -118),)),
			),
		)
		xml = R.render_import(v, "Co")
		self.assertLess(xml.index("<LEDGERNAME>P</LEDGERNAME>"), xml.index("<LEDGERNAME>Tax</LEDGERNAME>"))

	def test_a_credit_line_keeps_the_yes_flag_and_a_positive_amount_in_an_invoice_view(self):
		v = M.TallyVoucher("Purchase", "2026-11-01", "n", "P", ledger_lines=(M.LedgerLine("TDS", -10),))
		xml = R.render_import(v, "Co")
		self.assertIn(
			"<LEDGERNAME>TDS</LEDGERNAME>\n\t\t\t\t\t\t\t<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>\n\t\t\t\t\t\t\t<AMOUNT>10.00</AMOUNT>",
			xml,
		)

	def test_a_party_with_several_bills_writes_each(self):
		line = M.LedgerLine(
			"P",
			-100,
			is_party=True,
			bills=(M.BillAllocation("A", -40), M.BillAllocation("B", -60, "Agst Ref")),
		)
		xml = R.render_import(M.TallyVoucher("Purchase", "2026-11-01", "n", "P", ledger_lines=(line,)), "Co")
		self.assertIn(
			"<NAME>A</NAME>\n\t\t\t\t\t\t\t\t<BILLTYPE>New Ref</BILLTYPE>\n\t\t\t\t\t\t\t\t<AMOUNT>40.00</AMOUNT>",
			xml,
		)
		self.assertIn(
			"<NAME>B</NAME>\n\t\t\t\t\t\t\t\t<BILLTYPE>Agst Ref</BILLTYPE>\n\t\t\t\t\t\t\t\t<AMOUNT>60.00</AMOUNT>",
			xml,
		)


if __name__ == "__main__":
	unittest.main()
