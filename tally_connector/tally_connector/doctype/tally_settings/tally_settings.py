# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class TallySettings(Document):
	def validate(self):
		if not self.enabled:
			return
		if not self.tally_company:
			frappe.throw(_("Tally Company Name is required when the connector is enabled"))
		if self.connection_mode == "Direct Push":
			if not self.host:
				frappe.throw(_("Host is required for Direct Push"))
			if not self.port:
				frappe.throw(_("Port is required for Direct Push"))
