# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
parse_vouchers against a real TallyPrime 7.1 response (POC Test Company, 2026-09-01..2026-10-21),
captured with the production request build_payment_vouchers_export_xml.

Expected values were read from the raw XML independently of the parser, so these tests check the parser against Tally, not against itself.
Known gaps are @unittest.expectedFailure: they turn into "unexpected success" once fixed.
"""

import dataclasses
import os
import unittest
from types import SimpleNamespace

from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.sync.payment_inbound import _split_entries, build_payment_entry
from tally_connector.tally_connector.xml_builder import build_payment_vouchers_export_xml
from tally_connector.tally_connector.xml_reader import parse_vouchers

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
GUID_PREFIX = "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-"


def _read(name: str) -> str:
	with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
		return f.read()


RESPONSE = _read("payment_vouchers_20260901_20261021_response.xml")
REQUEST = _read("payment_vouchers_20260901_20261021_request.xml")


class TestPaymentVoucherParse(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.records = parse_vouchers(RESPONSE)
		cls.by_number = {r.voucher_number: r for r in cls.records}

	def entries(self, number):
		return [
			(e.ledger, e.amount, [(b.name, b.bill_type, b.amount) for b in e.bills])
			for e in self.by_number[number].entries
		]

	def test_request_fixture_is_the_production_request(self):
		# Guards the AllLedgerEntries FETCH: a builder change shows up here first.
		self.assertEqual(
			build_payment_vouchers_export_xml("POC Test Company", "2026-09-01", "2026-10-21"), REQUEST
		)
		self.assertIn("<FETCH>AllLedgerEntries</FETCH>", REQUEST)

	def test_every_voucher_parsed_despite_illegal_char_refs(self):
		self.assertIn("&#4;", RESPONSE)
		self.assertEqual(RESPONSE.count("<VOUCHER "), 17)
		self.assertEqual(len(self.records), 17)
		self.assertEqual(len({r.guid for r in self.records}), 17)

	def test_simple_payment_header(self):
		v = self.by_number["41"]
		self.assertEqual(v.guid, GUID_PREFIX + "00000042")
		self.assertEqual(v.masterid, "66")
		self.assertEqual(v.alter_id, "90")
		self.assertEqual(v.voucher_type, "Payment")
		self.assertEqual(v.date, "2026-10-21")
		self.assertEqual(v.party_ledger, "Abc Supplier")
		self.assertFalse(v.is_cancelled)
		self.assertFalse(v.is_optional)

	def test_simple_payment_entries_debit_positive(self):
		# Tally AMOUNT -178.00 (debit) on the party, 178.00 (credit) on Cash.
		self.assertEqual(
			self.entries("41"),
			[("Abc Supplier", 178.0, [("A11-T1B2", "Agst Ref", 178.0)]), ("Cash", -178.0, [])],
		)

	def test_bank_line_empty_bill_allocation_is_dropped(self):
		# Tally sends an empty BILLALLOCATIONS.LIST on the Cash line; it must not become a bill.
		cash = next(e for e in self.by_number["41"].entries if e.ledger == "Cash")
		self.assertEqual(cash.bills, ())

	def test_back_dated_voucher_keeps_its_own_date(self):
		self.assertEqual(self.by_number["42"].date, "2026-10-16")
		self.assertEqual(
			self.entries("42"),
			[("Abc Supplier", 130.0, [("PINV-26-00006", "Agst Ref", 130.0)]), ("Cash", -130.0, [])],
		)

	def test_multi_party_voucher(self):
		# One Cash line paying two suppliers.
		self.assertEqual(
			self.entries("36"),
			[
				("Supplier 1", 260.0, [("1212", "Agst Ref", 260.0)]),
				("Abc Supplier", 240.0, [("PINV-26-00005", "Agst Ref", 240.0)]),
				("Cash", -500.0, []),
			],
		)

	def test_advance_bill_type(self):
		self.assertEqual(
			self.entries("31"),
			[("SPIKE Supplier BW", 400.0, [("PO-003", "Advance", 400.0)]), ("SPIKE Bank", -400.0, [])],
		)

	def test_cancelled_voucher_has_no_entries(self):
		v = self.by_number["23"]
		self.assertTrue(v.is_cancelled)
		self.assertEqual(v.entries, ())

	def test_remote_id_is_tallys_guid_not_ours(self):
		# Voucher 7 was created by the connector with REMOTEID "ERPNEXT-…" , yet Tally
		# exports REMOTEID = GUID. The inbound guard on an "ERPNEXT-" prefix can never fire.
		v = self.by_number["7"]
		self.assertEqual(v.remote_id, v.guid)
		self.assertFalse(v.remote_id.startswith("ERPNEXT-"))

	def test_on_account_bill_is_kept(self):
		# An On Account allocation has a BILLTYPE but no NAME.
		party = next(e for e in self.by_number["7"].entries if e.ledger == "Abc Supplier")
		self.assertEqual([(b.bill_type, b.amount) for b in party.bills], [("On Account", 600.0)])

	def bills(self, number, ledger):
		entry = next(e for e in self.by_number[number].entries if e.ledger == ledger)
		return list(entry.bills)

	def test_signed_amount_is_debit_positive_like_the_entry(self):
		# Tally: bill AMOUNT -178.00 on the party debit; the entry itself is +178.
		(bill,) = self.bills("41", "Abc Supplier")
		self.assertEqual((bill.amount, bill.signed_amount), (178.0, 178.0))
		party = next(e for e in self.by_number["41"].entries if e.ledger == "Abc Supplier")
		self.assertEqual(bill.signed_amount, party.amount)

	def test_bill_date_is_the_settled_bills_date_not_the_vouchers(self):
		# Voucher 42 is dated 16-Oct but settles PINV-26-00006 dated 30-Sep (BILLDATE 20260930).
		(bill,) = self.bills("42", "Abc Supplier")
		self.assertEqual(self.by_number["42"].date, "2026-10-16")
		self.assertEqual(bill.bill_date, "2026-09-30")

	def test_each_bill_of_a_multi_party_voucher_has_its_own_date(self):
		self.assertEqual([b.bill_date for b in self.bills("36", "Supplier 1")], ["2026-09-30"])
		self.assertEqual([b.bill_date for b in self.bills("36", "Abc Supplier")], ["2026-09-30"])
		self.assertEqual([b.bill_date for b in self.bills("38", "Abc Supplier")], ["2026-10-08"])

	def test_on_account_bill_has_no_date_but_keeps_its_sign(self):
		(bill,) = self.bills("7", "Abc Supplier")
		self.assertEqual(bill.bill_date, "")
		self.assertEqual((bill.amount, bill.signed_amount), (600.0, 600.0))


class TestInboundBillTypeGate(unittest.TestCase):
	"""build_payment_entry rejects non-Agst-Ref payments before it touches the database."""

	@classmethod
	def setUpClass(cls):
		cls.by_number = {r.voucher_number: r for r in parse_vouchers(RESPONSE)}
		cls.settings = SimpleNamespace(tally_company="POC Test Company", erpnext_company="Any Company")

	def test_on_account_payment_names_the_real_reason(self):
		with self.assertRaisesRegex(MappingError, "On Account"):
			build_payment_entry(self.by_number["7"], self.settings)

	def test_advance_payment_names_the_real_reason(self):
		with self.assertRaisesRegex(MappingError, "Advance"):
			build_payment_entry(self.by_number["31"], self.settings)


class TestInboundPartyCheck(unittest.TestCase):
	"""_split_entries: the debited ledger must be the party Tally names on the voucher."""

	@classmethod
	def setUpClass(cls):
		cls.voucher = {r.voucher_number: r for r in parse_vouchers(RESPONSE)}["41"]  # party Abc Supplier

	def test_a_matching_party_passes_and_returns_the_two_legs(self):
		party, bank = _split_entries(self.voucher)
		self.assertEqual((party.ledger, bank.ledger), ("Abc Supplier", "Cash"))

	def test_a_voucher_naming_a_different_party_is_refused(self):
		other = dataclasses.replace(self.voucher, party_ledger="Cash")
		with self.assertRaisesRegex(MappingError, "names 'Cash' as the party"):
			_split_entries(other)

	def test_stray_spaces_in_the_name_do_not_cause_a_refusal(self):
		_split_entries(dataclasses.replace(self.voucher, party_ledger="  Abc Supplier "))

	def test_a_voucher_with_no_party_name_is_not_refused_for_it(self):
		_split_entries(dataclasses.replace(self.voucher, party_ledger=""))

	def test_every_simple_payment_in_the_fixture_passes(self):
		simple = [
			v
			for v in parse_vouchers(RESPONSE)
			if len([e for e in v.entries if e.amount > 0]) == 1
			and len([e for e in v.entries if e.amount < 0]) == 1
		]
		self.assertEqual(len(simple), 15)
		for v in simple:
			_split_entries(v)


if __name__ == "__main__":
	unittest.main()
