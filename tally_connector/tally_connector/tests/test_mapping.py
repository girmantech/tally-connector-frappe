# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import mapping
from tally_connector.tally_connector.sync.mapping import apply_decision, make_unique_key
from tally_connector.tally_connector.sync.mapping_csv import export_mapping_csv, import_mapping_csv
from tally_connector.tally_connector.sync.matching import (
	AMBIGUOUS,
	MAPPED,
	UNMAPPED,
	ErpRecord,
	MatchDecision,
)

EXTRA_TEST_RECORD_DEPENDENCIES = []

COMPANY = "POC Test Company"


def _insert_ledger(name: str, parent: str = "Sundry Creditors", gstin: str = "") -> None:
	doc = frappe.get_doc(
		{
			"doctype": "Tally Ledger",
			"tally_company": COMPANY,
			"ledger_name": name,
			"parent_group": parent,
			"tally_masterid": "1",
			"gstin": gstin,
			"is_present": 1,
		}
	)
	doc.insert(ignore_permissions=True)


def _insert_map(**kwargs):
	doc = frappe.get_doc(
		{
			"doctype": "Tally Ledger Map",
			"tally_company": COMPANY,
			"erp_doctype": "Supplier",
			"erp_name": "SUP-TEST",
			"status": UNMAPPED,
			**kwargs,
		}
	)
	doc.flags.ignore_links = True
	doc.insert(ignore_permissions=True)
	return doc


