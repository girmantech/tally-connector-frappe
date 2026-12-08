# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Fill Tally Settings > Create Missing Masters on sites that had Tally Settings before the field.

A field's default is not written into an existing Single, so the select stayed blank. The code
already reads blank as "Always"; this makes the form show what the connector does.
"""

import frappe


def execute():
	if not frappe.db.exists("DocType", "Tally Settings"):
		return
	if (frappe.db.get_single_value("Tally Settings", "create_missing_masters") or "").strip():
		return
	frappe.db.set_single_value("Tally Settings", "create_missing_masters", "Always", update_modified=False)
