# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Tally vs ERPNext party balances and open bills on a date. Reads both sides; writes nothing."""

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from tally_connector.tally_connector.sync import balance_compare as BC


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not filters.company:
		frappe.throw(_("Select a Company."))
	as_on = getdate(filters.as_on or nowdate())
	party_types = [filters.party_type] if filters.party_type in BC.PARTY_GROUPS else list(BC.PARTY_GROUPS)
	view = "Bill" if filters.view == "Bill" else "Party"
	tolerance = abs(flt(filters.tolerance if filters.tolerance not in (None, "") else 1))
	try:
		rows = BC.compare(
			filters.company, as_on, party_types, view, tolerance, (filters.tally_ledger or "").strip()
		)
	except BC.TallyUnavailable as exc:
		frappe.throw(str(exc), title=_("Tally did not answer"))
	# The summary counts every row, so hiding matches does not report none.
	summary = _summary(rows, view)
	if filters.only_differences:
		rows = [row for row in rows if row.status != BC.MATCH]
	data = [_party_dict(row) for row in rows] if view == "Party" else [_bill_dict(row) for row in rows]
	return (_party_columns() if view == "Party" else _bill_columns()), data, None, None, summary


def _party_dict(row):
	return {
		"party_type": row.party_type,
		"tally_ledger": row.tally_ledger,
		"erp_parties": ", ".join(row.erp_parties),
		"tally_balance": row.tally_balance,
		"erp_balance": row.erp_balance,
		"difference": row.difference,
		"currency_symbol": row.currency,
		"tally_foreign": row.tally_foreign,
		"erp_foreign": row.erp_foreign,
		"status": row.status,
		"note": row.note,
	}


def _bill_dict(row):
	return {
		"party_type": row.party_type,
		"tally_ledger": row.tally_ledger,
		"bill": row.bill,
		"bill_date": row.bill_date or None,
		"tally_balance": row.tally_balance,
		"erp_voucher_type": row.erp_voucher_type,
		"erp_voucher": row.erp_voucher,
		"erp_party": row.erp_party,
		"erp_balance": row.erp_balance,
		"difference": row.difference,
		"status": row.status,
		"paired_by": row.paired_by,
	}


def _money(fieldname, label, width=140):
	return {"fieldname": fieldname, "label": label, "fieldtype": "Currency", "width": width}


def _party_columns():
	return [
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 120},
		{"fieldname": "party_type", "label": _("Party Type"), "fieldtype": "Data", "width": 90},
		{"fieldname": "tally_ledger", "label": _("Tally Ledger"), "fieldtype": "Data", "width": 220},
		{"fieldname": "erp_parties", "label": _("ERPNext Party"), "fieldtype": "Data", "width": 220},
		_money("tally_balance", _("Tally Balance (Dr +)")),
		_money("erp_balance", _("ERPNext Balance (Dr +)")),
		_money("difference", _("Difference")),
		{"fieldname": "currency_symbol", "label": _("Currency"), "fieldtype": "Data", "width": 70},
		{"fieldname": "tally_foreign", "label": _("Tally (Currency)"), "fieldtype": "Float", "width": 120},
		{"fieldname": "erp_foreign", "label": _("ERPNext (Currency)"), "fieldtype": "Float", "width": 120},
		{"fieldname": "note", "label": _("Note"), "fieldtype": "Data", "width": 260},
	]


def _bill_columns():
	return [
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 120},
		{"fieldname": "party_type", "label": _("Party Type"), "fieldtype": "Data", "width": 90},
		{"fieldname": "tally_ledger", "label": _("Tally Ledger"), "fieldtype": "Data", "width": 200},
		{"fieldname": "bill", "label": _("Tally Bill"), "fieldtype": "Data", "width": 160},
		{"fieldname": "bill_date", "label": _("Bill Date"), "fieldtype": "Date", "width": 100},
		_money("tally_balance", _("Tally Outstanding (Dr +)")),
		{
			"fieldname": "erp_voucher_type",
			"label": _("ERPNext Document Type"),
			"fieldtype": "Link",
			"options": "DocType",
			"width": 140,
		},
		{
			"fieldname": "erp_voucher",
			"label": _("ERPNext Document"),
			"fieldtype": "Dynamic Link",
			"options": "erp_voucher_type",
			"width": 170,
		},
		{"fieldname": "erp_party", "label": _("ERPNext Party"), "fieldtype": "Data", "width": 180},
		_money("erp_balance", _("ERPNext Outstanding (Dr +)")),
		_money("difference", _("Difference")),
		{"fieldname": "paired_by", "label": _("Paired By"), "fieldtype": "Data", "width": 130},
	]


def _summary(rows, view):
	counts = {
		status: sum(1 for r in rows if r.status == status)
		for status in (BC.MATCH, BC.DIFFERENT, BC.ONLY_TALLY, BC.ONLY_ERPNEXT)
	}
	indicator = {BC.MATCH: "Green", BC.DIFFERENT: "Red", BC.ONLY_TALLY: "Orange", BC.ONLY_ERPNEXT: "Orange"}
	out = [
		{"value": n, "label": _(status), "indicator": indicator[status], "datatype": "Int"}
		for status, n in counts.items()
	]
	out.append(
		{
			"value": flt(sum(r.difference for r in rows), 2),
			"label": _("Total Difference"),
			"datatype": "Currency",
			"indicator": "Green" if abs(sum(r.difference for r in rows)) < 1 else "Red",
		}
	)
	return out
