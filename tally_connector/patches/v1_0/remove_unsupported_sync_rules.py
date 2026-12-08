# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Delete Sync Rule / Pull Cursor rows for documents the connector does not sync (any more).

Tally Sync Rule.document is a Select; a row whose value is no longer an option makes
Tally Settings fail validation on its next save. Dormant rows for Purchase Order,
Payment Entry (Receive) and Journal Entry (never implemented) are the known cases.
Re-add the option and the row when the document is implemented.
"""

import frappe

SUPPORTED = (
	"Supplier",
	"Customer",
	"Item Group",
	"UOM",
	"Item",
	"Purchase Invoice",
	"Debit Note",
	"Sales Invoice",
	"Credit Note",
	"Payment Entry (Pay)",
	"Payment Entry (Receive)",
)


def execute():
	for child in ("Tally Sync Rule", "Tally Pull Cursor"):
		if not frappe.db.table_exists(child):
			continue
		frappe.db.delete(child, {"parenttype": "Tally Settings", "document": ["not in", SUPPORTED]})
