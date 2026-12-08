# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Tally vs ERPNext balances. The XML is in the shape read live on a large client company (2026-11-30): a
debit balance is negative, a foreign one reads "<x> $ @ ₹ <rate>/ $ = ₹ <rupees>", and CMPINFO carries
count nodes named like the objects. Everything is read only.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector import xml_builder as X
from tally_connector.tally_connector.report.tally_balance_comparison import tally_balance_comparison as REPORT
from tally_connector.tally_connector.sync import balance_compare as BC
from tally_connector.tally_connector.xml_reader import BillRecord, PartyBalanceRecord, parse_bills, parse_party_balances

BALANCES_XML = """<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC><CMPINFO><LEDGER>5155</LEDGER></CMPINFO></DESC><DATA><COLLECTION>
<LEDGER NAME="Acme Exports" RESERVEDNAME=""><PARENT TYPE="String">Sundry Debtors</PARENT><CLOSINGBALANCE TYPE="Amount">-1180.00</CLOSINGBALANCE></LEDGER>
<LEDGER NAME="Globex LLC" RESERVEDNAME=""><PARENT TYPE="String">Export Debtors</PARENT><CLOSINGBALANCE TYPE="Amount">-100.00 $ @ &#8377; 90/ $ = -&#8377; 9000.00</CLOSINGBALANCE></LEDGER>
<LEDGER NAME="Initech" RESERVEDNAME=""><PARENT TYPE="String">Sundry Creditors</PARENT><CLOSINGBALANCE TYPE="Amount">500.00</CLOSINGBALANCE></LEDGER>
<LEDGER NAME="Zero Co" RESERVEDNAME=""><PARENT TYPE="String">Sundry Creditors</PARENT><CLOSINGBALANCE TYPE="Amount"></CLOSINGBALANCE></LEDGER>
</COLLECTION></DATA></BODY></ENVELOPE>"""

BILLS_XML = """<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC><CMPINFO><BILL>0</BILL></CMPINFO></DESC><DATA><COLLECTION>
<BILL NAME="SUP-77" RESERVEDNAME=""><BILLDATE TYPE="Date">20260310</BILLDATE><NAME TYPE="String">SUP-77</NAME><PARENT TYPE="String">Initech</PARENT>
<ISADVANCE TYPE="Logical">No</ISADVANCE><CLOSINGBALANCE TYPE="Amount">500.00</CLOSINGBALANCE></BILL>
<BILL NAME="ADV-1" RESERVEDNAME=""><BILLDATE TYPE="Date">20260301</BILLDATE><NAME TYPE="String">ADV-1</NAME><PARENT TYPE="String">Initech</PARENT>
<ISADVANCE TYPE="Logical">Yes</ISADVANCE><CLOSINGBALANCE TYPE="Amount">-200.00</CLOSINGBALANCE></BILL>
</COLLECTION></DATA></BODY></ENVELOPE>"""


