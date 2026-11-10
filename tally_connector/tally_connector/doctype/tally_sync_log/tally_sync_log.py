# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from tally_connector.tally_connector.sync import routing


class TallySyncLog(Document):
	def before_insert(self):
		if not self.tally_company:
			connection = routing.active()
			self.tally_company = (
				connection.tally_company
				if connection
				else frappe.db.get_single_value("Tally Settings", "tally_company") or ""
			)
