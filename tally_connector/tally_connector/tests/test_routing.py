# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
B4: two Tally companies on one site. Each request's company is read from the XML the fake Tally
really received. The last class proves one company changes nothing: no override, no log filter.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.api import auto_match_ledgers, discover_masters
from tally_connector.tally_connector.sync import circuit, routing
from tally_connector.tally_connector.sync import documents as D
from tally_connector.tally_connector.sync import masters as M
from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.sync.discovery import run_discovery
from tally_connector.tally_connector.sync.outbox import (
	already_synced,
	find_log,
	get_settings,
	process_sync_log,
)
from tally_connector.tally_connector.tally_client import TallyResponse
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import (
	configure_settings,
	disable_connector,
	isolate_from_workers,
)
from tally_connector.tally_connector.tests.test_document_engine import DOCTYPE, WidgetAdapter
from tally_connector.tally_connector.tests.test_document_lifecycle import FakeDoc

TALLY_A, TALLY_B = "Routing Co A", "Routing Co B"
ERP_A, ERP_B = "_Test Company", "_Test Company 1"
RULES = [{"document": "Purchase Invoice", "direction": "ERPNext to Tally", "enabled": 1}]


def company_of(xml):
	found = re.search(r"<SVCURRENTCOMPANY>(.*?)</SVCURRENTCOMPANY>", xml)
	return found.group(1) if found else None


def two_companies(**overrides):
	return configure_settings(
		tally_companies=[
			{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1},
			{"tally_company": TALLY_B, "erpnext_company": ERP_B, "enabled": 1},
		],
		sync_rules=RULES,
		**overrides,
	)


class RoutingCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.jobs = isolate_from_workers(self)
		circuit.close_circuit()
		frappe.db.delete("Tally Sync Log")
		self.addCleanup(self._back_to_one)

	def _back_to_one(self):
		frappe.db.delete("Tally Sync Log")
		frappe.local.tally_connection = None
		disable_connector()
		settings = frappe.get_single("Tally Settings")
		settings.set("tally_companies", [])
		settings.save(ignore_permissions=True)
		frappe.db.commit()


class TestConnections(RoutingCase):
	def test_only_enabled_rows_and_in_table_order(self):
		configure_settings(
			tally_companies=[
				{"tally_company": TALLY_B, "erpnext_company": ERP_B, "enabled": 1},
				{"tally_company": "Closed", "enabled": 0},
				{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1},
			]
		)
		self.assertEqual([c.tally_company for c in routing.connections()], [TALLY_B, TALLY_A])

	def test_one_row_is_not_routed(self):
		configure_settings(
			tally_companies=[{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1}]
		)
		self.assertEqual(routing.routed_connections(), [])

	def test_two_enabled_rows_need_an_erp_company_each(self):
		with self.assertRaisesRegex(frappe.ValidationError, f"{TALLY_B} has none"):
			configure_settings(
				tally_companies=[
					{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1},
					{"tally_company": TALLY_B, "enabled": 1},
				]
			)

	def test_a_disabled_row_without_erp_is_allowed(self):
		configure_settings(
			tally_companies=[
				{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1},
				{"tally_company": TALLY_B, "enabled": 0},
			]
		)

	def test_get_settings_answers_for_the_active_company_and_saves_nothing(self):
		two_companies()
		with routing.using(routing.Connection(TALLY_B, ERP_B)):
			settings = get_settings()
			self.assertEqual((settings.tally_company, settings.erpnext_company), (TALLY_B, ERP_B))
		self.assertEqual(get_settings().tally_company, TALLY_A)
		self.assertEqual(frappe.db.get_single_value("Tally Settings", "tally_company"), TALLY_A)

	def test_using_restores_after_an_error(self):
		with self.assertRaises(ValueError):
			with routing.using(routing.Connection(TALLY_B)):
				raise ValueError
		self.assertIsNone(routing.active())

	def test_merged_answer(self):
		a, b = routing.Connection(TALLY_A), routing.Connection(TALLY_B)
		merged = routing._merged(
			[
				(a, {"ok": True, "mapped": 2, "message": "fine"}),
				(b, {"ok": False, "mapped": 3, "message": "bad"}),
			]
		)
		self.assertIs(merged["ok"], False)
		self.assertEqual(merged["mapped"], 5)
		self.assertEqual(merged["message"], f"{TALLY_A}: fine | {TALLY_B}: bad")
		self.assertEqual(set(merged["by_company"]), {TALLY_A, TALLY_B})


