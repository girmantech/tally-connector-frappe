# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""B1: the voucher model and its one Dr/Cr rule."""

import dataclasses
import unittest

from tally_connector.tally_connector import voucher_model as M


class TestTallyAmount(unittest.TestCase):
	def test_a_debit_is_written_negative_and_a_credit_positive(self):
		self.assertEqual(M.tally_amount(100), "-100.00")
		self.assertEqual(M.tally_amount(-118), "118.00")
		self.assertEqual(M.tally_amount(0.5), "-0.50")

	def test_rounding_is_symmetric(self):
		self.assertEqual(M.tally_amount(12345.678), "-12345.68")
		self.assertEqual(M.tally_amount(-12345.678), "12345.68")

	def test_a_zero_never_carries_a_sign_in_an_invoice_view(self):
		for zero in (0, 0.0, -0.0):
			self.assertEqual(M.tally_amount(zero), "0.00")
			self.assertEqual(M.tally_amount(zero, view=M.INVOICE_VIEW), "0.00")

	def test_the_accounting_view_keeps_the_plain_sign_of_a_zero(self):
		self.assertEqual(M.tally_amount(0, view=M.ACCOUNTING_VIEW), "-0.00")
		self.assertEqual(M.tally_amount(-0.0, view=M.ACCOUNTING_VIEW), "0.00")

	def test_a_tiny_amount_rounds_but_keeps_its_sign(self):
		self.assertEqual(M.tally_amount(0.004), "-0.00")


class TestDeemedPositive(unittest.TestCase):
	def line(self, amount, party=False):
		return M.LedgerLine("L", amount, is_party=party)

	def test_invoice_view_is_yes_everywhere_except_the_party(self):
		for amount in (100, -100, 0):
			self.assertEqual(M.deemed_positive(self.line(amount)), "Yes")
		self.assertEqual(M.deemed_positive(self.line(-118, party=True)), "No")

	def test_accounting_view_follows_the_side(self):
		self.assertEqual(M.deemed_positive(self.line(100), view=M.ACCOUNTING_VIEW), "Yes")
		self.assertEqual(M.deemed_positive(self.line(-100), view=M.ACCOUNTING_VIEW), "No")


class TestVoucher(unittest.TestCase):
	def voucher(self, **kw):
		args = dict(voucher_type="Purchase", date="2026-11-01", narration="n", party_ledger="P")
		return M.TallyVoucher(**{**args, **kw})

	def test_defaults(self):
		v = self.voucher()
		self.assertEqual((v.view, v.action, v.remote_id), (M.INVOICE_VIEW, "Create", ""))
		self.assertTrue(v.is_invoice)
		self.assertEqual(v.ledger_lines, ())
		self.assertIsNone(v.gst)

	def test_entry_mode_depends_on_stock_lines(self):
		self.assertEqual(self.voucher().entry_mode, "Accounting Invoice")
		stock = M.InventoryLine("I", 1, "Nos", 10, 10, "Purchase")
		self.assertEqual(self.voucher(inventory_lines=(stock,)).entry_mode, "Item Invoice")

	def test_the_accounting_view_is_not_an_invoice(self):
		self.assertFalse(self.voucher(view=M.ACCOUNTING_VIEW).is_invoice)

	def test_a_voucher_is_immutable(self):
		with self.assertRaises(dataclasses.FrozenInstanceError):
			self.voucher().narration = "x"

	def test_the_model_does_not_depend_on_xml_or_frappe(self):
		source = open(M.__file__, encoding="utf-8").read()
		self.assertNotIn("import frappe", source)
		self.assertNotIn("xml_builder", source)


if __name__ == "__main__":
	unittest.main()
