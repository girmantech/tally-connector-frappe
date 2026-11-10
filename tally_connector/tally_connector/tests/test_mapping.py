# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync.mapping import apply_decision, make_unique_key
from tally_connector.tally_connector.sync.mapping_csv import export_mapping_csv, import_mapping_csv
from tally_connector.tally_connector.sync.matching import (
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
		csv_text = (
			"erp_doctype,erp_name,tally_ledger_name\n"
			"Supplier,SUP-CSV,Acme Supplies\n"
		)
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