class TestVouchers(RoutingCase):
	def setUp(self):
		super().setUp()
		two_companies()
		self.docs = {}
		real_get_doc, real_get_value = frappe.get_doc, frappe.db.get_value

		def get_doc(*a, **k):
			if len(a) == 2 and a[0] == DOCTYPE and a[1] in self.docs:
				return self.docs[a[1]]
			return real_get_doc(*a, **k)

		def get_value(doctype, *a, **k):
			if doctype == DOCTYPE and a and a[0] in self.docs and a[1] == "company":
				return self.docs[a[0]]["company"]
			return real_get_value(doctype, *a, **k)

		for target, new in (("frappe.get_doc", get_doc), ("frappe.db.get_value", get_value)):
			p = patch(target, new)
			p.start()
			self.addCleanup(p.stop)
		p = patch.dict(D._loaded, {DOCTYPE: WidgetAdapter()})
		p.start()
		self.addCleanup(p.stop)

	def doc(self, name, company):
		self.docs[name] = FakeDoc({"doctype": DOCTYPE, "name": name, "company": company, "docstatus": 1})
		return name

	def test_a_document_goes_to_its_own_company(self):
		for name, erp, tally in (("W-A", ERP_A, TALLY_A), ("W-B", ERP_B, TALLY_B)):
			D.sync_document(DOCTYPE, self.doc(name, erp), trigger="submit")
			row = frappe.db.get_value(
				"Tally Sync Log", {"reference_name": name}, ["tally_company", "request_xml"], as_dict=True
			)
			self.assertEqual(row.tally_company, tally)
			self.assertEqual(company_of(row.request_xml), tally)

	def test_a_company_with_no_row_is_not_routed(self):
		seen = []
		with patch.object(routing, "using", wraps=routing.using) as using:
			D.sync_document(DOCTYPE, self.doc("W-X", "_Test Company 2"), trigger="submit")
			seen = [c.args[0] for c in using.call_args_list]
		self.assertEqual(seen, [None])

	def test_the_queued_row_is_pushed_for_its_company(self):
		D.sync_document(DOCTYPE, self.doc("W-B", ERP_B), trigger="submit")
		log = find_log_any("W-B")
		sent = {}

		def post(client, xml, timeout=None):
			if "ERPNextCompanyCounters" in xml:
				# The company check before a push names no company; answer that B is loaded.
				return TallyResponse(
					ok=True,
					raw=f'<ENVELOPE><BODY><DATA><COLLECTION><COMPANY NAME="{TALLY_B}"><ALTVCHID> 1</ALTVCHID></COMPANY></COLLECTION></DATA></BODY></ENVELOPE>',
				)
			sent["settings_company"] = get_settings().tally_company
			sent["xml_company"] = company_of(xml)
			return TallyResponse(ok=False, raw="", error="stop here")

		with patch("tally_connector.tally_connector.tally_client.TallyClient.post_xml", post):
			process_sync_log(log, force=True)
		self.assertEqual(sent, {"settings_company": TALLY_B, "xml_company": TALLY_B})
		self.assertIsNone(routing.active())


def find_log_any(reference):
	return frappe.db.get_value("Tally Sync Log", {"reference_name": reference}, "name")


class TestLookups(RoutingCase):
	def _row(self, company, status="Synced", guid="G"):
		return (
			frappe.get_doc(
				{
					"doctype": "Tally Sync Log",
					"reference_doctype": "UOM",
					"reference_name": "Nos",
					"direction": "ERPNext to Tally",
					"status": status,
					"tally_guid": guid,
					"tally_company": company,
				}
			)
			.insert(ignore_permissions=True, ignore_links=True)
			.name
		)

	def test_inside_a_company_only_its_rows_count(self):
		two_companies()
		row_a = self._row(TALLY_A)
		with routing.using(routing.Connection(TALLY_A)):
			self.assertEqual(find_log("UOM", "Nos"), row_a)
			self.assertTrue(already_synced("UOM", "Nos"))
		with routing.using(routing.Connection(TALLY_B)):
			self.assertEqual(find_log("UOM", "Nos"), "")
			self.assertFalse(already_synced("UOM", "Nos"))

	def test_a_row_is_stamped_when_made(self):
		two_companies()
		row = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "UOM",
				"reference_name": "A",
				"direction": "ERPNext to Tally",
			}
		)
		row.insert(ignore_permissions=True, ignore_links=True)
		self.assertEqual(row.tally_company, TALLY_A)
		with routing.using(routing.Connection(TALLY_B)):
			row = frappe.get_doc(
				{
					"doctype": "Tally Sync Log",
					"reference_doctype": "UOM",
					"reference_name": "B",
					"direction": "ERPNext to Tally",
				}
			)
			row.insert(ignore_permissions=True, ignore_links=True)
		self.assertEqual(row.tally_company, TALLY_B)


