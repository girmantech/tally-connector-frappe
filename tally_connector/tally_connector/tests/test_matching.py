# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import unittest

from tally_connector.tally_connector.sync.matching import (
	AMBIGUOUS,
	MAPPED,
	UNMAPPED,
	ErpRecord,
	match_erp_record,
	normalize_name,
)
from tally_connector.tally_connector.xml_reader import LedgerRecord


def ledger(name, parent="Sundry Creditors", gstin="", aliases=(), masterid="1") -> LedgerRecord:
	return LedgerRecord(
		name=name,
		parent=parent,
		masterid=masterid,
		gstin=gstin,
		aliases=tuple(aliases),
	)


ACME = ledger("Acme Supplies", parent="Creditors - Imports", gstin="27AABCU9603R1ZM", aliases=("Acme",))
ACME_LOCAL = ledger("Acme Supplies Local", parent="Sundry Creditors", gstin="27AAAAA0000A1Z5")
CASH = ledger("Cash", parent="Cash-in-Hand")


class TestNormalize(unittest.TestCase):
	def test_collapses_punctuation_and_case(self):
		self.assertEqual(normalize_name("ACME  SUPPLIES"), normalize_name("Acme-Supplies"))


class TestMatch(unittest.TestCase):
	def test_exact_name(self):
		erp = ErpRecord("Supplier", "SUP-1", "Acme Supplies")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, MAPPED)
		self.assertEqual(result.tally_ledger_name, "Acme Supplies")
		self.assertEqual(result.tally_parent_group, "Creditors - Imports")
		self.assertEqual(result.mapping_source, "Auto Matched")

	def test_normalised_name(self):
		erp = ErpRecord("Supplier", "SUP-1", "ACME-SUPPLIES")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, MAPPED)
		self.assertEqual(result.tally_ledger_name, "Acme Supplies")

	def test_gstin(self):
		erp = ErpRecord("Supplier", "SUP-1", "Some Other Name", gstin="27AABCU9603R1ZM")
		result = match_erp_record(erp, [ACME, ACME_LOCAL, CASH])
		self.assertEqual(result.status, MAPPED)
		self.assertEqual(result.tally_ledger_name, "Acme Supplies")

	def test_alias(self):
		erp = ErpRecord("Supplier", "SUP-1", "Acme")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, MAPPED)
		self.assertEqual(result.tally_ledger_name, "Acme Supplies")

	def test_override_wins_and_is_manual(self):
		erp = ErpRecord("Supplier", "SUP-1", "Nope", override_name="Cash")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, MAPPED)
		self.assertEqual(result.tally_ledger_name, "Cash")
		self.assertEqual(result.mapping_source, "Manual")

	def test_override_missing_is_unmapped(self):
		erp = ErpRecord("Supplier", "SUP-1", "Acme Supplies", override_name="Does Not Exist")
		result = match_erp_record(erp, [ACME])
		self.assertEqual(result.status, UNMAPPED)

	def test_disagreement_is_ambiguous(self):
		erp = ErpRecord("Supplier", "SUP-1", "Cash", gstin="27AABCU9603R1ZM")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, AMBIGUOUS)
		self.assertIn("Acme Supplies", result.candidates)
		self.assertIn("Cash", result.candidates)

	def test_two_normalised_hits_are_ambiguous(self):
		twins = [
			ledger("Acme Supplies"),
			ledger("Acme  Supplies"),
		]
		erp = ErpRecord("Supplier", "SUP-1", "Acme Supplies")
		result = match_erp_record(erp, twins)
		self.assertEqual(result.status, AMBIGUOUS)

	def test_no_match_is_unmapped(self):
		erp = ErpRecord("Supplier", "SUP-1", "Brand New Party")
		result = match_erp_record(erp, [ACME, CASH])
		self.assertEqual(result.status, UNMAPPED)


if __name__ == "__main__":
	unittest.main()
