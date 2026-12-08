# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
D1, D2: godown from the map, batches on a Purchase voucher, and their read-back.

Expected XML values are from a voucher posted to real TallyPrime and exported back
(fixtures/batches/s5_purchase_two_batches_request.xml and s5_purchase_export_response.xml):
LOT-A 3 Nos -300, LOT-B 2 Nos -200, MFDON 20261001, EXPIRYPERIOD sent as 1-Oct-2027.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector import voucher_model as VM
from tally_connector.tally_connector import voucher_renderer as VR
from tally_connector.tally_connector.sync import mapping
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync import readback as R
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.xml_builder import purchase_voucher

SPIKES = Path(__file__).parent / "fixtures" / "batches"


def voucher(**line):
	base = dict(item_name="I", qty=5, unit="Nos", rate=100, amount=500, ledger="P")
	return purchase_voucher(
		date="2026-11-01",
		party_ledger="S",
		party_amount=500,
		bill_ref="B",
		narration="n",
		remote_id="R",
		inventory_lines=[{**base, **line}],
	)


TWO = [
	{"batch": "LOT-A", "qty": 3, "amount": 300, "mfg_date": "2026-10-01", "expiry_date": "2027-10-01"},
	{"batch": "LOT-B", "qty": 2, "amount": 200, "mfg_date": "", "expiry_date": ""},
]


class TestRender(IntegrationTestCase):
	def test_no_batch_no_godown_is_as_before(self):
		xml = VR.render_import(voucher(), "Co")
		self.assertIn("<GODOWNNAME>Main Location</GODOWNNAME>", xml)
		self.assertNotIn("BATCHNAME", xml)
		self.assertEqual(xml.count("<BATCHALLOCATIONS.LIST>"), 1)

	def test_godown_from_the_line(self):
		self.assertIn(
			"<GODOWNNAME>Store &amp; 2</GODOWNNAME>", VR.render_import(voucher(godown="Store & 2"), "Co")
		)

	def test_two_batches(self):
		xml = VR.render_import(voucher(batches=TWO, godown="G2"), "Co")
		self.assertEqual(xml.count("<BATCHALLOCATIONS.LIST>"), 2)
		self.assertEqual(xml.count("<GODOWNNAME>G2</GODOWNNAME>"), 2)
		self.assertIn("<BATCHNAME>LOT-A</BATCHNAME>", xml)
		self.assertIn("<MFDON>20261001</MFDON>", xml)
		self.assertIn("<EXPIRYPERIOD>1-Oct-2027</EXPIRYPERIOD>", xml)
		self.assertIn("<AMOUNT>-300.00</AMOUNT>", xml)
		self.assertIn("<ACTUALQTY>3 Nos</ACTUALQTY>", xml)
		self.assertIn("<BILLEDQTY>2 Nos</BILLEDQTY>", xml)
		self.assertEqual(xml.count("<MFDON>"), 1)  # LOT-B has no dates
		self.assertEqual(xml.count("<EXPIRYPERIOD>"), 1)

	def test_the_line_total_stays_on_the_stock_line(self):
		xml = VR.render_import(voucher(batches=TWO), "Co")
		self.assertEqual(xml.count("<AMOUNT>-500.00</AMOUNT>"), 2)  # stock line and its ledger allocation
		self.assertIn("<ACTUALQTY>5 Nos</ACTUALQTY>", xml)

	def test_batch_name_is_escaped(self):
		xml = VR.render_import(voucher(batches=[{"batch": "A&B", "qty": 5, "amount": 500}]), "Co")
		self.assertIn("<BATCHNAME>A&amp;B</BATCHNAME>", xml)

	def test_a_stored_payload_from_before_still_renders(self):
		VR.render_import(voucher(), "Co")  # no godown or batches key
		self.assertIsInstance(VM.InventoryLine("I", 1, "Nos", 1, 1, "P").batches, tuple)


