# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from tally_connector.tally_connector.sync.mapping import make_unique_key


class TallyGroup(Document):
	def validate(self):
		self.unique_key = make_unique_key(self.tally_company, self.group_name)
