# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A4.2: read a voucher back from Tally after a push and compare it with what was sent.

Expected values were read from the raw XML of two real Purchase vouchers exported from
POC Test Company (fixtures/purchase_vouchers_adv5_response.xml, from the standalone app's
spike artifacts) and of a request the connector really sent (fixtures/pi_request_tsl00050.xml),
not from the parser. NOT live-verified: a Payment voucher shape.
"""

import os
import unittest
from decimal import Decimal
from types import SimpleNamespace

from tally_connector.tally_connector.sync import readback as R
from tally_connector.tally_connector.tally_client import TallyResponse

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _read(name):
	with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
		return f.read()


EXPORT = _read("purchase_vouchers_adv5_response.xml")
REAL_REQUEST = _read("pi_request_tsl00050.xml")


class Client:
	"""post_xml answers one scripted TallyResponse."""

	def __init__(self, response):
		self.response = response
		self.sent = []

	def post_xml(self, xml, timeout=None):
		self.sent.append(xml)
		return self.response


def ok(xml):
	return TallyResponse(ok=True, raw=xml)


def envelope(*vouchers):
	return f"<ENVELOPE><BODY><DATA><COLLECTION>{''.join(vouchers)}</COLLECTION></DATA></BODY></ENVELOPE>"


def voucher(mid="70", party="Abc Supplier", lines=(), items=1, cancelled="No", guid="G-1", alter="95"):
	rows = "".join(
		f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{n}</LEDGERNAME><AMOUNT>{a}</AMOUNT></ALLLEDGERENTRIES.LIST>"
		for n, a in lines
	)
	# The stock line of REAL_REQUEST as Tally exports it: no batch sent comes back as Primary Batch (live).
	stock = (
		"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Test Item 1</STOCKITEMNAME><BATCHALLOCATIONS.LIST>"
		"<GODOWNNAME>Main Location</GODOWNNAME><BATCHNAME>Primary Batch</BATCHNAME><AMOUNT>-100.00</AMOUNT>"
		"</BATCHALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>"
	) * items
	return (
		f'<VOUCHER REMOTEID="{guid}"><GUID>{guid}</GUID><PARTYLEDGERNAME>{party}</PARTYLEDGERNAME>'
		f'<ISCANCELLED>{cancelled}</ISCANCELLED><ALTERID TYPE="Number"> {alter}</ALTERID>'
		f'<MASTERID TYPE="Number"> {mid}</MASTERID>{stock}{rows}</VOUCHER>'
	)


# Totals of REAL_REQUEST, read off its XML: party 118.00, tax -18.00, purchase -100.00, one stock line.
GOOD_LINES = (("Abc Supplier", "118.00"), ("SPIKE Purchase", "-100.00"), ("Input IGST", "-18.00"))


class TestShapes(unittest.TestCase):
	def test_a_real_export_is_read_per_voucher(self):
		first = R.shape_from_export(EXPORT, "38")
		self.assertEqual(first.masterid, "38")
		self.assertEqual(first.guid, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-00000026")
		self.assertEqual(first.alter_id, "56")
		self.assertEqual(first.voucher_number, "4")
		self.assertEqual(first.party, "SPIKE Supplier BW")
		self.assertEqual(
			first.ledger_totals,
			{"SPIKE Supplier BW": Decimal("1000.00"), "SPIKE Purchase": Decimal("-1000.00")},
			"the party leg is counted once, not also from LEDGERENTRIES.LIST",
		)
		self.assertEqual(first.stock_lines, 1)
		self.assertFalse(first.is_cancelled)

		second = R.shape_from_export(EXPORT, "41")
		self.assertEqual(second.guid, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-00000029")
		self.assertEqual(second.alter_id, "59")
		self.assertEqual(second.ledger_totals["SPIKE Supplier BW"], Decimal("1000.00"))

	def test_an_id_that_is_not_in_the_export_gives_nothing(self):
		self.assertIsNone(R.shape_from_export(EXPORT, "999"))
		self.assertIsNone(R.shape_from_export(envelope()))

	def test_a_request_we_really_sent_is_read(self):
		sent = R.shape_from_request(REAL_REQUEST)
		self.assertEqual(sent.party, "Abc Supplier")
		self.assertEqual(
			sent.ledger_totals,
			{
				"Abc Supplier": Decimal("118.00"),
				"SPIKE Purchase": Decimal("-100.00"),
				"Input IGST": Decimal("-18.00"),
			},
			"stock-line postings count as ledger legs",
		)
		self.assertEqual(sent.stock_lines, 1)

	def test_a_request_that_is_not_a_voucher_gives_nothing(self):
		self.assertIsNone(R.shape_from_request("<ENVELOPE/>"))
		self.assertIsNone(R.shape_from_request(""))

	def test_two_stock_lines_to_one_ledger_add_up(self):
		xml = (
			"<ENVELOPE><VOUCHER><PARTYLEDGERNAME>P</PARTYLEDGERNAME>"
			"<LEDGERENTRIES.LIST><LEDGERNAME>P</LEDGERNAME><AMOUNT>30.00</AMOUNT></LEDGERENTRIES.LIST>"
			"<ALLINVENTORYENTRIES.LIST><ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>Buy</LEDGERNAME><AMOUNT>-10.00</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>"
			"<ALLINVENTORYENTRIES.LIST><ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>Buy</LEDGERNAME><AMOUNT>-20.00</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>"
			"</VOUCHER></ENVELOPE>"
		)
		shape = R.shape_from_request(xml)
		self.assertEqual(shape.ledger_totals["Buy"], Decimal("-30.00"))
		self.assertEqual(shape.stock_lines, 2)


class TestLivePaymentExport(unittest.TestCase):
	"""A Payment voucher posted by the connector's own builder to POC Test Company, 2026-11-01 (MASTERID 84)."""

	RESPONSE = _read("payment_voucher_readback_live_response.xml")
	REQUEST = _read("payment_voucher_readback_live_request.xml")

	def test_the_export_is_read(self):
		shape = R.shape_from_export(self.RESPONSE, "84")
		self.assertEqual(shape.party, "Abc Supplier")
		# Read off the raw XML: the party leg is negative (a debit), Cash positive.
		self.assertEqual(shape.ledger_totals, {"Abc Supplier": Decimal("-11.50"), "Cash": Decimal("11.50")})
		self.assertEqual(shape.guid, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-00000054")
		self.assertFalse(shape.is_cancelled)

	def test_an_empty_inventory_placeholder_is_not_a_stock_line(self):
		self.assertIn("<ALLINVENTORYENTRIES.LIST>", self.RESPONSE)
		self.assertNotIn("<STOCKITEMNAME>", self.RESPONSE)
		self.assertEqual(R.shape_from_export(self.RESPONSE, "84").stock_lines, 0)

	def test_what_the_builder_sent_matches_what_tally_holds(self):
		result = R.read_back(Client(ok(self.RESPONSE)), "POC Test Company", "84", self.REQUEST)
		self.assertEqual(result.state, R.MATCH, result.diffs)


class TestReadBack(unittest.TestCase):
	def read(self, response, request=REAL_REQUEST, mid="70", **kw):
		return R.read_back(Client(response), "POC Test Company", mid, request, **kw)

	def test_what_was_sent_is_what_tally_holds(self):
		result = self.read(ok(envelope(voucher(lines=GOOD_LINES))))
		self.assertEqual(result.state, R.MATCH, result.diffs)
		self.assertEqual(result.shape.guid, "G-1")
		self.assertEqual(result.shape.alter_id, "95")

	def test_the_request_asks_for_exactly_that_voucher(self):
		client = Client(ok(envelope(voucher(lines=GOOD_LINES))))
		R.read_back(client, "POC Test Company", "70", REAL_REQUEST)
		self.assertIn("$MasterId = 70", client.sent[0])
		self.assertIn("<SVCURRENTCOMPANY>POC Test Company</SVCURRENTCOMPANY>", client.sent[0])
		self.assertIn("<FETCH>AllLedgerEntries</FETCH>", client.sent[0])

	def test_a_ledger_line_tally_dropped_is_a_mismatch(self):
		# The old "Cash ledger" case: CREATED 1, but a leg is missing.
		lines = tuple(x for x in GOOD_LINES if x[0] != "Input IGST")
		result = self.read(ok(envelope(voucher(lines=lines))))
		self.assertEqual(result.state, R.MISMATCH)
		self.assertEqual(result.diffs, ["ledger 'Input IGST': sent -18.00, missing in Tally"])

	def test_a_wrong_amount_is_a_mismatch(self):
		lines = (("Abc Supplier", "118.36"), GOOD_LINES[1], GOOD_LINES[2])  # the re-save rewrite seen live
		result = self.read(ok(envelope(voucher(lines=lines))))
		self.assertEqual(result.diffs, ["ledger 'Abc Supplier': sent 118.00, Tally has 118.36"])

	def test_a_flipped_sign_is_a_mismatch(self):
		lines = (GOOD_LINES[0], GOOD_LINES[1], ("Input IGST", "18.00"))
		self.assertEqual(self.read(ok(envelope(voucher(lines=lines)))).state, R.MISMATCH)

	def test_an_extra_ledger_is_a_mismatch(self):
		lines = (*GOOD_LINES, ("Cash", "5.00"))
		result = self.read(ok(envelope(voucher(lines=lines))))
		self.assertEqual(result.diffs, ["ledger 'Cash': not sent, Tally has 5.00"])

	def test_a_different_party_is_a_mismatch(self):
		result = self.read(ok(envelope(voucher(party="Someone Else", lines=GOOD_LINES))))
		self.assertEqual(result.diffs, ["party: sent 'Abc Supplier', Tally has 'Someone Else'"])

	def test_names_compare_as_tally_reads_them(self):
		# Live, a client's Tally: the ledger is 'Prason  Foods' (two spaces), ERPNext sent 'Prason Foods';
		# Tally posted to its own ledger, so the voucher is what was sent.
		lines = (("abc  SUPPLIER", "118.00"), GOOD_LINES[1], GOOD_LINES[2])
		result = self.read(ok(envelope(voucher(party="abc  SUPPLIER", lines=lines))))
		self.assertEqual(result.state, R.MATCH, result.diffs)

	def test_names_that_are_one_ledger_to_tally_add_up(self):
		sent = R.VoucherShape(
			party="A", ledger_totals={"Sales GST": Decimal("10"), "sales  gst": Decimal("5")}
		)
		found = R.VoucherShape(party="a", ledger_totals={"Sales GST": Decimal("15")})
		self.assertEqual(R.compare(sent, found), [])
		found = R.VoucherShape(party="a", ledger_totals={"Sales GST": Decimal("10")})
		self.assertEqual(R.compare(sent, found), ["ledger 'Sales GST': sent 15, Tally has 10"])

	def test_another_voucher_type_is_a_mismatch(self):
		sent = R.VoucherShape(party="A", voucher_type="SPIKE Purchase")
		found = R.VoucherShape(party="A", voucher_type="Purchase")
		self.assertEqual(
			R.compare(sent, found), ["voucher type: sent 'SPIKE Purchase', Tally has 'Purchase'"]
		)
		self.assertEqual(R.compare(sent, R.VoucherShape(party="A", voucher_type="SPIKE Purchase")), [])

	def test_an_export_without_a_type_is_not_a_difference(self):
		self.assertEqual(R.compare(R.VoucherShape(voucher_type="Purchase"), R.VoucherShape()), [])

	def test_the_type_is_read_from_both_sides(self):
		"""From the raw XML of a real request (TSL-00050) and two real exports."""
		self.assertEqual(R.shape_from_request(REAL_REQUEST).voucher_type, "Purchase")
		self.assertEqual(R.shape_from_export(EXPORT, "38").voucher_type, "Purchase")
		live = _read("payment_voucher_readback_live_response.xml")
		self.assertEqual(R.shape_from_export(live).voucher_type, "Payment")

	def test_a_missing_stock_line_is_a_mismatch(self):
		result = self.read(ok(envelope(voucher(items=0, lines=GOOD_LINES))))
		self.assertEqual(
			result.diffs,
			[
				"stock lines: sent 1, Tally has 0",
				"stock 'Test Item 1' batch 'Primary Batch' in 'Main Location': sent -100.00, missing in Tally",
			],
		)

	def test_all_differences_are_listed_together(self):
		result = self.read(ok(envelope(voucher(party="X", items=0, lines=(GOOD_LINES[0],)))))
		self.assertEqual(len(result.diffs), 5)

	def test_a_voucher_marked_cancelled_is_a_mismatch(self):
		result = self.read(ok(envelope(voucher(cancelled="Yes", lines=GOOD_LINES))))
		self.assertEqual(result.state, R.MISMATCH)
		self.assertIn("cancelled", result.diffs[0])

	def test_an_empty_collection_means_the_voucher_is_not_there(self):
		result = self.read(ok(envelope()))
		self.assertEqual(result.state, R.MISSING)
		self.assertIn("MASTERID 70", result.detail)

	def test_a_voucher_with_another_masterid_is_not_trusted(self):
		self.assertEqual(self.read(ok(envelope(voucher(mid="71", lines=GOOD_LINES)))).state, R.MISSING)

	def test_no_answer_is_unavailable_and_says_whether_it_was_transient(self):
		down = TallyResponse(ok=False, raw="", error="Timeout reaching Tally", error_kind="transient")
		result = self.read(down)
		self.assertEqual((result.state, result.transient), (R.UNAVAILABLE, True))
		bad = TallyResponse(ok=False, raw="", error="HTTP 401", error_kind="auth")
		self.assertEqual((self.read(bad).state, self.read(bad).transient), (R.UNAVAILABLE, False))

	def test_a_cut_off_or_garbled_reply_is_unavailable_not_missing(self):
		# "No voucher" must only be believed when the reply is whole.
		cut = ok("<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><MASTERID> 70</MASTERID>")
		self.assertEqual(self.read(cut).state, R.UNAVAILABLE)
		self.assertEqual(self.read(ok("Gateway Timeout")).state, R.UNAVAILABLE)
		self.assertEqual(self.read(ok("")).state, R.UNAVAILABLE)

	def test_an_unreadable_request_is_unavailable(self):
		result = self.read(ok(envelope(voucher(lines=GOOD_LINES))), request="not xml")
		self.assertEqual(result.state, R.UNAVAILABLE)

	def test_after_a_cancel_the_voucher_must_be_marked_cancelled(self):
		cancelled = voucher(cancelled="Yes", party="", lines=(), items=0)
		self.assertEqual(self.read(ok(envelope(cancelled)), request="", cancelled=True).state, R.MATCH)
		live = voucher(lines=GOOD_LINES)
		result = self.read(ok(envelope(live)), request="", cancelled=True)
		self.assertEqual(result.state, R.MISMATCH)
		self.assertIn("still shows the voucher as live", result.diffs[0])
		self.assertEqual(self.read(ok(envelope()), request="", cancelled=True).state, R.MISSING)

	def test_message_joins_the_differences(self):
		result = R.ReadBack(R.MISMATCH, ["a", "b"])
		self.assertEqual(result.message(), "a; b")
		self.assertEqual(R.ReadBack(R.MISSING, detail="gone").message(), "gone")


if __name__ == "__main__":
	unittest.main()