class TestGodownResolve(IntegrationTestCase):
	def test_no_warehouse_means_default(self):
		self.assertEqual(mapping.resolve_godown("", "Co"), "")

	def test_mapped_warehouse(self):
		with patch.object(mapping, "get_mapped_godown", return_value="G2"):
			self.assertEqual(mapping.resolve_godown("W", "Co"), "G2")

	def test_a_company_with_no_rows_stays_on_default(self):
		with (
			patch.object(mapping, "get_mapped_godown", return_value=""),
			patch("frappe.db.exists", return_value=None) as exists,
		):
			self.assertEqual(mapping.resolve_godown("W", "Co"), "")
		self.assertEqual(exists.call_args.args[1], {"tally_company": "Co"})

	def test_an_unmapped_warehouse_is_refused_once_mapping_started(self):
		with (
			patch.object(mapping, "get_mapped_godown", return_value=""),
			patch("frappe.db.exists", return_value="X"),
		):
			with self.assertRaisesRegex(MappingError, "not mapped"):
				mapping.resolve_godown("W", "Co")


class TestRowBatches(IntegrationTestCase):
	def run_it(
		self,
		row,
		update_stock=1,
		qty=5,
		amount=500,
		has_batch=1,
		entries=(),
		pr=None,
		dates=("2026-10-01", "2027-10-01"),
	):
		row = frappe._dict({"idx": 1, "item_code": "I", **row})
		pi = frappe._dict(update_stock=update_stock)

		real_value = frappe.db.get_value  # flt() reads its rounding method through this too

		def get_value(doctype, *args, **kw):
			if doctype == "Purchase Receipt Item":
				return pr
			return dates if doctype == "Batch" else real_value(doctype, *args, **kw)

		real_cached = frappe.get_cached_value  # flt() reads its rounding method through this

		def cached(doctype, *args, **kw):
			return has_batch if doctype == "Item" else real_cached(doctype, *args, **kw)

		with (
			patch("frappe.get_cached_value", side_effect=cached),
			patch("frappe.db.get_value", side_effect=get_value),
			patch("frappe.get_all", return_value=[frappe._dict(e) for e in entries]) as get_all,
		):
			result = PI._row_batches(row, pi, qty, amount)
		self.get_all = get_all
		return result

	def test_an_item_without_batches(self):
		self.assertEqual(self.run_it({}, has_batch=0), [])

	def test_bundle_with_two_batches(self):
		out = self.run_it(
			{"serial_and_batch_bundle": "B1"},
			entries=[{"batch_no": "A", "qty": 3}, {"batch_no": "B", "qty": 2}],
		)
		self.assertEqual([(b["batch"], b["qty"], b["amount"]) for b in out], [("A", 3, 300), ("B", 2, 200)])
		self.assertEqual((out[0]["mfg_date"], out[0]["expiry_date"]), ("2026-10-01", "2027-10-01"))
		self.assertEqual(self.get_all.call_args.kwargs["filters"], {"parent": "B1"})

	def test_outward_signs_in_a_bundle_are_taken_as_quantity(self):
		out = self.run_it({"serial_and_batch_bundle": "B1"}, entries=[{"batch_no": "A", "qty": -5}])
		self.assertEqual(out[0]["qty"], 5)

	def test_rounding_goes_to_the_last_batch(self):
		out = self.run_it(
			{"serial_and_batch_bundle": "B1"},
			qty=3,
			amount=100,
			entries=[{"batch_no": "A", "qty": 1}, {"batch_no": "B", "qty": 1}, {"batch_no": "C", "qty": 1}],
		)
		self.assertEqual([b["amount"] for b in out], [33.33, 33.33, 33.34])

	def test_the_same_batch_twice_is_one_line(self):
		out = self.run_it(
			{"serial_and_batch_bundle": "B1"},
			entries=[{"batch_no": "A", "qty": 2}, {"batch_no": "A", "qty": 3}],
		)
		self.assertEqual([(b["batch"], b["qty"]) for b in out], [("A", 5)])

	def test_batch_no_field(self):
		out = self.run_it({"batch_no": "A"})
		self.assertEqual([(b["batch"], b["qty"], b["amount"]) for b in out], [("A", 5, 500)])

	def test_no_batch_is_refused(self):
		with self.assertRaisesRegex(MappingError, "no batch was found"):
			self.run_it({})

	def test_a_serial_without_batch_is_refused(self):
		with self.assertRaisesRegex(MappingError, "serial number"):
			self.run_it({"serial_and_batch_bundle": "B1"}, entries=[{"batch_no": "", "qty": 5}])

	def test_quantities_that_do_not_add_up_are_refused(self):
		with self.assertRaisesRegex(MappingError, "add up to 4"):
			self.run_it({"serial_and_batch_bundle": "B1"}, entries=[{"batch_no": "A", "qty": 4}])

	def test_without_stock_update_the_receipt_row_is_read(self):
		out = self.run_it({"pr_detail": "PRI-1"}, update_stock=0, pr=(None, "PR-LOT"))
		self.assertEqual(out[0]["batch"], "PR-LOT")

	def test_without_stock_update_the_rows_own_batch_is_ignored(self):
		with self.assertRaisesRegex(MappingError, "no batch was found"):
			self.run_it({"batch_no": "A"}, update_stock=0)

	def test_part_of_a_one_batch_receipt_takes_that_batch(self):
		out = self.run_it(
			{"pr_detail": "PRI-1"}, update_stock=0, pr=("B1", None), entries=[{"batch_no": "A", "qty": 9}]
		)
		self.assertEqual([(b["batch"], b["qty"], b["amount"]) for b in out], [("A", 5, 500)])

	def test_part_of_a_receipt_row_with_only_a_batch_no(self):
		# qty is the row's, so the field form never mismatches: the billed part goes to that batch.
		out = self.run_it({"pr_detail": "PRI-1"}, update_stock=0, pr=(None, "PR-LOT"))
		self.assertEqual((out[0]["batch"], out[0]["qty"]), ("PR-LOT", 5))

	def test_part_of_a_multi_batch_receipt_is_refused(self):
		with self.assertRaisesRegex(MappingError, "multi-batch"):
			self.run_it(
				{"pr_detail": "PRI-1"},
				update_stock=0,
				pr=("B1", None),
				entries=[{"batch_no": "A", "qty": 4}, {"batch_no": "B", "qty": 5}],
			)

	def test_billing_more_than_the_receipt_batch_is_refused(self):
		# Rejected quantity billed: PR accepted 4 into the batch, the PI bills 5 (live, case D).
		with self.assertRaisesRegex(MappingError, "add up to 4"):
			self.run_it(
				{"pr_detail": "PRI-1"}, update_stock=0, pr=("B1", None), entries=[{"batch_no": "A", "qty": 4}]
			)

	def test_own_bundle_bigger_than_the_row_is_still_refused(self):
		with self.assertRaisesRegex(MappingError, "add up to 9"):
			self.run_it({"serial_and_batch_bundle": "B1"}, entries=[{"batch_no": "A", "qty": 9}])

	def test_a_batch_without_dates(self):
		out = self.run_it({"batch_no": "A"}, dates=(None, None))
		self.assertEqual((out[0]["mfg_date"], out[0]["expiry_date"]), ("", ""))


