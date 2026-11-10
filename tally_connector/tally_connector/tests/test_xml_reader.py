# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import unittest

from tally_connector.tally_connector.xml_builder import (
	LEDGER_FETCH_FIELDS,
	build_groups_collection_xml,
	build_ledger_alter_xml,
	build_ledger_create_xml,
	build_ledgers_collection_xml,
)
from tally_connector.tally_connector.xml_reader import parse_groups, parse_ledgers


LEDGER_XML = """<ENVELOPE>
<BODY><DATA><COLLECTION>
<LEDGER NAME="Cash">
  <NAME>Cash</NAME>
  <PARENT>Cash-in-Hand</PARENT>
  <MASTERID TYPE="Number">12</MASTERID>
  <GUID>abc-guid</GUID>
  <ISBILLWISEON>No</ISBILLWISEON>
  <OPENINGBALANCE>1,234.50 Dr</OPENINGBALANCE>
</LEDGER>
<LEDGER NAME="Acme Supplies">
  <PARENT>Creditors - Imports</PARENT>
  <MASTERID>99</MASTERID>
  <ISBILLWISEON>Yes</ISBILLWISEON>
  <PARTYGSTIN>27AABCU9603R1ZM</PARTYGSTIN>
  <LANGUAGENAME.LIST>
    <NAME.LIST>
      <NAME>Acme Supplies</NAME>
      <NAME>Acme</NAME>
    </NAME.LIST>
  </LANGUAGENAME.LIST>
</LEDGER>
</COLLECTION></DATA></BODY>
</ENVELOPE>"""

GROUP_XML = """<ENVELOPE>
<BODY><DATA><COLLECTION>
<GROUP NAME="Sundry Creditors">
  <NAME>Sundry Creditors</NAME>
  <PARENT>Current Liabilities</PARENT>
  <MASTERID>3</MASTERID>
</GROUP>
</COLLECTION></DATA></BODY>
</ENVELOPE>"""


class TestCollectionXml(unittest.TestCase):
	def test_ledgers_collection_uses_fetch_not_nativemethod_star(self):
		xml = build_ledgers_collection_xml("POC Test Company")
		self.assertIn("<TYPE>Ledger</TYPE>", xml)
		self.assertIn("<ID>List of Ledgers</ID>", xml)
		self.assertNotIn("NATIVEMETHOD", xml)
		self.assertNotIn("*>", xml)
		for field in LEDGER_FETCH_FIELDS:
			self.assertIn(f"<FETCH>{field}</FETCH>", xml)
		self.assertIn("<SVCURRENTCOMPANY>POC Test Company</SVCURRENTCOMPANY>", xml)

	def test_groups_collection_shape(self):
		xml = build_groups_collection_xml("POC Test Company")
		self.assertIn("<TYPE>Group</TYPE>", xml)
		self.assertIn("<FETCH>NAME</FETCH>", xml)
		self.assertNotIn("NATIVEMETHOD", xml)

	def test_create_xml_includes_parent_and_billwise(self):
		xml = build_ledger_create_xml(
			company="Co",
			ledger_name="New Party",
			parent="Sundry Debtors",
			gstin="27AABCU9603R1ZM",
		)
		self.assertIn("<PARENT>Sundry Debtors</PARENT>", xml)
		self.assertIn("<ISBILLWISEON>Yes</ISBILLWISEON>", xml)
		self.assertIn("<PARTYGSTIN>27AABCU9603R1ZM</PARTYGSTIN>", xml)

	def test_alter_xml_includes_same_parent_tally_requires(self):
		xml = build_ledger_alter_xml(
			company="Co",
			ledger_name="Acme Supplies",
			parent="Sundry Creditors",
			gstin="27AABCU9603R1ZM",
			is_billwise=True,
			old_name="Acme",
		)
		self.assertIn("<PARENT>Sundry Creditors</PARENT>", xml)
		self.assertIn('Action="Alter"', xml)
		# Tally looks up a ledger by the NAME *attribute*. OLDNAME as a child is ignored,
		# so Alter with only a new <NAME> creates a second ledger.
		self.assertIn('NAME="Acme"', xml)
		self.assertIn("<NAME>Acme Supplies</NAME>", xml)
		self.assertNotIn("<OLDNAME>", xml)


class TestParseLedgers(unittest.TestCase):
	def test_parses_child_name_and_attribute_name(self):
		rows = parse_ledgers(LEDGER_XML)
		self.assertEqual(len(rows), 2)
		cash = next(r for r in rows if r.name == "Cash")
		self.assertEqual(cash.parent, "Cash-in-Hand")
		self.assertEqual(cash.masterid, "12")
		self.assertFalse(cash.is_billwise)
		self.assertEqual(cash.opening_balance, 1234.5)

	def test_parses_gstin_billwise_and_aliases(self):
		rows = parse_ledgers(LEDGER_XML)
		acme = next(r for r in rows if r.name == "Acme Supplies")
		self.assertEqual(acme.parent, "Creditors - Imports")
		self.assertTrue(acme.is_billwise)
		self.assertEqual(acme.gstin, "27AABCU9603R1ZM")
		self.assertIn("Acme", acme.aliases)

	def test_ledger_text_without_elements_raises(self):
		with self.assertRaises(ValueError):
			parse_ledgers("<ENVELOPE><BODY>LEDGER dump failed</BODY></ENVELOPE>")

	def test_parse_groups(self):
		rows = parse_groups(GROUP_XML)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].name, "Sundry Creditors")
		self.assertEqual(rows[0].parent, "Current Liabilities")


if __name__ == "__main__":
	unittest.main()