class TestTallySide(IntegrationTestCase):
	def test_balances_are_debit_positive_and_foreign_ones_read_in_rupees(self):
		got = {r.name: r for r in parse_party_balances(BALANCES_XML)}
		self.assertEqual(sorted(got), ["Acme Exports", "Globex LLC", "Initech", "Zero Co"], "the count node is skipped")
		self.assertEqual(got["Acme Exports"].balance, 1180.0)
		self.assertEqual((got["Globex LLC"].balance, got["Globex LLC"].foreign, got["Globex LLC"].currency), (9000.0, 100.0, "$"))
		self.assertEqual(got["Initech"].balance, -500.0)
		self.assertEqual(got["Zero Co"].balance, 0.0)

	def test_bills_carry_their_ledger_date_and_advance_flag(self):
		bills = parse_bills(BILLS_XML)
		self.assertEqual([(b.name, b.ledger, b.bill_date, b.balance, b.is_advance) for b in bills],
			[("SUP-77", "Initech", "2026-03-10", -500.0, False), ("ADV-1", "Initech", "2026-03-01", 200.0, True)])

	def test_requests_are_exports_as_on_the_date(self):
		for xml in (X.build_party_balances_xml("A & B", "Sundry Debtors", "2026-03-31"), X.build_open_bills_xml("A & B", "2026-03-31")):
			self.assertIn("<TALLYREQUEST>Export</TALLYREQUEST>", xml)
			self.assertNotIn("Import", xml)
			self.assertIn('<SVTODATE TYPE="Date">20260331</SVTODATE>', xml)
			self.assertIn('<SVFROMDATE TYPE="Date">20250401</SVFROMDATE>', xml)
			self.assertIn("<SVCURRENTCOMPANY>A &amp; B</SVCURRENTCOMPANY>", xml)
		self.assertIn("<CHILDOF>Sundry Debtors</CHILDOF>", X.build_party_balances_xml("A", "Sundry Debtors", "2026-03-31"))
		self.assertIn("<BELONGSTO>Yes</BELONGSTO>", X.build_party_balances_xml("A", "Sundry Debtors", "2026-03-31"))


def _rec(name, balance, foreign=0.0, currency=""):
	return PartyBalanceRecord(name, "", balance, foreign, currency)


class TestCompareParties(IntegrationTestCase):
	def rows(self, tally, erp, ledger_map, tolerance=1.0):
		return {(r.tally_ledger, tuple(r.erp_parties)): r for r in BC.compare_parties("Customer", tally, erp, ledger_map, tolerance)}

	def test_match_difference_and_tolerance(self):
		rows = self.rows({"A": _rec("A", 100.0), "B": _rec("B", 50.0)}, {"a": (100.4, 0, ""), "b": (40.0, 0, "")}, {"A": ["a"], "B": ["b"]})
		self.assertEqual(rows[("A", ("a",))].status, BC.MATCH)
		self.assertEqual((rows[("B", ("b",))].status, rows[("B", ("b",))].difference), (BC.DIFFERENT, 10.0))

	def test_parties_sharing_a_ledger_are_added_up(self):
		rows = self.rows({"A": _rec("A", 100.0)}, {"a1": (60.0, 0, ""), "a2": (40.0, 0, "")}, {"A": ["a2", "a1"]})
		self.assertEqual(rows[("A", ("a1", "a2"))].erp_balance, 100.0)
		self.assertEqual(rows[("A", ("a1", "a2"))].status, BC.MATCH)

	def test_one_sided_rows(self):
		rows = self.rows(
			{"T": _rec("T", 70.0), "Quiet": _rec("Quiet", 0.0), "M": _rec("M", 0.0)},
			{"e": (30.0, 0, ""), "small": (0.5, 0, ""), "m": (0.0, 0, ""), "gone": (20.0, 0, "")},
			{"M": ["m"], "Vanished": ["gone"]},
		)
		self.assertEqual(rows[("T", ())].status, BC.ONLY_TALLY)
		self.assertNotIn(("Quiet", ()), rows, "no balance and no party: nothing to say")
		self.assertEqual(rows[("", ("e",))].status, BC.ONLY_ERPNEXT)
		self.assertNotIn(("", ("small",)), rows, "within tolerance")
		self.assertEqual(rows[("Vanished", ("gone",))].status, BC.DIFFERENT, "mapped to a ledger Tally does not list")

	def test_foreign_amounts_are_shown_beside_rupees(self):
		rows = self.rows({"G": _rec("G", 9000.0, 100.0, "$")}, {"g": (9000.0, 100.0, "USD")}, {"G": ["g"]})
		row = rows[("G", ("g",))]
		self.assertEqual((row.status, row.tally_foreign, row.erp_foreign, row.currency), (BC.MATCH, 100.0, 100.0, "$"))