class TestAcceptedQuantity(IntegrationTestCase):
	"""Live figures: PR 8 accepted and 2 rejected gave a PI row of 10 ."""

	def check(self, billed, accepted=8.0, update_stock=0, pr_detail="PRI-1"):
		row = frappe._dict(idx=1, item_code="I", pr_detail=pr_detail)
		pi = frappe._dict(update_stock=update_stock)
		real_value = frappe.db.get_value  # flt() reads its rounding method through this too

		def get_value(doctype, *args, **kw):
			return accepted if doctype == "Purchase Receipt Item" else real_value(doctype, *args, **kw)

		with (
			patch("frappe.db.get_value", side_effect=get_value),
			patch("frappe.get_all", return_value=[frappe._dict(stock_qty=q) for q in billed]) as get_all,
		):
			PI._assert_within_accepted(row, pi)
		self.get_all = get_all

	def test_billing_the_rejected_quantity_is_refused(self):
		with self.assertRaisesRegex(
			MappingError, "billed for 10.0 in all, but the Purchase Receipt accepted 8.0"
		):
			self.check([10.0])

	def test_exactly_the_accepted_quantity_passes(self):
		self.check([8.0])

	def test_a_second_bill_for_the_rejected_part_is_refused(self):
		with self.assertRaisesRegex(MappingError, "billed for 10.0"):
			self.check([8.0, 2.0])

	def test_two_bills_within_accepted_pass(self):
		self.check([4.0, 4.0])

	def test_only_submitted_bills_on_this_row_count(self):
		self.check([8.0])
		filters = self.get_all.call_args.kwargs["filters"]
		self.assertEqual(filters, {"pr_detail": "PRI-1", "docstatus": 1})

	def test_a_pi_that_moved_its_own_stock_is_not_checked(self):
		self.check([10.0], update_stock=1)

	def test_a_row_with_no_receipt_is_not_checked(self):
		self.check([10.0], pr_detail=None)


