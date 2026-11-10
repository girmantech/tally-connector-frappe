# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from tally_connector.tally_connector.sync.mapping import make_unique_key


class TallyLedgerMap(Document):
	def validate(self):
		self.unique_erp_key = make_unique_key(self.tally_company, self.erp_doctype, self.erp_name)
		if self.status == "Mapped" and not (self.tally_ledger_name or "").strip():
			frappe.throw(_("Mapped rows need a Tally Ledger Name."))
		self._assert_tally_ledger_unique()
		if self.status == "Mapped" and self.tally_ledger_name:
			self._copy_observed_parent()

	def _assert_tally_ledger_unique(self):
		if self.status != "Mapped" or not (self.tally_ledger_name or "").strip():
			return
		# Several ERPNext accounts (e.g. SRBNB, COGS) legitimately post to one Tally ledger like "Purchase".
		# Parties stay one-to-one: inbound payments resolve the Supplier from the ledger.
		if self.erp_doctype == "Account":
			return
		taken = frappe.db.get_value(
			"Tally Ledger Map",
			{
				"tally_company": self.tally_company,
				"tally_ledger_name": self.tally_ledger_name,
				"status": "Mapped",
			},
			["name", "erp_doctype", "erp_name"],
			as_dict=True,
		)
		if taken and taken.name != self.name:
			frappe.throw(
				_(
					"Tally ledger '{0}' is already mapped to {1} {2}."
				).format(self.tally_ledger_name, taken.erp_doctype, taken.erp_name)
			)

	def _copy_observed_parent(self):
		if self.tally_parent_group and self.tally_masterid:
			return
		row = frappe.db.get_value(
			"Tally Ledger",
			{
				"tally_company": self.tally_company,
				"ledger_name": self.tally_ledger_name,
				"is_present": 1,
			},
			["parent_group", "tally_masterid"],
			as_dict=True,
		)
		if not row:
			return
		if not self.tally_parent_group:
			self.tally_parent_group = row.parent_group
		if not self.tally_masterid:
			self.tally_masterid = row.tally_masterid