class IntegrationTestLedgerMap(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled = 1
		settings.tally_company = COMPANY
		settings.tally_base_url = "http://127.0.0.1:9000"
		settings.save(ignore_permissions=True)

	def test_unique_erp_key(self):
		self.assertEqual(
			make_unique_key(COMPANY, "Supplier", "SUP-1"),
			f"{COMPANY}::Supplier::SUP-1",
		)

	def test_two_mapped_rows_cannot_share_a_tally_ledger(self):
		_insert_ledger("Acme Supplies")
		_insert_map(
			erp_name="SUP-A",
			status=MAPPED,
			tally_ledger_name="Acme Supplies",
			mapping_source="Manual",
		)
		with self.assertRaises(frappe.ValidationError):
			_insert_map(
				erp_name="SUP-B",
				status=MAPPED,
				tally_ledger_name="Acme Supplies",
				mapping_source="Manual",
			)

	def test_csv_import_maps_when_ledger_is_in_the_mirror(self):
		_insert_ledger("Acme Supplies", parent="Creditors - Imports")
		csv_text = "erp_doctype,erp_name,tally_ledger_name\nSupplier,SUP-CSV,Acme Supplies\n"
		stats = import_mapping_csv(csv_text, tally_company=COMPANY)
		self.assertEqual(stats["mapped"], 1)
		row = frappe.get_doc(
			"Tally Ledger Map",
			{"tally_company": COMPANY, "erp_doctype": "Supplier", "erp_name": "SUP-CSV"},
		)
		self.assertEqual(row.status, MAPPED)
		self.assertEqual(row.mapping_source, "CSV Import")
		self.assertEqual(row.tally_parent_group, "Creditors - Imports")

	def test_csv_import_conflicts_when_ledger_missing_from_mirror(self):
		csv_text = "erp_doctype,erp_name,tally_ledger_name\nSupplier,SUP-CSV,Unknown Ledger\n"
		stats = import_mapping_csv(csv_text, tally_company=COMPANY)
		self.assertEqual(stats["conflict"], 1)
		row = frappe.get_doc(
			"Tally Ledger Map",
			{"tally_company": COMPANY, "erp_doctype": "Supplier", "erp_name": "SUP-CSV"},
		)
		self.assertEqual(row.status, "Conflict")

	def test_csv_export_includes_unmapped_map_rows(self):
		_insert_map(erp_name="SUP-EXPORT", status=UNMAPPED, match_note="needs review")
		from unittest.mock import patch

		with patch(
			"tally_connector.tally_connector.sync.mapping_csv.iter_erp_records",
			return_value=[],
		):
			text = export_mapping_csv(tally_company=COMPANY)
		self.assertIn("SUP-EXPORT", text)
		self.assertIn("erp_doctype", text.splitlines()[0])

	def test_apply_decision_does_not_overwrite_manual_map(self):
		_insert_ledger("Acme Supplies")
		_insert_map(
			erp_name="SUP-KEEP",
			status=MAPPED,
			tally_ledger_name="Acme Supplies",
			mapping_source="Manual",
		)
		erp = ErpRecord("Supplier", "SUP-KEEP", "Other")
		apply_decision(
			erp,
			MatchDecision(status=UNMAPPED, reason="no match"),
			COMPANY,
		)
		row = frappe.get_doc(
			"Tally Ledger Map",
			{"tally_company": COMPANY, "erp_doctype": "Supplier", "erp_name": "SUP-KEEP"},
		)
		self.assertEqual(row.status, MAPPED)
		self.assertEqual(row.mapping_source, "Manual")


GSTIN = "24AAACY1234K1ZJ"


class TestPartiesSharingALedger(IntegrationTestCase):
	"""Two suppliers with one GSTIN both match one Tally ledger. That used to abort the whole Auto-Match run."""

	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled = 1
		settings.tally_company = COMPANY
		settings.tally_base_url = "http://127.0.0.1:9000"
		settings.save(ignore_permissions=True)
		_insert_ledger("Delta Remedies Limited", gstin=GSTIN)

	def run_match(self, *records):
		with patch.object(mapping, "iter_erp_records", return_value=list(records)):
			return mapping.run_auto_match(tally_company=COMPANY)

	def row(self, name):
		return frappe.db.get_value(
			"Tally Ledger Map",
			{"tally_company": COMPANY, "erp_doctype": "Supplier", "erp_name": name},
			["status", "tally_ledger_name", "match_note"],
			as_dict=True,
		)

	def test_the_supplier_with_the_ledgers_own_name_keeps_it(self):
		stats = self.run_match(
			ErpRecord(
				"Supplier", "Delta Remedies Ltd - (Capules)", "Delta Remedies Ltd - (Capules)", gstin=GSTIN
			),
			ErpRecord("Supplier", "Delta Remedies Limited", "Delta Remedies Limited", gstin=GSTIN),
		)
		self.assertEqual((stats["mapped"], stats["ambiguous"], stats["total"]), (1, 1, 2))
		self.assertEqual(self.row("Delta Remedies Limited").status, MAPPED)
		other = self.row("Delta Remedies Ltd - (Capules)")
		self.assertEqual((other.status, other.tally_ledger_name), (AMBIGUOUS, ""))
		self.assertIn("already taken by Supplier Delta Remedies Limited", other.match_note)

	def test_with_no_exact_name_nobody_gets_it(self):
		stats = self.run_match(
			ErpRecord("Supplier", "Delta A", "Delta A", gstin=GSTIN),
			ErpRecord("Supplier", "Delta B", "Delta B", gstin=GSTIN),
		)
		self.assertEqual((stats["mapped"], stats["ambiguous"]), (0, 2))
		self.assertEqual(self.row("Delta A").status, AMBIGUOUS)
		self.assertEqual(self.row("Delta B").status, AMBIGUOUS)

	def test_a_ledger_mapped_by_hand_is_not_taken_over(self):
		_insert_map(
			erp_name="Delta Hand",
			status=MAPPED,
			tally_ledger_name="Delta Remedies Limited",
			mapping_source="Manual",
		)
		stats = self.run_match(
			ErpRecord("Supplier", "Delta Remedies Limited", "Delta Remedies Limited", gstin=GSTIN),
		)
		self.assertEqual((stats["mapped"], stats["ambiguous"]), (0, 1))
		self.assertEqual(self.row("Delta Hand").status, MAPPED)
		self.assertEqual(self.row("Delta Remedies Limited").status, AMBIGUOUS)

	def test_a_record_that_cannot_be_saved_does_not_stop_the_rest(self):
		real = mapping.apply_decision

		def flaky(erp, decision, company, **kwargs):
			if erp.name == "Bad":
				frappe.throw("cannot save")
			return real(erp, decision, company, **kwargs)

		with patch.object(mapping, "apply_decision", side_effect=flaky):
			stats = self.run_match(
				ErpRecord("Supplier", "Bad", "Bad", gstin=""),
				ErpRecord("Supplier", "Delta Remedies Limited", "Delta Remedies Limited", gstin=GSTIN),
			)
		self.assertEqual((stats["skipped"], stats["mapped"]), (1, 1))
