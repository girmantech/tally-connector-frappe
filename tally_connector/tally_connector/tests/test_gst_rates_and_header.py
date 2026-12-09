# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Rate-wise GST ledgers and the party side of the GST header.

a client's Tally keeps one ledger per rate and side ("CGST Purchase @ 9%"), where ERPNext has one
account per tax head; and Tally fills the party side of a voucher's GST header only from what is sent.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import mapping
from tally_connector.tally_connector.sync.gst_header import (
	party_gst_header,
	state_of_place_of_supply,
	tally_state,
)
from tally_connector.tally_connector.sync.mapping import (
	RATE_MAP_DOCTYPE,
	resolve_tax_lines,
	row_rate_shares,
	suggest_rate_maps,
)
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.sync.purchase_invoice import purchase_voucher_from_payload
from tally_connector.tally_connector.voucher_renderer import render_import

CO = "Rates Test Tally Co"


def tax(name, account, amount, rate=0.0, deduct=False):
	row = SimpleNamespace(
		name=name,
		account_head=account,
		base_tax_amount_after_discount_amount=amount,
		rate=rate,
		add_deduct_tax="Deduct" if deduct else "Add",
	)
	row.get = lambda field, default=None: getattr(row, field, default)
	return row


def invoice(*details, **fields):
	doc = SimpleNamespace(
		item_wise_tax_details=[frappe._dict(tax_row=t, rate=r, amount=a) for t, r, a in details], **fields
	)
	doc.get = lambda field, default=None: getattr(doc, field, default)
	return doc


def mirror(name, *, head="", rate=0.0, tax_type="GST", **party):
	frappe.get_doc(
		{
			"doctype": "Tally Ledger",
			"tally_company": CO,
			"ledger_name": name,
			"unique_key": f"{CO}::{name}",
			"tax_type": tax_type,
			"gst_duty_head": head,
			"tax_rate": rate,
			"is_present": 1,
			**party,
		}
	).insert(ignore_permissions=True)


class TestShares(IntegrationTestCase):
	def test_a_row_splits_by_the_rates_of_its_items(self):
		doc = invoice(("T1", 9, 90.0), ("T1", 2.5, 12.5), ("T2", 9, 90.0))
		self.assertEqual(sorted(row_rate_shares(doc, tax("T1", "CGST", 102.5))), [(2.5, 12.5), (9.0, 90.0)])

	def test_the_parts_add_up_to_the_row_rounding_to_the_largest(self):
		doc = invoice(("T1", 9, 1.0), ("T1", 2.5, 1.0), ("T1", 6, 1.0))
		parts = row_rate_shares(doc, tax("T1", "CGST", 10.0))
		self.assertEqual(round(sum(amount for _rate, amount in parts), 2), 10.0)
		self.assertEqual(len(parts), 3)

	def test_the_breakup_only_gives_proportions(self):
		# Amounts in another currency still split the base amount by their weight.
		doc = invoice(("T1", 9, 3.0), ("T1", 2.5, 1.0))
		self.assertEqual(sorted(row_rate_shares(doc, tax("T1", "CGST", 400.0))), [(2.5, 100.0), (9.0, 300.0)])

	def test_a_row_with_no_breakup_is_one_part_at_its_rate(self):
		self.assertEqual(row_rate_shares(invoice(), tax("T1", "CGST", 90.0, rate=9)), [(9.0, 90.0)])