class TestMasters(RoutingCase):
	def test_a_master_goes_to_every_company_with_its_own_row(self):
		two_companies()
		seen = []

		def inner(*a, **k):
			seen.append(routing.active().tally_company)
			return {"ok": True, "status": "Pending", "message": "m"}

		wrapped = routing.per_connection(inner)
		result = wrapped("Nos", trigger="update")
		self.assertEqual(seen, [TALLY_A, TALLY_B])
		self.assertEqual(result["status"], "Pending")

	def test_inside_a_company_a_master_goes_only_there(self):
		two_companies()
		seen = []
		wrapped = routing.per_connection(lambda: seen.append(routing.active().tally_company))
		with routing.using(routing.Connection(TALLY_B)):
			wrapped()
		self.assertEqual(seen, [TALLY_B])

	def test_real_sync_functions_are_routed(self):
		from tally_connector.tally_connector.sync import stock_masters as SM

		for fn in (M.sync_party_ledger, SM.sync_uom, SM.sync_item_group, SM.sync_item):
			self.assertTrue(hasattr(fn, "__wrapped__"), fn.__name__)


class TestPullsAndDiscovery(RoutingCase):
	def setUp(self):
		super().setUp()
		two_companies(tally_base_url="http://127.0.0.1:9000")
		frappe.db.delete("Tally Godown", {"tally_company": ("in", [TALLY_A, TALLY_B])})
		self.tally = FakeTally(company=TALLY_A)
		self.tally.loaded_companies = [TALLY_A, TALLY_B]  # discovery asks first
		p = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		p.start()
		self.addCleanup(p.stop)
		self.addCleanup(frappe.db.rollback)

	def test_manual_discovery_reads_both_companies(self):
		result = discover_masters()
		self.assertEqual(set(result["by_company"]), {TALLY_A, TALLY_B})
		for company in (TALLY_A, TALLY_B):
			self.assertTrue(
				frappe.db.exists("Tally Godown", {"tally_company": company, "godown_name": "Main Location"})
			)
		self.assertIn(TALLY_B, result["message"])

	def test_scheduled_discovery_reads_both_and_one_failure_does_not_stop_the_other(self):
		from tally_connector.tally_connector import tasks

		seen = []

		def discover(settings=None):
			company = get_settings().tally_company
			seen.append(company)
			if company == TALLY_A:
				raise RuntimeError("A is down")

		with (
			patch("tally_connector.tally_connector.sync.discovery.run_discovery", discover),
			patch("frappe.log_error"),
		):
			tasks.discover_tally_masters()
		self.assertEqual(seen, [TALLY_A, TALLY_B])

	def test_a_stale_settings_argument_is_not_used_inside_a_company(self):
		stale = get_settings()
		with routing.using(routing.Connection(TALLY_B, ERP_B)):
			self.assertEqual(run_discovery(stale)["tally_company"], TALLY_B)

	def test_the_poll_pulls_each_company_with_its_own_settings(self):
		frappe.db.set_value("Tally Sync Rule", {"parent": "Tally Settings"}, "document", P.RULE_DOCUMENT)
		frappe.db.set_value("Tally Sync Rule", {"parent": "Tally Settings"}, "direction", "Tally to ERPNext")
		seen = []

		def pull(settings=None, trigger="manual", from_date=None, side="Pay"):
			seen.append(get_settings().tally_company)
			if get_settings().tally_company == TALLY_A:
				raise RuntimeError("A is down")

		with patch.object(P, "pull_payments", pull), patch("frappe.log_error"):
			P.poll_tally_payments()
		self.assertEqual(seen, [TALLY_A, TALLY_B])

	def test_a_pull_only_checks_its_own_companys_imports_for_deletion(self):
		for company, guid, masterid in ((TALLY_A, "GA", "5"), (TALLY_B, "GB", "6")):
			frappe.get_doc(
				{
					"doctype": "Tally Sync Log",
					"reference_doctype": "Payment Entry",
					"direction": "Tally to ERPNext",
					"status": "Synced",
					"tally_guid": guid,
					"tally_company": company,
					"payload": frappe.as_json({"date": "2026-10-01", "masterid": masterid}),
				}
			).insert(ignore_permissions=True, ignore_links=True)
		looked = []

		def lookup(client, company, masterid, voucher_date=""):
			looked.append((company, masterid))
			guid = {"5": "GA", "6": "GB"}[masterid]
			return P.readback.ReadBack(P.readback.FOUND, shape=P.readback.VoucherShape(guid=guid))

		with patch.object(P.readback, "lookup", lookup), routing.using(routing.Connection(TALLY_B, ERP_B)):
			P._flag_deleted_vouchers(None, TALLY_B, "2026-09-01", "2026-11-01", set())
		self.assertEqual(looked, [(TALLY_B, "6")])

	def test_auto_match_runs_per_company(self):
		seen = []

		def match(**kw):
			seen.append(get_settings().tally_company)
			return {"mapped": 2, "total": 3}

		with patch("tally_connector.tally_connector.sync.mapping.run_auto_match", match):
			result = auto_match_ledgers()
		self.assertEqual(seen, [TALLY_A, TALLY_B])
		self.assertEqual((result["mapped"], result["total"]), (4, 6))


