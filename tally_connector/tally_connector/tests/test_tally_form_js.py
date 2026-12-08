# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""B5: the shared form helper and the seven scripts on it, run in node with a stub of the Frappe desk."""

import json
import os
import shutil
import subprocess
import unittest

import frappe

from tally_connector import hooks

JS = frappe.get_app_path("tally_connector", "public", "js")
API = "tally_connector.tally_connector.api."

HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const [dir, script, input] = [process.argv[1], process.argv[2], JSON.parse(process.argv[3])];
const seen = { indicators: [], buttons: {}, calls: [], routes: [], alerts: [], reloaded: 0 };
const handlers = {};
const sandbox = {
	__: (text, args) => (args || []).reduce((t, a, i) => t.replace(`{${i}}`, a), text),
	console,
	frappe: {
		provide(name) { sandbox[name] = sandbox[name] || {}; },
		model: {
			can_read: () => input.can_read !== false,
			can_write: () => input.can_write !== false,
		},
		ui: { form: { on: (dt, h) => (handlers[dt] = h) } },
		call: (o) => { seen.calls.push(o); o.callback({ message: input.reply }); },
		set_route: (...a) => seen.routes.push(a),
		show_alert: (a) => seen.alerts.push(a),
	},
};
vm.createContext(sandbox);
for (const f of ["tally_form.js", script]) vm.runInContext(fs.readFileSync(`${dir}/${f}`, "utf8"), sandbox);
const frm = {
	doctype: input.doctype,
	doc: Object.assign({ name: "DOC-1", docstatus: 0 }, input.doc),
	is_new: () => !!input.is_new,
	dashboard: { add_indicator: (label, color) => seen.indicators.push([label, color]) },
	add_custom_button: (label, fn, group) => { seen.buttons[label] = group; seen[label] = fn; },
	reload_doc: () => seen.reloaded++,
};
handlers[input.doctype].refresh(frm);
for (const label of input.click || []) seen[label]();
const { calls, ...rest } = seen;
console.log(JSON.stringify({ ...rest, calls: calls.map(({ callback, ...c }) => c), handlers: Object.keys(handlers) }));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TestTallyFormScripts(unittest.TestCase):
	def run_form(self, script, **form):
		out = subprocess.run(
			["node", "-e", HARNESS, "--", JS, script, json.dumps(form)],
			capture_output=True,
			text=True,
			check=True,
		)
		return json.loads(out.stdout)

	def test_each_form_calls_its_own_method(self):
		for script, doctype, method, submitted in (
			("purchase_invoice.js", "Purchase Invoice", "sync_purchase_invoice", True),
			("item.js", "Item", "sync_item", False),
			("item_group.js", "Item Group", "sync_item_group", False),
			("uom.js", "UOM", "sync_uom", False),
		):
			r = self.run_form(
				script, doctype=doctype, doc={"docstatus": 1 if submitted else 0}, click=["Sync to Tally"]
			)
			self.assertEqual(r["calls"][0]["method"], API + method)
			self.assertEqual(r["calls"][0]["args"], {"name": "DOC-1"})
			self.assertTrue(r["calls"][0]["freeze"])

	def test_a_payment_entry_comes_from_tally_so_it_has_no_push_button(self):
		# Status and log only.
		r = self.run_form(
			"payment_entry.js", doctype="Payment Entry", doc={"docstatus": 1, "tally_sync_status": "Synced"}
		)
		self.assertNotIn("Sync to Tally", r["buttons"])
		self.assertNotIn("Sync to Tally (already synced)", r["buttons"])
		self.assertIn("View Sync Log", r["buttons"])

	def test_both_parties_send_their_doctype(self):
		for doctype in ("Customer", "Supplier"):
			r = self.run_form("party.js", doctype=doctype, click=["Sync to Tally"])
			self.assertEqual(r["calls"][0]["method"], API + "sync_party")
			self.assertEqual(r["calls"][0]["args"], {"doctype": doctype, "name": "DOC-1"})
			self.assertEqual(r["calls"][0]["freeze_message"], "Queueing Tally ledger sync...")

	def test_a_draft_invoice_cannot_sync_but_shows_its_state(self):
		r = self.run_form(
			"purchase_invoice.js", doctype="Purchase Invoice", doc={"tally_sync_status": "Failed"}
		)
		self.assertEqual(r["buttons"], {"View Sync Log": "Tally"})
		self.assertEqual(r["indicators"], [["Tally: Failed", "red"]])

	def test_a_new_document_shows_nothing(self):
		r = self.run_form("item.js", doctype="Item", is_new=True, doc={"tally_sync_status": "Synced"})
		self.assertEqual((r["buttons"], r["indicators"]), ({}, []))

	def test_never_synced_has_no_status_and_no_log_button(self):
		r = self.run_form("item.js", doctype="Item")
		self.assertEqual(r["buttons"], {"Sync to Tally": "Tally"})
		self.assertEqual(r["indicators"], [])

	def test_status_colours(self):
		for status, color in (("Pending", "orange"), ("Synced", "green"), ("Failed", "red")):
			r = self.run_form("item.js", doctype="Item", doc={"tally_sync_status": status})
			self.assertEqual(r["indicators"], [[f"Tally: {status}", color]])

	def test_the_label_says_already_synced_only_with_a_guid(self):
		r = self.run_form("item.js", doctype="Item", doc={"tally_sync_status": "Synced", "tally_guid": "G"})
		self.assertIn("Sync to Tally (already synced)", r["buttons"])
		r = self.run_form("item.js", doctype="Item", doc={"tally_sync_status": "Synced"})
		self.assertIn("Sync to Tally", r["buttons"])

	def test_no_write_permission_hides_sync_not_the_log(self):
		r = self.run_form("item.js", doctype="Item", can_write=False, doc={"tally_sync_status": "Synced"})
		self.assertEqual(r["buttons"], {"View Sync Log": "Tally"})

	def test_no_read_on_the_log_hides_its_button(self):
		r = self.run_form("item.js", doctype="Item", can_read=False, doc={"tally_sync_status": "Synced"})
		self.assertEqual(r["buttons"], {"Sync to Tally": "Tally"})

	def test_view_log_filters_to_this_document(self):
		r = self.run_form(
			"item.js", doctype="Item", doc={"tally_sync_status": "Synced"}, click=["View Sync Log"]
		)
		self.assertEqual(
			r["routes"],
			[["List", "Tally Sync Log", {"reference_doctype": "Item", "reference_name": "DOC-1"}]],
		)

	def test_the_reply_reloads_and_alerts(self):
		r = self.run_form(
			"item.js", doctype="Item", click=["Sync to Tally"], reply={"ok": False, "message": "No"}
		)
		self.assertEqual(r["reloaded"], 1)
		self.assertEqual(r["alerts"], [{"message": "No", "indicator": "red"}])


class TestHooks(unittest.TestCase):
	def test_the_helper_loads_before_each_form_script(self):
		for doctype, script in (
			("Purchase Invoice", "purchase_invoice"),
			("Payment Entry", "payment_entry"),
			("Customer", "party"),
			("Supplier", "party"),
			("UOM", "uom"),
			("Item Group", "item_group"),
			("Item", "item"),
		):
			# Other apps' scripts may follow (a client added receipt_dimensions.js to Purchase Invoice).
			self.assertEqual(
				hooks.doctype_js[doctype][:2], ["public/js/tally_form.js", f"public/js/{script}.js"]
			)

	def test_the_shared_scripts_exist(self):
		self.assertEqual(
			hooks.doctype_js["Sales Invoice"], ["public/js/tally_form.js", "public/js/tally_sales_invoice.js"]
		)
		for path in ("tally_form", "party", "uom"):
			self.assertTrue(os.path.exists(os.path.join(JS, path + ".js")))
