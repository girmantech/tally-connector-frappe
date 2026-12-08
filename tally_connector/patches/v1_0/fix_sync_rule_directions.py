# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Every Sync Rule row gets its document's one direction."""

import frappe


def execute():
	from tally_connector.tally_connector.doctype.tally_settings.tally_settings import FIXED_DIRECTIONS

	for row in frappe.get_all(
		"Tally Sync Rule", filters={"parenttype": "Tally Settings"}, fields=["name", "document", "direction"]
	):
		wanted = FIXED_DIRECTIONS.get(row.document)
		if wanted and row.direction != wanted:
			frappe.db.set_value("Tally Sync Rule", row.name, "direction", wanted, update_modified=False)