class TestOneCompanyChangesNothing(RoutingCase):
	def setUp(self):
		super().setUp()
		configure_settings(
			tally_companies=[{"tally_company": TALLY_A, "erpnext_company": ERP_A, "enabled": 1}]
		)

	def test_no_override_but_rows_are_still_this_companys(self):
		seen = []
		routing.for_each(lambda: seen.append(routing.active()))
		self.assertEqual(seen, [None])
		# One company still filters, so switching to another company starts clean.
		self.assertEqual(routing.log_filter(), {"tally_company": TALLY_A})

	def test_a_document_is_not_even_looked_up(self):
		with patch("frappe.db.get_value") as get_value:
			with routing.for_document("Purchase Invoice", "X"):
				self.assertIsNone(routing.active())
		get_value.assert_not_called()

	def test_an_old_row_is_found_once_the_backfill_stamps_it(self):
		"""Lookups always filter by company, so a blank row counts only after the patch stamps it."""
		from tally_connector.patches.v1_0.backfill_sync_log_company import execute

		row = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "UOM",
				"reference_name": "Old",
				"direction": "ERPNext to Tally",
				"status": "Synced",
				"tally_guid": "G",
			}
		)
		row.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("Tally Sync Log", row.name, "tally_company", "")
		self.assertEqual(find_log("UOM", "Old"), "")
		execute()
		self.assertEqual(find_log("UOM", "Old"), row.name)
		self.assertTrue(already_synced("UOM", "Old"))

	def test_rows_of_another_company_are_not_this_companys(self):
		row = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "UOM",
				"reference_name": "Elsewhere",
				"direction": "ERPNext to Tally",
				"status": "Synced",
				"tally_guid": "G",
			}
		)
		row.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("Tally Sync Log", row.name, "tally_company", TALLY_B)
		self.assertEqual(find_log("UOM", "Elsewhere"), "")
		self.assertFalse(already_synced("UOM", "Elsewhere"))

	def test_the_backfill_patch_stamps_only_blank_rows(self):
		from tally_connector.patches.v1_0.backfill_sync_log_company import execute

		for reference, company in (("Blank", ""), ("Other", TALLY_B)):
			row = frappe.get_doc(
				{
					"doctype": "Tally Sync Log",
					"reference_doctype": "UOM",
					"reference_name": reference,
					"direction": "ERPNext to Tally",
				}
			)
			row.insert(ignore_permissions=True, ignore_links=True)
			frappe.db.set_value("Tally Sync Log", row.name, "tally_company", company)
		execute()
		self.assertEqual(
			frappe.db.get_value("Tally Sync Log", {"reference_name": "Blank"}, "tally_company"), TALLY_A
		)
		self.assertEqual(
			frappe.db.get_value("Tally Sync Log", {"reference_name": "Other"}, "tally_company"), TALLY_B
		)
