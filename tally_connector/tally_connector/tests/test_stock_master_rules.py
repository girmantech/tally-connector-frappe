# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A5: UOM / Item Group / Item push on save only when a Sync Rule is on; dependency pushes stay."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import stock_masters as M
from tally_connector.tally_connector.sync.outbox import queue_dependency
from tally_connector.tally_connector.tests.helpers import (
	DEFAULT_TEST_SYNC_RULES,
	configure_settings,
	disable_connector,
	isolate_from_workers,
)

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]

CASES = (("UOM", "sync_uom"), ("Item Group", "sync_item_group"), ("Item", "sync_item"))


def rules(*extra):
	return [
		{"document": d, "direction": "ERPNext to Tally", "enabled": 1}
		for d in (*DEFAULT_TEST_SYNC_RULES, *extra)
	]


class TestStockMasterRules(IntegrationTestCase):
	def setUp(self):
		isolate_from_workers(self)
		disable_connector()
		self.addCleanup(disable_connector)

	def _spies(self):
		spies = {}
		for _doctype, fn in CASES:
			p = patch.object(M, fn, return_value={"ok": True})
			spies[fn] = p.start()
			self.addCleanup(p.stop)
		return spies

	def test_without_a_rule_nothing_is_pushed_on_save(self):
		configure_settings()  # Supplier, Customer, PI, PE only
		spies = self._spies()
		for doctype, _fn in CASES:
			doc = frappe._dict(doctype=doctype, name=f"X-{doctype}")
			M.on_insert(doc)
			M.on_update(doc)
		for _fn, spy in spies.items():
			spy.assert_not_called()

	def test_with_the_rule_on_insert_and_update_push(self):
		for doctype, fn in CASES:
			configure_settings(sync_rules=rules(doctype))
			spies = self._spies()
			doc = frappe._dict(doctype=doctype, name=f"X-{doctype}")
			M.on_insert(doc)
			M.on_update(doc)
			self.assertEqual(
				[c.kwargs["trigger"] for c in spies[fn].call_args_list], ["insert", "update"], doctype
			)
			for other, other_spy in spies.items():
				if other != fn:
					other_spy.assert_not_called()

	def test_a_rule_that_is_switched_off_does_not_push(self):
		rows = rules("Item")
		rows[-1]["enabled"] = 0
		configure_settings(sync_rules=rows)
		spies = self._spies()
		M.on_update(frappe._dict(doctype="Item", name="X-Item"))
		spies["sync_item"].assert_not_called()

	def test_a_rule_cannot_point_the_other_way(self):
		# An Item only goes from ERPNext to Tally; saving the settings sets the direction.
		rows = [r for r in rules() if r["document"] != "Item"]
		rows.append({"document": "Item", "direction": "Tally to ERPNext", "enabled": 1})
		settings = configure_settings(sync_rules=rows)
		self.assertEqual(
			next(r.direction for r in settings.sync_rules if r.document == "Item"), "ERPNext to Tally"
		)

	def test_the_three_documents_can_be_chosen_in_the_rule_list(self):
		# Proves the Select options reached the database (needs migrate on the site).
		settings = configure_settings(sync_rules=rules("Item Group", "UOM", "Item"))
		self.assertEqual(
			{r.document for r in settings.sync_rules},
			{*DEFAULT_TEST_SYNC_RULES, "Item Group", "UOM", "Item"},
		)

	def test_a_transaction_still_pushes_what_it_needs_without_a_rule(self):
		configure_settings()
		calls = []

		def fake_sync(name, trigger="manual"):
			calls.append((name, trigger))
			return {"ok": True, "status": "Pending", "log_name": f"LOG-{name}"}

		with patch("tally_connector.tally_connector.sync.outbox.already_synced", return_value=False):
			log = queue_dependency("UOM", "Nos", fake_sync)
		self.assertEqual(calls, [("Nos", "auto")])
		self.assertEqual(log, "LOG-Nos")

	def test_the_manual_button_is_not_gated_by_the_rule(self):
		# Explicit action by a person: same as Supplier/Customer, which also ignore the rule here.
		configure_settings()
		disable_connector()
		with self.assertRaises(frappe.ValidationError):
			M.sync_uom("Nos", trigger="manual")  # fails on "connector disabled", not on a missing rule


if __name__ == "__main__":
	import unittest

	unittest.main()
