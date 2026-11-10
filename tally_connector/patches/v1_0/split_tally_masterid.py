# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Copy the MASTERID of already-synced vouchers into the new Tally Sync Log.tally_masterid.

Until now Tally Sync Log.tally_guid held the MASTERID (LASTVCHID) of a voucher sent from
ERPNext, which is not a GUID (step A4). New rows write tally_masterid. The old
value is copied, not moved: tally_guid is left as it is so a worker still running the old code
during a deploy can still find the voucher to cancel. Readers use tally_ref(), MASTERID first.
"""

import frappe

VOUCHER_DOCTYPES = ("Purchase Invoice", "Payment Entry")


def execute():
	if not frappe.db.has_column("Tally Sync Log", "tally_masterid"):
		return
	frappe.db.sql(
		"""
		UPDATE `tabTally Sync Log`
		SET tally_masterid = tally_guid
		WHERE direction = 'ERPNext to Tally'
			AND reference_doctype IN %(doctypes)s
			AND IFNULL(tally_guid, '') != ''
			AND IFNULL(tally_masterid, '') = ''
		""",
		{"doctypes": VOUCHER_DOCTYPES},
	)
