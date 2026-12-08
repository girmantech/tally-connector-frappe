# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
C6: batch flags on the Stock Item.

Live shape (POC Test Company): ISBATCHWISEON, HASMFGDATE,
ISPERISHABLEON after BASEUNITS were kept by Create and turned on and off by Alter.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import stock_masters as M
from tally_connector.tally_connector.xml_builder import (
	build_stock_item_alter_xml,
	build_stock_item_create_xml,
)

KW = dict(company="Co", item_name="I", parent="G", base_unit="Nos")
SETTINGS = frappe._dict(tally_company="Co", gst_applicable_from="")


def item(**kw):
	return frappe._dict(name="ITEM-1", item_name="I", stock_uom="Nos", item_group="G", is_stock_item=1, **kw)


class TestXml(IntegrationTestCase):
	def test_an_item_without_batches_has_the_same_xml_as_before(self):
		for build in (build_stock_item_create_xml, build_stock_item_alter_xml):
			xml = build(**KW)
			self.assertNotIn("ISBATCHWISEON", xml)
			self.assertNotIn("HASMFGDATE", xml)
			self.assertNotIn("ISPERISHABLEON", xml)

	def test_flags_on_create_and_alter(self):
		for build in (build_stock_item_create_xml, build_stock_item_alter_xml):
			xml = build(**KW, has_batch_no=1, has_expiry_date=1)
			self.assertIn("<ISBATCHWISEON>Yes</ISBATCHWISEON>", xml)
			self.assertIn("<HASMFGDATE>Yes</HASMFGDATE>", xml)
			self.assertIn("<ISPERISHABLEON>Yes</ISPERISHABLEON>", xml)

	def test_batch_without_expiry(self):
		xml = build_stock_item_create_xml(**KW, has_batch_no=1, has_expiry_date=0)
		self.assertIn("<ISBATCHWISEON>Yes</ISBATCHWISEON>", xml)
		self.assertIn("<HASMFGDATE>Yes</HASMFGDATE>", xml)
		self.assertIn("<ISPERISHABLEON>No</ISPERISHABLEON>", xml)

	def test_turning_off_says_no(self):
		xml = build_stock_item_alter_xml(**KW, has_batch_no=0, has_expiry_date=0)
		self.assertIn("<ISBATCHWISEON>No</ISBATCHWISEON>", xml)
		self.assertIn("<HASMFGDATE>No</HASMFGDATE>", xml)
		self.assertIn("<ISPERISHABLEON>No</ISPERISHABLEON>", xml)


class TestPayload(IntegrationTestCase):
	def setUp(self):
		for name, value in (
			("_item_base_unit", "Nos"),
			("_stock_group_tally_name", "G"),
			("_queue_item_dependencies", []),
		):
			p = patch.object(M, name, return_value=value)
			p.start()
			self.addCleanup(p.stop)

	def build(self, doc, prev=None):
		if prev is None:
			return M.build_item_payload(doc, SETTINGS)
		stored = {
			"item_name": "I",
			"parent": "G",
			"base_unit": "Nos",
			"gst_hsn_code": "",
			"operation": "create",
			**prev,
		}
		with patch.object(M, "_stored_payload", return_value=stored):
			return M.build_item_payload(
				doc, SETTINGS, existing_log=frappe._dict(tally_guid="5", status="Synced")
			)

	def test_create_without_batches_has_no_keys(self):
		payload = self.build(item())
		self.assertNotIn("has_batch_no", payload)
		self.assertNotIn("has_expiry_date", payload)

	def test_create_with_batches(self):
		payload = self.build(item(has_batch_no=1, has_expiry_date=1))
		self.assertEqual((payload["has_batch_no"], payload["has_expiry_date"]), (1, 1))

	def test_expiry_without_batch_does_not_count(self):
		self.assertNotIn("has_expiry_date", self.build(item(has_expiry_date=1)))
		payload = self.build(item(has_expiry_date=1), prev={"has_batch_no": 1, "has_expiry_date": 1})
		self.assertEqual(payload["has_expiry_date"], 0)

	def test_a_synced_item_without_batches_stays_up_to_date(self):
		self.assertIsNone(self.build(item(), prev={}))

	def test_a_synced_item_that_gains_batches_is_altered(self):
		payload = self.build(item(has_batch_no=1), prev={})
		self.assertEqual(payload["operation"], "alter")
		self.assertEqual(payload["has_batch_no"], 1)

	def test_a_synced_item_that_gains_expiry_is_altered(self):
		payload = self.build(
			item(has_batch_no=1, has_expiry_date=1), prev={"has_batch_no": 1, "has_expiry_date": 0}
		)
		self.assertEqual((payload["operation"], payload["has_expiry_date"]), ("alter", 1))

	def test_a_synced_item_with_the_same_flags_is_not_pushed(self):
		self.assertIsNone(self.build(item(has_batch_no=1), prev={"has_batch_no": 1, "has_expiry_date": 0}))

	def test_an_item_that_loses_batches_sends_the_no(self):
		payload = self.build(item(), prev={"has_batch_no": 1, "has_expiry_date": 1})
		self.assertEqual((payload["has_batch_no"], payload["has_expiry_date"]), (0, 0))

	def test_the_flags_reach_the_xml_of_sync_item(self):
		doc = item(has_batch_no=1, has_expiry_date=1)
		doc.get = doc.get
		settings = frappe._dict(tally_company="Co", gst_applicable_from="", enabled=1)
		with (
			patch("frappe.get_doc", return_value=doc),
			patch.object(M, "get_settings", return_value=settings),
			patch.object(M, "is_connector_enabled", return_value=True),
			patch.object(M, "find_log", return_value=None),
			patch.object(M, "get_or_create_log", return_value="L") as log,
			patch.object(M, "set_source_fields"),
			patch.object(M, "enqueue_process_sync_log"),
			patch("frappe.db.commit"),
		):
			M.sync_item("ITEM-1", trigger="auto")
		self.assertIn("<ISBATCHWISEON>Yes</ISBATCHWISEON>", log.call_args.kwargs["request_xml"])
