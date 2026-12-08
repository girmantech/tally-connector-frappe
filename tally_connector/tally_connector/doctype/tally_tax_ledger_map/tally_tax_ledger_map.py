# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from tally_connector.tally_connector.sync.mapping import (
	RATE_PRECISION,
	make_unique_key,
	tally_company_from_settings,
)


class TallyTaxLedgerMap(Document):
	def validate(self):
		self.tally_company = (self.tally_company or "").strip() or tally_company_from_settings()
		self.tally_ledger_name = (self.tally_ledger_name or "").strip()
		self.gst_rate = flt(self.gst_rate, RATE_PRECISION)
		if self.gst_rate <= 0:
			frappe.throw(
				_("GST Rate must be above zero. A ledger for every rate belongs in Tally Ledger Map.")
			)
		self.unique_key = make_unique_key(self.tally_company, self.account, f"{self.gst_rate:g}")
		ledger = frappe.db.get_value(
			"Tally Ledger",
			{"tally_company": self.tally_company, "ledger_name": self.tally_ledger_name, "is_present": 1},
			["tax_type", "tax_rate"],
			as_dict=True,
		)
		if not ledger:
			frappe.throw(
				_(
					"Tally ledger '{0}' is not in the mirror for {1}. Check the spelling, or run Discover Ledgers."
				).format(self.tally_ledger_name, self.tally_company)
			)
		if (ledger.tax_type or "").upper() != "GST":
			frappe.throw(_("Tally ledger '{0}' is not a GST duty ledger.").format(self.tally_ledger_name))
		if flt(ledger.tax_rate) and flt(ledger.tax_rate, RATE_PRECISION) != self.gst_rate:
			frappe.throw(
				_("Tally ledger '{0}' is for {1}%, not {2}%.").format(
					self.tally_ledger_name, f"{flt(ledger.tax_rate):g}", f"{self.gst_rate:g}"
				)
			)
