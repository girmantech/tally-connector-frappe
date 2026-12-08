# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""B2: the engine on its own, with a made-up document. The real documents are in test_document_lifecycle."""

from __future__ import annotations

from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync import documents as D
from tally_connector.tally_connector.sync.outbox import VOUCHER_DOCTYPES, MappingError
from tally_connector.tally_connector.tests.helpers import configure_settings, isolate_from_workers
from tally_connector.tally_connector.tests.test_document_lifecycle import FakeDoc
from tally_connector.tally_connector.voucher_model import ACCOUNTING_VIEW, LedgerLine, TallyVoucher

EXTRA_TEST_RECORD_DEPENDENCIES = []
DOCTYPE = "Journal Entry"  # any DocType that really exists: the Sync Log links to it


class WidgetAdapter(D.DocumentAdapter):
	doctype = DOCTYPE
	voucher_type_name = "Journal"
	payload_key = "widget"
	calls: ClassVar[list] = []

	def rule_document(self, doc):
		return "Purchase Invoice"  # borrowed: the rule Select has no option for a made-up document

	def supports(self, doc):
		return doc.get("supported", True)

	def before_sync(self, doc):
		self.calls.append("before_sync")

	def build(self, doc, settings):
		if doc.get("gap"):
			raise MappingError("gap")
		voucher = TallyVoucher(
			"Journal",
			"2026-11-01",
			"n",
			"A",
			view=ACCOUNTING_VIEW,
			ledger_lines=(LedgerLine("A", 5, is_party=True), LedgerLine("B", -5)),
		)
		return D.Built({"company": settings.tally_company, "remote_id": "R"}, voucher)


class TestEngine(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.jobs = isolate_from_workers(self)
		circuit.close_circuit()
		WidgetAdapter.calls = []
		self.name = f"W-{frappe.generate_hash(length=8)}"
		real_get_doc = frappe.get_doc

		def get_doc(*args, **kwargs):
			if len(args) == 2 and args[0] == DOCTYPE and args[1] == self.name:
				return self.doc
			return real_get_doc(*args, **kwargs)

		self.doc = FakeDoc({"doctype": DOCTYPE, "name": self.name})
		for p in (
			patch("frappe.db.commit"),
			patch("frappe.get_doc", get_doc),
			patch("frappe.sendmail"),
			patch.dict(D.ADAPTERS, {DOCTYPE: f"{__name__}.WidgetAdapter"}),
			patch.dict(D._loaded, clear=False),
			patch.object(D, "set_source_fields"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(frappe.db.rollback)
		configure_settings(
			sync_rules=[{"document": "Purchase Invoice", "direction": "ERPNext to Tally", "enabled": 1}],
			tally_company="POC Test Company",
		)

	def test_an_unregistered_document_is_a_programming_error(self):
		with self.assertRaises(KeyError):
			D.adapter_for("ToDo")

	def test_the_adapter_is_built_once(self):
		self.assertIs(D.adapter_for(DOCTYPE), D.adapter_for(DOCTYPE))

	def test_a_new_document_needs_only_an_adapter_to_get_the_whole_lifecycle(self):
		D.on_submit(self.doc)
		method, kwargs = self.jobs[0]
		self.assertTrue(method.endswith("documents.run_sync_job"))
		self.assertEqual((kwargs["doctype"], kwargs["name"]), (DOCTYPE, self.name))

		D.run_sync_job(DOCTYPE, self.name)
		log = frappe.get_all(
			"Tally Sync Log", filters={"reference_name": self.name}, fields=["status", "request_xml"]
		)[0]
		self.assertEqual(log.status, "Pending")
		self.assertIn('VCHTYPE="Journal"', log.request_xml)
		self.assertEqual(WidgetAdapter.calls, ["before_sync"])

	def test_an_unsupported_document_is_ignored_without_a_trace(self):
		self.doc["supported"] = False
		D.on_submit(self.doc)
		D.on_cancel(self.doc)
		self.assertEqual(self.jobs, [])
		self.assertFalse(frappe.db.exists("Tally Sync Log", {"reference_name": self.name}))

	def test_the_payload_key_and_voucher_type_come_from_the_adapter(self):
		D.sync_document(DOCTYPE, self.name, trigger="auto")
		frappe.db.set_value(
			"Tally Sync Log", {"reference_name": self.name}, {"status": "Synced", "tally_masterid": "7"}
		)
		D.cancel_document(DOCTYPE, self.name)
		row = frappe.get_all(
			"Tally Sync Log", filters={"reference_name": self.name}, fields=["payload", "request_xml"]
		)[0]
		self.assertEqual(frappe.parse_json(row.payload)["widget"], self.name)
		self.assertIn('VCHTYPE="Journal" ACTION="Cancel"', row.request_xml)

	def test_a_setup_gap_uses_the_payload_key_and_is_not_queued(self):
		self.doc["gap"] = True
		result = D.sync_document(DOCTYPE, self.name, trigger="auto")
		self.assertEqual(result["status"], "Failed")
		row = frappe.get_all("Tally Sync Log", filters={"reference_name": self.name}, fields=["payload"])[0]
		self.assertEqual(frappe.parse_json(row.payload), {"widget": self.name, "error": "gap"})
		self.assertEqual(self.jobs, [])


class TestRegistry(IntegrationTestCase):
	def test_every_registered_document_is_treated_as_a_voucher_by_the_outbox(self):
		# The outbox decides by VOUCHER_DOCTYPES where the id goes and whether to read back. It
		# cannot import the engine, so the two lists are kept honest here.
		self.assertEqual(set(D.ADAPTERS), set(VOUCHER_DOCTYPES))


if __name__ == "__main__":
	import unittest

	unittest.main()