def _doc(party, voucher_no, balance, keys=None, voucher_type="Purchase Invoice", dates=()):
	return frappe._dict(party=party, voucher_type=voucher_type, voucher_no=voucher_no, balance=balance, keys=keys or [voucher_no], dates=set(dates))


class TestCompareBills(IntegrationTestCase):
	def rows(self, bills, docs, ledger="", tolerance=1.0):
		return BC.compare_bills("Supplier", bills, docs, {"Initech": ["initech"]}, tolerance, ledger)

	def test_bills_pair_by_name_case_and_spacing_ignored(self):
		rows = self.rows([BillRecord("sup  77", "Initech", "2026-03-10", -500.0)], [_doc("initech", "PINV-1", -500.0, ["PINV-1", "SUP 77"])])
		self.assertEqual([(r.status, r.erp_voucher, r.paired_by) for r in rows], [(BC.MATCH, "PINV-1", BC.BY_NAME)])

	def test_a_bill_named_differently_pairs_only_on_one_document_of_its_date_and_amount(self):
		bill = BillRecord("T-9", "Initech", "2026-03-10", -500.0)
		one = self.rows([bill], [_doc("initech", "PINV-1", -500.0, dates=["2026-03-10"])])
		self.assertEqual([(r.status, r.paired_by) for r in one], [(BC.MATCH, BC.BY_DATE_AMOUNT)])
		two = self.rows([bill], [_doc("initech", "PINV-1", -500.0, dates=["2026-03-10"]), _doc("initech", "PINV-2", -500.0, dates=["2026-03-10"])])
		self.assertEqual(sorted(r.status for r in two), [BC.ONLY_ERPNEXT, BC.ONLY_ERPNEXT, BC.ONLY_TALLY], "two candidates: no guess")

	def test_differences_and_one_sided_bills(self):
		rows = self.rows(
			[BillRecord("SUP-77", "Initech", "", -500.0), BillRecord("ADV-1", "Initech", "", 200.0, is_advance=True), BillRecord("X", "Unmapped", "", -5.0)],
			[_doc("initech", "SUP-77", -450.0), _doc("initech", "ACC-PAY-1", 300.0, voucher_type="Payment Entry")],
		)
		got = {(r.bill, r.erp_voucher): r for r in rows}
		self.assertEqual((got[("SUP-77", "SUP-77")].status, got[("SUP-77", "SUP-77")].difference), (BC.DIFFERENT, -50.0))
		self.assertEqual(got[("ADV-1", "")].status, BC.ONLY_TALLY)
		self.assertEqual(got[("", "ACC-PAY-1")].status, BC.ONLY_ERPNEXT)
		self.assertNotIn(("X", ""), got, "a ledger mapped to no party of this type is left to the party view")

	def test_one_ledger_only(self):
		rows = self.rows([BillRecord("SUP-77", "Initech", "", -500.0)], [_doc("initech", "SUP-77", -500.0)], ledger="Someone Else")
		self.assertEqual(rows, [])


