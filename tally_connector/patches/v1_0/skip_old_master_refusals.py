# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A master the connector refused to create because it was in ERPNext before the go-live date (or
because creating is off) was logged as Failed. It was not a failure: the master waits to be linked, and it
now goes to Tally only when an invoice needs it. Those rows become Skipped, so real failures stand out. A
master refused for another reason (its GSTIN on another Tally ledger, a group that is not a party group)
stays Failed: someone has to act on it.
"""

import frappe

REASONS = ("%most likely came from Tally under another name%", "%does not let the connector create masters%")


def execute():
	for reason in REASONS:
		frappe.db.sql(
			"""update `tabTally Sync Log`
			set status = 'Skipped', last_result = concat('Skipped on upgrade, was Failed: ', left(ifnull(error_message, ''), 900))
			where direction = 'ERPNext to Tally' and status = 'Failed'
				and reference_doctype in ('Supplier', 'Customer', 'Item', 'Item Group', 'UOM')
				and error_message like %s""",
			reason,
		)
