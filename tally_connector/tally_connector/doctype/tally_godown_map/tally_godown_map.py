# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from tally_connector.tally_connector.sync.mapping import make_unique_key, tally_company_from_settings


class TallyGodownMap(Document):
	def validate(self):
		self.tally_company = (self.tally_company or "").strip() or tally_company_from_settings()
		self.tally_godown_name = (self.tally_godown_name or "").strip()
		self.unique_key = make_unique_key(self.tally_company, self.warehouse)
		if not frappe.db.exists(
			"Tally Godown",
			{"tally_company": self.tally_company, "godown_name": self.tally_godown_name, "is_present": 1},
		):
			frappe.throw(
				_(
					"Tally godown '{0}' is not in the mirror for {1}. Check the spelling, or run Discover Ledgers in Tally Settings."
				).format(self.tally_godown_name, self.tally_company)
			)
