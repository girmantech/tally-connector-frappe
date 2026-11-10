# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe


def execute():
	"""Copy the single Tally / ERPNext company pair into Tally Company Map."""
	if not frappe.db.exists("DocType", "Tally Company Map"):
		return
	if not frappe.db.exists("DocType", "Tally Settings"):
		return

	tally_company = (frappe.db.get_single_value("Tally Settings", "tally_company") or "").strip()
	if not tally_company:
		return

	if frappe.db.exists("Tally Company Map", {"parent": "Tally Settings", "parenttype": "Tally Settings"}):
		return

	erpnext_company = (frappe.db.get_single_value("Tally Settings", "erpnext_company") or "").strip()
	row = frappe.get_doc(
		{
			"doctype": "Tally Company Map",
			"parent": "Tally Settings",
			"parenttype": "Tally Settings",
			"parentfield": "tally_companies",
			"idx": 1,
			"tally_company": tally_company,
			"erpnext_company": erpnext_company or None,
			"enabled": 1,
		}
	)
	row.insert(ignore_permissions=True)
