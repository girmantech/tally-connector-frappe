# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Stamp existing Tally Sync Log rows with their Tally company.

Until now a site served one Tally company, the one in Tally Settings, so every row belongs to it.
Without the stamp a site that later enables a second company would not find these rows and would
post their vouchers again.
"""

import frappe


def execute():
	if not frappe.db.has_column("Tally Sync Log", "tally_company"):
		return
	company = (frappe.db.get_single_value("Tally Settings", "tally_company") or "").strip()
	if not company:
		return
	frappe.db.sql(
		"UPDATE `tabTally Sync Log` SET tally_company = %(company)s WHERE IFNULL(tally_company, '') = ''",
		{"company": company},
	)