class TestRateLedgers(IntegrationTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		self.account = frappe.get_all("Account", filters={"is_group": 0}, pluck="name", limit=1)[0]
		mirror("CGST Purchase @ 9%", head="CGST", rate=9)
		mirror("CGST Purchase @ 2.5%", head="CGST", rate=2.5)
		mirror("CGST", head="CGST", rate=0)
		mirror("Purchase GST", tax_type="Others")

	def rate_row(self, rate, ledger):
		return frappe.get_doc(
			{
				"doctype": RATE_MAP_DOCTYPE,
				"account": self.account,
				"gst_rate": rate,
				"tally_company": CO,
				"tally_ledger_name": ledger,
			}
		).insert(ignore_permissions=True)

	def default(self, ledger):
		frappe.get_doc(
			{
				"doctype": "Tally Ledger Map",
				"tally_company": CO,
				"erp_doctype": "Account",
				"erp_name": self.account,
				"status": "Mapped",
				"tally_ledger_name": ledger,
				"mapping_source": "Manual",
			}
		).insert(ignore_permissions=True)

	def test_each_rate_goes_to_its_own_ledger(self):
		self.rate_row(9, "CGST Purchase @ 9%")
		self.rate_row(2.5, "CGST Purchase @ 2.5%")
		doc = invoice(("T1", 9, 90.0), ("T1", 2.5, 12.5))
		self.assertEqual(
			sorted(resolve_tax_lines(doc, [tax("T1", self.account, 102.5)], CO)[0]),
			[("CGST Purchase @ 2.5%", 12.5), ("CGST Purchase @ 9%", 90.0)],
		)

	def test_a_rate_with_no_row_uses_the_accounts_own_mapping(self):
		self.rate_row(9, "CGST Purchase @ 9%")
		self.default("CGST")
		doc = invoice(("T1", 9, 90.0), ("T1", 6, 60.0))
		self.assertEqual(
			sorted(resolve_tax_lines(doc, [tax("T1", self.account, 150.0)], CO)[0]),
			[("CGST", 60.0), ("CGST Purchase @ 9%", 90.0)],
		)

	def test_a_rate_with_no_row_and_no_mapping_is_refused(self):
		self.rate_row(9, "CGST Purchase @ 9%")
		doc = invoice(("T1", 9, 90.0), ("T1", 6, 60.0))
		with self.assertRaisesRegex(MappingError, "Map these ledgers first"):
			resolve_tax_lines(doc, [tax("T1", self.account, 150.0)], CO)

	def test_an_account_without_rate_rows_behaves_as_before(self):
		self.default("CGST")
		self.assertEqual(
			resolve_tax_lines(invoice(), [tax("T1", self.account, 90.0, rate=9)], CO), [[("CGST", 90.0)]]
		)

	def test_the_map_refuses_a_ledger_for_another_rate(self):
		with self.assertRaisesRegex(frappe.ValidationError, "is for 2.5%, not 9%"):
			self.rate_row(9, "CGST Purchase @ 2.5%")

	def test_the_map_refuses_a_ledger_that_is_not_gst(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not a GST duty ledger"):
			self.rate_row(9, "Purchase GST")

	def test_the_map_refuses_a_zero_rate(self):
		with self.assertRaisesRegex(frappe.ValidationError, "above zero"):
			self.rate_row(0, "CGST")


class TestSuggestions(IntegrationTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		self.inp, self.out, self.igst = frappe.get_all(
			"Account", filters={"is_group": 0}, pluck="name", limit=3
		)
		mirror("CGST Purchase @ 9%", head="CGST", rate=9)
		mirror("CGST Purchase @2.5%", head="CGST", rate=2.5)
		mirror("CGST Sales @ 9%", head="CGST", rate=9)
		mirror("IGST Purchase @ 18%", head="IGST", rate=18)
		mirror("IGST Purchase 18% Import", head="IGST", rate=18)
		mirror("CGST", head="CGST", rate=0)
		gst_accounts = [
			frappe._dict(
				account_type="Input",
				cgst_account=self.inp,
				sgst_account="",
				igst_account=self.igst,
				cess_account="",
			),
			frappe._dict(
				account_type="Output",
				cgst_account=self.out,
				sgst_account="",
				igst_account="",
				cess_account="",
			),
		]
		self.gst_accounts = gst_accounts
		real = frappe.get_all
		patcher = patch.object(
			mapping.frappe,
			"get_all",
			side_effect=lambda doctype, *a, **k: gst_accounts
			if doctype == "GST Account"
			else real(doctype, *a, **k),
		)
		patcher.start()
		self.addCleanup(patcher.stop)
		# GST Account comes from India Compliance; the suggestions are checked without it installed too.
		real_exists = frappe.db.exists
		exists = patch.object(
			mapping.frappe.db,
			"exists",
			side_effect=lambda dt, *a, **k: True
			if (dt, *a) == ("DocType", "GST Account")
			else real_exists(dt, *a, **k),
		)
		exists.start()
		self.addCleanup(exists.stop)

	def rows(self):
		return {
			(r.account, r.gst_rate): r.tally_ledger_name
			for r in frappe.get_all(
				RATE_MAP_DOCTYPE,
				filters={"tally_company": CO},
				fields=["account", "gst_rate", "tally_ledger_name"],
			)
		}

	def test_one_ledger_per_head_rate_and_side_is_suggested(self):
		stats = suggest_rate_maps(CO)
		rows = self.rows()
		self.assertEqual(rows[(self.inp, 9)], "CGST Purchase @ 9%")
		self.assertEqual(rows[(self.inp, 2.5)], "CGST Purchase @2.5%")
		self.assertEqual(rows[(self.out, 9)], "CGST Sales @ 9%")
		self.assertNotIn((self.igst, 18), rows, "two IGST purchase ledgers at 18%: left for a person")
		self.assertEqual((stats["created"], stats["ambiguous"]), (3, 1))

	def test_a_reverse_charge_account_takes_only_a_reverse_charge_ledger(self):
		rcm = frappe.get_all("Account", filters={"is_group": 0}, pluck="name", limit=4)[3]
		self.gst_accounts.append(
			frappe._dict(
				account_type="Purchase Reverse Charge",
				cgst_account=rcm,
				sgst_account="",
				igst_account=self.igst,
				cess_account="",
			)
		)
		mirror("CGST Purchase RCM @ 9%", head="CGST", rate=9)
		suggest_rate_maps(CO)
		rows = self.rows()
		self.assertEqual(rows[(rcm, 9)], "CGST Purchase RCM @ 9%")
		self.assertEqual(
			rows[(self.inp, 9)], "CGST Purchase @ 9%", "the RCM ledger does not make input ambiguous"
		)
		self.assertNotIn((rcm, 2.5), rows, "no RCM ledger at 2.5%: not the regular one")
		self.assertNotIn((self.igst, 18), [key for key in rows if key[0] == self.igst])

	def test_a_row_already_there_is_kept(self):
		frappe.get_doc(
			{
				"doctype": RATE_MAP_DOCTYPE,
				"account": self.inp,
				"gst_rate": 9,
				"tally_company": CO,
				"tally_ledger_name": "CGST Purchase @ 9%",
				"mapping_source": "Manual",
			}
		).insert(ignore_permissions=True)
		stats = suggest_rate_maps(CO)
		self.assertEqual(stats["kept"], 1)
		self.assertEqual(
			frappe.db.get_value(RATE_MAP_DOCTYPE, {"account": self.inp, "gst_rate": 9}, "mapping_source"),
			"Manual",
		)


class TestHeader(IntegrationTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		mirror(
			"Acme Polymer Pvt Ltd",
			tax_type="",
			gstin="26AAACZ1234K1ZZ",
			party_state="Dadra & Nagar Haveli and Daman & Diu",
			gst_registration_type="Regular",
			country_of_residence="India",
		)
		mirror(
			"Globex Labs",
			tax_type="",
			country_of_residence="Congo,Democratic Republic Of The",
			gst_registration_type="Unknown",
		)
		mirror("Local Party", tax_type="", party_state="Maharashtra", country_of_residence="India")

	def header(self, party, **doc):
		return party_gst_header(
			invoice(**doc),
			party_ledger=party,
			tally_company=CO,
			gstin_field="supplier_gstin",
			address_field="supplier_address",
		)

	def test_the_party_ledger_in_tally_comes_first(self):
		self.assertEqual(
			self.header(
				"Acme Polymer Pvt Ltd", supplier_gstin="26XXXXX0000X1ZZ", place_of_supply="27-Maharashtra"
			),
			{
				"registration_type": "Regular",
				"state": "Dadra & Nagar Haveli and Daman & Diu",
				"country": "India",
				"party_gstin": "26AAACZ1234K1ZZ",
				"place_of_supply": "Maharashtra",
			},
		)

	def test_a_party_outside_india_gets_only_its_country_as_tally_spells_it(self):
		self.assertEqual(
			self.header("Globex Labs", place_of_supply="96-Other Countries"),
			{"country": "Congo,Democratic Republic Of The"},
		)

	def test_a_party_outside_india_unknown_to_tally_gets_no_header(self):
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": "Abroad",
				"address_line1": "1 Main St",
				"city": "Kinshasa",
				"country": "Congo, The Democratic Republic of the",
			}
		)
		address.flags.ignore_mandatory = True
		address.insert(ignore_permissions=True)
		self.assertEqual(
			self.header("Not In Tally", supplier_address=address.name, place_of_supply="96-Other Countries"),
			{},
			"ERPNext's spelling of the country is not Tally's, so none is sent",
		)

	def test_erpnext_fills_what_the_ledger_lacks(self):
		got = self.header(
			"Local Party",
			supplier_gstin="27AAAPZ1234K1ZM",
			gst_category="Registered Regular",
			place_of_supply="27-Maharashtra",
		)
		self.assertEqual(got["party_gstin"], "27AAAPZ1234K1ZM")
		self.assertEqual(got["registration_type"], "Regular")
		self.assertEqual(got["state"], "Maharashtra")

	def test_a_party_unknown_to_tally_spells_states_as_tally_does(self):
		self.assertEqual(
			tally_state("Dadra and Nagar Haveli and Daman and Diu", CO),
			"Dadra & Nagar Haveli and Daman & Diu",
		)
		got = self.header(
			"Not In Tally",
			supplier_gstin="26AAACZ1234K1ZZ",
			gst_category="Registered Regular",
			place_of_supply="26-Dadra and Nagar Haveli and Daman and Diu",
		)
		self.assertEqual(
			got,
			{
				"registration_type": "Regular",
				"party_gstin": "26AAACZ1234K1ZZ",
				"place_of_supply": "Dadra & Nagar Haveli and Daman & Diu",
			},
		)

	def test_unknown_registration_type_is_not_sent(self):
		frappe.db.set_value(
			"Tally Ledger", {"ledger_name": "Local Party"}, "gst_registration_type", "Unknown"
		)
		self.assertNotIn("registration_type", self.header("Local Party"))

	def test_without_india_compliance_the_address_gives_only_its_country(self):
		# Gst_state is an India Compliance column; asking for it without the app is a database error.
		from unittest.mock import patch

		real_get_value, asked = frappe.db.get_value, []

		def get_value(doctype, name, fields=None, *a, **k):
			if doctype == "Address":
				asked.append(list(fields))
				return frappe._dict(country="India")
			return real_get_value(doctype, name, fields, *a, **k)

		meta = frappe.get_meta("Address")
		with (
			patch.object(type(meta), "has_field", lambda self, f: False if f == "gst_state" else True),
			patch.object(frappe.db, "get_value", get_value),
		):
			got = self.header(
				"Not In Tally",
				supplier_address="ADDR-1",
				supplier_gstin="27AAAPZ1234K1ZM",
				gst_category="Registered Regular",
			)
		self.assertEqual(asked, [["country"]])
		self.assertEqual(got["country"], "India")

	def test_place_of_supply_codes(self):
		self.assertEqual(state_of_place_of_supply("27-Maharashtra"), "Maharashtra")
		self.assertEqual(state_of_place_of_supply("96-Other Countries"), "")
		self.assertEqual(state_of_place_of_supply(""), "")

	def test_the_header_reaches_the_xml(self):
		payload = {
			"date": "2026-11-19",
			"party_ledger": "Acme Polymer Pvt Ltd",
			"party_amount": 118.0,
			"bill_ref": "B-1",
			"narration": "n [R]",
			"remote_id": "R",
			"supplier_invoice_no": "",
			"supplier_invoice_date": "",
			"inventory_lines": [],
			"ledger_lines": [
				{"ledger": "Purchase", "amount": 100.0},
				{"ledger": "IGST Purchase @ 18%", "amount": 18.0},
			],
			"gst_header": {
				"registration_type": "Regular",
				"party_gstin": "26AAACZ1234K1ZZ",
				"place_of_supply": "Maharashtra",
			},
		}
		xml = render_import(purchase_voucher_from_payload(payload), "Co")
		for tag in (
			"<GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>",
			"<PARTYGSTIN>26AAACZ1234K1ZZ</PARTYGSTIN>",
			"<PLACEOFSUPPLY>Maharashtra</PLACEOFSUPPLY>",
		):
			self.assertIn(tag, xml)
		self.assertNotIn("<STATENAME>", xml)


class TestDiscovery(IntegrationTestCase):
	# The shape a client's Tally exported (collection FETCH of these fields, 2026-11-26).
	XML = """<ENVELOPE><BODY><DATA><COLLECTION>
	<LEDGER NAME="CGST Purchase @ 9%"><PARENT>GST</PARENT><TAXTYPE>GST</TAXTYPE><GSTDUTYHEAD>CGST</GSTDUTYHEAD><RATEOFTAXCALCULATION> 9</RATEOFTAXCALCULATION></LEDGER>
	<LEDGER NAME="Aakar Marketing"><PARENT>Sundry Creditors</PARENT><PARTYGSTIN>27AAAPZ1234K1ZM</PARTYGSTIN><LEDSTATENAME>Maharashtra</LEDSTATENAME><GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE><COUNTRYOFRESIDENCE>India</COUNTRYOFRESIDENCE><RATEOFTAXCALCULATION>0</RATEOFTAXCALCULATION></LEDGER>
	<LEDGER NAME="Globex Labs"><PARENT>Sundry Debtors - Export</PARENT><GSTREGISTRATIONTYPE>&#4; Unknown</GSTREGISTRATIONTYPE><COUNTRYOFRESIDENCE>Congo,Democratic Republic Of The</COUNTRYOFRESIDENCE></LEDGER>
	</COLLECTION></DATA></BODY></ENVELOPE>"""

	def setUp(self):
		self.addCleanup(frappe.db.rollback)

	def test_rates_and_party_gst_are_read_and_mirrored(self):
		from tally_connector.tally_connector.sync.discovery import _upsert_ledgers
		from tally_connector.tally_connector.xml_reader import parse_ledgers

		records = {r.name: r for r in parse_ledgers(self.XML)}
		self.assertEqual(records["CGST Purchase @ 9%"].tax_rate, 9.0)
		self.assertEqual(
			(
				records["Aakar Marketing"].state,
				records["Aakar Marketing"].registration_type,
				records["Aakar Marketing"].country,
			),
			("Maharashtra", "Regular", "India"),
		)
		self.assertEqual(
			records["Globex Labs"].registration_type, "Unknown", "Tally's list marker is dropped"
		)
		_upsert_ledgers(CO, list(records.values()), frappe.utils.now_datetime())
		row = frappe.db.get_value(
			"Tally Ledger",
			{"tally_company": CO, "ledger_name": "Aakar Marketing"},
			["party_state", "gst_registration_type", "country_of_residence"],
			as_dict=True,
		)
		self.assertEqual(
			(row.party_state, row.gst_registration_type, row.country_of_residence),
			("Maharashtra", "Regular", "India"),
		)
		self.assertEqual(
			frappe.db.get_value(
				"Tally Ledger", {"tally_company": CO, "ledger_name": "CGST Purchase @ 9%"}, "tax_rate"
			),
			9.0,
		)


class TestForeignCurrencyAmounts(IntegrationTestCase):
	"""A dollar line was read as rupees (the first number), 94 times too small."""

	def test_the_amount_in_rupees_is_the_part_after_the_equals_sign(self):
		from tally_connector.tally_connector.xml_reader import parse_tally_amount

		self.assertEqual(
			parse_tally_amount("-10500.00 $ @ ₹ 94.476/ $ = -₹ 991998.00"), (-991998.0, -10500.0, "$")
		)
		self.assertEqual(
			parse_tally_amount("-10500.00 $ @ ? 94.476/ $ = -? 991998.00"), (-991998.0, -10500.0, "$")
		)
		self.assertEqual(
			parse_tally_amount("501970.00 € @ ₹ 100/ € = ₹ 50197000.00"), (50197000.0, 501970.0, "€")
		)
		self.assertEqual(parse_tally_amount("-4,933,659.06"), (-4933659.06, 0.0, ""))

	def test_a_foreign_currency_payment_is_read_in_rupees_not_dollars(self):
		from tally_connector.tally_connector.sync.payment_inbound import build_payment_entry
		from tally_connector.tally_connector.xml_reader import parse_vouchers

		xml = """<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><GUID>G-FX</GUID><DATE>20261024</DATE><VOUCHERTYPENAME>Payment</VOUCHERTYPENAME><PARTYLEDGERNAME>Import Supplier</PARTYLEDGERNAME>
		<ALLLEDGERENTRIES.LIST><LEDGERNAME>Import Supplier</LEDGERNAME><AMOUNT>-10500.00 $ @ ₹ 94.476/ $ = -₹ 991998.00</AMOUNT>
		<BILLALLOCATIONS.LIST><NAME>INV-9</NAME><BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>-10500.00 $ @ ₹ 94.476/ $ = -₹ 991998.00</AMOUNT></BILLALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>
		<ALLLEDGERENTRIES.LIST><LEDGERNAME>SAMPLE BANK EEFC</LEDGERNAME><AMOUNT>10500.00 $ @ ₹ 94.476/ $ = ₹ 991998.00</AMOUNT></ALLLEDGERENTRIES.LIST>
		</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"""
		voucher = parse_vouchers(xml)[0]
		party = next(e for e in voucher.entries if e.ledger == "Import Supplier")
		self.assertEqual((party.amount, party.currency, party.foreign_amount), (991998.0, "$", 10500.0))
		self.assertEqual(party.bills[0].amount, 991998.0)
		# It is imported in the payable account's currency, not refused: here the supplier is unknown.
		with self.assertRaisesRegex(MappingError, "No Supplier found"):
			build_payment_entry(voucher, frappe._dict(tally_company="Co", erpnext_company="Co"))

	def test_read_back_takes_the_rupees_of_a_foreign_currency_leg(self):
		from decimal import Decimal

		from tally_connector.tally_connector.sync.readback import _amount

		self.assertEqual(_amount("-100.00 $ @ ₹ 106.20/ $ = -₹ 10620.00"), Decimal("-10620.00"))
		self.assertEqual(_amount("100.00 $ @ ₹ 90/ $ = ₹ 9000.00"), Decimal("9000.00"))
		self.assertEqual(_amount("-10620.00"), Decimal("-10620.00"))

	def test_discovery_reads_currencies(self):
		from tally_connector.tally_connector.xml_reader import parse_currencies

		xml = """<ENVELOPE><BODY><DESC><CMPINFO><CURRENCY>2</CURRENCY></CMPINFO></DESC><DATA><COLLECTION>
		<CURRENCY NAME="$"><EXPANDEDSYMBOL>US Dollar</EXPANDEDSYMBOL><MAILINGNAME>US Dollar</MAILINGNAME></CURRENCY>
		<CURRENCY NAME="₹"><EXPANDEDSYMBOL>INR</EXPANDEDSYMBOL></CURRENCY></COLLECTION></DATA></BODY></ENVELOPE>"""
		self.assertEqual(
			[(c.name, c.expanded_symbol) for c in parse_currencies(xml)], [("$", "US Dollar"), ("₹", "INR")]
		)