class TestPayloadWiring(IntegrationTestCase):
	def build(self, godown="", batches=()):
		row = frappe._dict(
			idx=1, item_code="I", stock_qty=5, base_net_amount=500, expense_account="A", warehouse="W"
		)
		# Not a _dict: its .items is the dict method.
		pi = SimpleNamespace(
			name="PI-1",
			company="C",
			supplier="S",
			items=[row],
			base_rounded_total=500,
			base_grand_total=500,
			remarks="",
			bill_no="",
			bill_date=None,
			posting_date="2026-11-01",
			update_stock=1,
			get=lambda key: None,
		)
		real_cached = frappe.get_cached_value

		def cached(doctype, *a, **k):
			return 1 if doctype == "Item" else real_cached(doctype, *a, **k)

		settings = frappe._dict(tally_company="Co")
		stubs = [
			patch("frappe.get_cached_value", side_effect=cached),
			patch.object(PI, "_validate_supported"),
			patch.object(PI, "_assert_purchase_ledgers"),
			patch.object(PI, "_queue_missing_masters", return_value=[]),
			patch.object(PI, "_row_batches", return_value=list(batches)),
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch(
				"tally_connector.tally_connector.sync.mapping.resolve_mapped_ledgers",
				return_value={("Account", "A"): "L"},
			),
			patch("tally_connector.tally_connector.sync.mapping.resolve_godown", return_value=godown),
			patch("tally_connector.tally_connector.sync.masters.resolve_party_ledger_name", return_value="S"),
			patch(
				"tally_connector.tally_connector.sync.stock_masters.resolve_stock_item",
				return_value=("I", "Nos"),
			),
		]
		for p in stubs:
			p.start()
			self.addCleanup(p.stop)
		return PI.build_purchase_invoice_payload(pi, settings)

	def test_a_row_billed_above_accepted_stops_the_voucher(self):
		with patch.object(PI, "_assert_within_accepted", side_effect=MappingError("above accepted")) as check:
			with self.assertRaisesRegex(MappingError, "above accepted"):
				self.build()
		self.assertEqual(check.call_args.args[0].item_code, "I")

	def test_a_plain_line_has_no_new_keys(self):
		line = self.build()["inventory_lines"][0]
		self.assertNotIn("godown", line)
		self.assertNotIn("batches", line)

	def test_godown_and_batches_reach_the_xml(self):
		payload = self.build("G2", [{"batch": "LOT", "qty": 5, "amount": 500}])
		xml = VR.render_import(PI.purchase_voucher_from_payload(payload), "Co")
		self.assertIn("<GODOWNNAME>G2</GODOWNNAME>", xml)
		self.assertIn("<BATCHNAME>LOT</BATCHNAME>", xml)