class TestErpSide(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		self.company = "_Test Company"

	def ple(self, party_type, party, account_type, against_type, against, amount):
		frappe.db.sql(
			"""insert into `tabPayment Ledger Entry` (name, company, party_type, party, account_type, voucher_type, voucher_no,
			against_voucher_type, against_voucher_no, amount, amount_in_account_currency, posting_date, delinked, docstatus)
			values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '2026-03-01', 0, 1)""",
			(frappe.generate_hash(length=10), self.company, party_type, party, account_type, against_type, against, against_type, against, amount, amount),
		)

	def test_open_documents_are_debit_positive_for_payables_too(self):
		tag = frappe.generate_hash(length=6)
		self.ple("Supplier", f"S-{tag}", "Payable", "Purchase Invoice", f"PINV-{tag}", 500.0)  # ERPNext: credit - debit
		self.ple("Customer", f"C-{tag}", "Receivable", "Sales Invoice", f"SINV-{tag}", 300.0)
		sup = {r.voucher_no: r for r in BC.erp_open_documents(self.company, "Supplier", "2026-03-31")}
		cus = {r.voucher_no: r for r in BC.erp_open_documents(self.company, "Customer", "2026-03-31")}
		self.assertEqual(sup[f"PINV-{tag}"].balance, -500.0)
		self.assertEqual(cus[f"SINV-{tag}"].balance, 300.0)
		self.assertNotIn(f"PINV-{tag}", {r.voucher_no for r in BC.erp_open_documents(self.company, "Supplier", "2026-02-28")}, "as on a date")

	def test_a_payment_imported_from_tally_answers_to_its_tally_bill_names(self):
		tag = frappe.generate_hash(length=6)
		self.ple("Supplier", f"S-{tag}", "Payable", "Payment Entry", f"ACC-PAY-{tag}", -200.0)
		log = frappe.get_doc({"doctype": "Tally Sync Log", "reference_doctype": "Payment Entry", "reference_name": f"ACC-PAY-{tag}",
			"direction": "Tally to ERPNext", "status": "Synced",
			"payload": frappe.as_json({"entries": [{"ledger": "S", "bills": [{"name": "ADV-1", "bill_type": "Advance"}, {"name": "B-0", "bill_type": "Agst Ref"}]}]})})
		log.flags.ignore_links = True
		log.insert(ignore_permissions=True)
		row = {r.voucher_no: r for r in BC.erp_open_documents(self.company, "Supplier", "2026-03-31")}[f"ACC-PAY-{tag}"]
		self.assertEqual(row["keys"], [f"ACC-PAY-{tag}", "ADV-1"])
		self.assertEqual(row.balance, 200.0)

	def test_the_tally_company_follows_the_companies_table(self):
		with patch.object(BC.routing, "connections", return_value=[BC.routing.Connection("Tally B", "Co B")]):
			self.assertEqual(BC.tally_company_for("Co B"), "Tally B")
		with patch.object(BC.routing, "connections", return_value=[]), patch.object(BC, "get_settings", return_value=frappe._dict(tally_company="Tally A", erpnext_company="")):
			self.assertEqual(BC.tally_company_for("Any"), "Tally A")
		with patch.object(BC.routing, "connections", return_value=[]), patch.object(BC, "get_settings", return_value=frappe._dict(tally_company="Tally A", erpnext_company="Co A")):
			with self.assertRaises(frappe.ValidationError):
				BC.tally_company_for("Co Z")


class TestReport(IntegrationTestCase):
	def run_report(self, rows, **filters):
		with patch.object(BC, "compare", return_value=rows) as compare:
			out = REPORT.execute({"company": "_Test Company", "as_on": "2026-03-31", **filters})
		return compare, out

	def test_only_differences_hides_matches_and_the_summary_counts(self):
		rows = [BC.PartyRow("Customer", "A", ["a"], 1.0, 1.0, status=BC.MATCH), BC.PartyRow("Customer", "B", ["b"], 5.0, 1.0, status=BC.DIFFERENT)]
		_c, (cols, data, _m, _x, summary) = self.run_report(rows, only_differences=1)
		self.assertEqual([d["tally_ledger"] for d in data], ["B"])
		self.assertEqual({s["label"]: s["value"] for s in summary}["Total Difference"], 4.0)

	def test_filters_reach_the_comparison(self):
		compare, _out = self.run_report([], view="Bill", party_type="Supplier", tolerance=0, tally_ledger=" Initech ")
		args = compare.call_args.args
		self.assertEqual((args[2], args[3], args[4], args[5]), (["Supplier"], "Bill", 0.0, "Initech"))

	def test_tally_not_answering_is_a_clear_message(self):
		with patch.object(BC, "compare", side_effect=BC.TallyUnavailable("Could not read party balances from Tally: Timeout")):
			with self.assertRaises(frappe.ValidationError):
				REPORT.execute({"company": "_Test Company"})