class TestDependency(IntegrationTestCase):
	def test_a_synced_batch_item_is_still_checked_for_its_flags(self):
		self.assertEqual(self.calls(has_batch=1), ["ITEM"])

	def test_a_synced_plain_item_is_left_alone(self):
		self.assertEqual(self.calls(has_batch=0), [])

	def calls(self, has_batch):
		seen = []

		def cached(doctype, name, field):
			return ("Nos", "G") if isinstance(field, list) else has_batch

		def sync_item(name, trigger):
			seen.append("ITEM")
			return {"ok": True, "skipped": True, "status": "Synced"}

		with (
			patch.object(PI, "already_synced", return_value=True),
			patch("frappe.get_cached_value", side_effect=cached),
			patch("tally_connector.tally_connector.sync.stock_masters.sync_item", sync_item),
		):
			self.assertEqual(PI._queue_missing_masters("S", ["I"]), [])
		return seen


class TestReadBack(IntegrationTestCase):
	def setUp(self):
		self.sent = R.shape_from_request((SPIKES / "s5_purchase_two_batches_request.xml").read_text())
		self.found = R.shape_from_export((SPIKES / "s5_purchase_export_response.xml").read_text(), "95")

	def test_the_live_voucher_reads_as_sent(self):
		want = {
			("SPIKE Batch Item", "LOT-A", "Main Location"): "-300.00",
			("SPIKE Batch Item", "LOT-B", "Main Location"): "-200.00",
		}
		for shape in (self.sent, self.found):
			self.assertEqual({k: str(v) for k, v in shape.batch_totals.items()}, want)
		self.assertEqual(R.compare(self.sent, self.found), [])

	def test_a_line_filed_under_primary_batch_is_a_mismatch(self):
		xml = (SPIKES / "s5_no_batch_name_export_response.xml").read_text()
		found = R.shape_from_export(xml, "96")
		self.assertEqual(next(iter(found.batch_totals))[1], "Primary Batch")
		sent = R.VoucherShape(
			party=found.party,
			voucher_type=found.voucher_type,
			ledger_totals=found.ledger_totals,
			stock_lines=found.stock_lines,
		)
		sent.batch_totals = {
			(next(iter(found.batch_totals))[0], "LOT-X", "Main Location"): next(
				iter(found.batch_totals.values())
			)
		}
		diffs = R.compare(sent, found)
		self.assertEqual(len(diffs), 2)
		self.assertIn("LOT-X", diffs[0] + diffs[1])
		self.assertIn("Primary Batch", diffs[0] + diffs[1])

	def test_no_batch_sent_means_primary_batch(self):
		xml = (SPIKES / "s5_no_batch_name_request.xml").read_text()
		found = R.shape_from_export((SPIKES / "s5_no_batch_name_export_response.xml").read_text(), "96")
		self.assertEqual(R.compare(R.shape_from_request(xml), found), [])

	def test_case_does_not_count(self):
		found = R.VoucherShape(batch_totals={("I", "LOT-D", "Main Location"): R._amount("-5")})
		sent = R.VoucherShape(batch_totals={("i", "lot-d", "main location"): R._amount("-5")})
		self.assertEqual(R.compare(sent, found), [])

	def test_another_godown_is_a_mismatch(self):
		found = R.VoucherShape(batch_totals={("I", "A", "G1"): R._amount("-5")})
		sent = R.VoucherShape(batch_totals={("I", "A", "G2"): R._amount("-5")})
		self.assertEqual(len(R.compare(sent, found)), 2)

	def test_another_amount_is_a_mismatch(self):
		found = R.VoucherShape(batch_totals={("I", "A", "G"): R._amount("-5")})
		sent = R.VoucherShape(batch_totals={("I", "A", "G"): R._amount("-6")})
		self.assertIn("sent -6.00, Tally has -5.00", R.compare(sent, found)[0])

	def test_a_message_with_no_allocations_compares_nothing(self):
		found = R.VoucherShape(batch_totals={("I", "A", "G"): R._amount("-5")})
		self.assertEqual(R.compare(R.VoucherShape(), found), [])

	def test_an_export_with_no_allocations_is_a_mismatch(self):
		sent = R.VoucherShape(batch_totals={("I", "A", "G"): R._amount("-5")})
		self.assertIn("missing in Tally", R.compare(sent, R.VoucherShape())[0])
