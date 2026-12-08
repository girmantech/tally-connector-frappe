# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Tally vs ERPNext balances: read only, on both sides.

Each party's balance on a date in Tally (its ledger's closing balance) against ERPNext (GL Entry), and each
open bill in Tally against ERPNext's open documents (Payment Ledger Entry). Parties are paired with ledgers the
way the connector finds them (ledger_parties); several ERPNext parties sharing one Tally ledger are added up. Bills are paired by name:
the bill name the connector sends (the invoice's name, or a Purchase Invoice's supplier bill number) and, for a
payment imported from Tally, the bill names that payment carried. Amounts are in the company's currency, debit
positive: a customer who owes us is positive, a supplier we owe is negative.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import frappe
from frappe import _
from frappe.utils import flt, getdate

from tally_connector.tally_connector.sync import routing
from tally_connector.tally_connector.sync.outbox import get_settings
from tally_connector.tally_connector.tally_client import TallyClient
from tally_connector.tally_connector.xml_builder import build_open_bills_xml, build_party_balances_xml
from tally_connector.tally_connector.xml_reader import inspect_response, parse_bills, parse_party_balances

PARTY_GROUPS = {"Customer": "Sundry Debtors", "Supplier": "Sundry Creditors"}
MATCH, DIFFERENT, ONLY_TALLY, ONLY_ERPNEXT = "Match", "Different", "Only in Tally", "Only in ERPNext"
PRECISION = 2


@dataclass
class PartyRow:
	party_type: str
	tally_ledger: str = ""
	erp_parties: list[str] = field(default_factory=list)
	tally_balance: float = 0.0
	erp_balance: float = 0.0
	currency: str = ""
	tally_foreign: float = 0.0
	erp_foreign: float = 0.0
	status: str = ""
	note: str = ""

	@property
	def difference(self) -> float:
		return flt(self.tally_balance - self.erp_balance, PRECISION)


@dataclass
class BillRow:
	party_type: str
	tally_ledger: str
	bill: str = ""
	bill_date: str = ""
	tally_balance: float = 0.0
	erp_voucher_type: str = ""
	erp_voucher: str = ""
	erp_party: str = ""
	erp_balance: float = 0.0
	status: str = ""
	paired_by: str = (
		""  # BY_NAME, or BY_DATE_AMOUNT when the names differ (a document not posted by the connector)
	)

	@property
	def difference(self) -> float:
		return flt(self.tally_balance - self.erp_balance, PRECISION)


BY_NAME, BY_DATE_AMOUNT = "Name", "Date and amount"


class TallyUnavailable(Exception):
	pass


# ---------------------------------------------------------------- which Tally company


def tally_company_for(erp_company: str) -> str:
	"""The Tally company the connector posts this ERPNext company's documents to."""
	for connection in routing.connections():
		if connection.erpnext_company == erp_company:
			return connection.tally_company
	settings = get_settings()
	if settings and (settings.tally_company or "").strip():
		if not (settings.get("erpnext_company") or "") or settings.erpnext_company == erp_company:
			return settings.tally_company.strip()
	frappe.throw(_("No Tally company is mapped to {0} in Tally Settings.").format(erp_company))


# ---------------------------------------------------------------- Tally side


def _export(client, xml: str, what: str) -> str:
	result = client.post_xml(xml)
	if not result.ok:
		raise TallyUnavailable(
			_("Could not read {0} from Tally: {1}").format(what, result.error or _("no answer"))
		)
	fatal, _notes = inspect_response(result.raw or "")
	if fatal:
		raise TallyUnavailable(_("Could not read {0} from Tally: {1}").format(what, fatal))
	return result.raw or ""


def tally_party_balances(client, tally_company: str, party_type: str, as_on) -> dict[str, object]:
	raw = _export(
		client, build_party_balances_xml(tally_company, PARTY_GROUPS[party_type], as_on), _("party balances")
	)
	return {rec.name: rec for rec in parse_party_balances(raw)}


def tally_open_bills(client, tally_company: str, as_on) -> list:
	return parse_bills(_export(client, build_open_bills_xml(tally_company, as_on), _("open bills")))


# ---------------------------------------------------------------- ERPNext side


PARTY_NAME_FIELDS = {"Customer": "customer_name", "Supplier": "supplier_name"}


def ledger_parties(tally_company: str, party_type: str, tally_ledgers=()) -> dict[str, list[str]]:
	"""
	Tally ledger -> the ERPNext parties on it, each party once, found the way the connector finds them when it
	posts or pulls: its Tally Ledger Map row, else its Tally Ledger Name, else the ledger it was linked to when it
	was first synced, else a ledger of its own name that Tally holds. ``tally_ledgers`` are the names Tally gave;
	a party is filed under Tally's own spelling of its ledger (case and spacing aside, as Tally reads names).
	"""
	spelling = {_key(name): name for name in tally_ledgers}

	def in_tally(name: str) -> str:
		name = (name or "").strip()
		return spelling.get(_key(name), name)

	party_ledger: dict[str, str] = {}
	for row in frappe.get_all(
		"Tally Ledger Map",
		filters={"tally_company": tally_company, "erp_doctype": party_type, "status": "Mapped"},
		fields=["erp_name", "tally_ledger_name"],
	):
		if (row.tally_ledger_name or "").strip():
			party_ledger.setdefault(row.erp_name, in_tally(row.tally_ledger_name))

	name_field = PARTY_NAME_FIELDS[party_type]
	has_override = frappe.get_meta(party_type).has_field("tally_ledger_name")
	parties = frappe.get_all(
		party_type, fields=["name", name_field, *(["tally_ledger_name"] if has_override else [])]
	)
	for party in parties:
		if party.name not in party_ledger and has_override and (party.tally_ledger_name or "").strip():
			party_ledger[party.name] = in_tally(party.tally_ledger_name)

	from tally_connector.tally_connector.sync.master_links import link_of

	for log in frappe.get_all(
		"Tally Sync Log",
		filters={
			"tally_company": tally_company,
			"reference_doctype": party_type,
			"direction": "ERPNext to Tally",
			"status": "Synced",
		},
		fields=["reference_name", "payload"],
	):
		linked = (link_of(log).get("tally_name") or "").strip()
		if linked and log.reference_name not in party_ledger:
			party_ledger[log.reference_name] = in_tally(linked)

	for party in parties:
		own = (party.get(name_field) or party.name or "").strip()
		if party.name not in party_ledger and _key(own) in spelling:
			party_ledger[party.name] = spelling[_key(own)]

	out: dict[str, list[str]] = defaultdict(list)
	for party, ledger in party_ledger.items():
		out[ledger].append(party)
	return out


def erp_party_balances(erp_company: str, party_type: str, as_on) -> dict[str, tuple[float, float, str]]:
	"""party -> (balance in the company's currency, balance in the account's currency, that currency)."""
	out: dict[str, list] = {}
	for party, base, foreign, currency in frappe.db.sql(
		"""select party, sum(debit - credit), sum(debit_in_account_currency - credit_in_account_currency), account_currency
		from `tabGL Entry`
		where company = %s and party_type = %s and posting_date <= %s and is_cancelled = 0 and ifnull(party, '') != ''
		group by party, account_currency""",
		(erp_company, party_type, getdate(as_on)),
	):
		row = out.setdefault(party, [0.0, 0.0, ""])
		row[0] += flt(base)
		if currency and currency != frappe.get_cached_value("Company", erp_company, "default_currency"):
			row[1] += flt(foreign)
			row[2] = currency
	return {party: (flt(b, PRECISION), flt(f, PRECISION), c) for party, (b, f, c) in out.items()}


def erp_open_documents(erp_company: str, party_type: str, as_on) -> list[dict]:
	"""Documents with a balance on ``as_on`` (Payment Ledger Entry, debit positive), with the bill names Tally may use."""
	rows = frappe.db.sql(
		# ERPNext keeps a payable's amount as credit - debit (accounts/utils.py, Payable); turned debit positive here.
		"""select party, against_voucher_type as voucher_type, against_voucher_no as voucher_no,
			sum(case when account_type = 'Payable' then -amount else amount end) as balance
		from `tabPayment Ledger Entry`
		where company = %s and party_type = %s and posting_date <= %s and delinked = 0
		group by party, against_voucher_type, against_voucher_no
		having abs(sum(amount)) >= 0.005""",
		(erp_company, party_type, getdate(as_on)),
		as_dict=True,
	)
	invoices = {}
	for doctype, fields in (
		("Purchase Invoice", ["name", "bill_no", "bill_date", "posting_date"]),
		("Sales Invoice", ["name", "posting_date"]),
	):
		names = [r.voucher_no for r in rows if r.voucher_type == doctype]
		for doc in frappe.get_all(doctype, filters={"name": ["in", names]}, fields=fields) if names else []:
			invoices[(doctype, doc.name)] = doc
	supplier_bills = {
		name: doc.get("bill_no") for (doctype, name), doc in invoices.items() if doctype == "Purchase Invoice"
	}
	payment_bills = _imported_payment_bills([r.voucher_no for r in rows if r.voucher_type == "Payment Entry"])
	for row in rows:
		keys = [row.voucher_no]
		if row.voucher_type == "Purchase Invoice" and (supplier_bills.get(row.voucher_no) or "").strip():
			keys.append(supplier_bills[row.voucher_no].strip())
		keys.extend(payment_bills.get(row.voucher_no, []))
		row["keys"] = keys
		doc = invoices.get((row.voucher_type, row.voucher_no)) or {}
		# Tally's bill date is the supplier's bill date on a purchase, the invoice date on a sale.
		row["dates"] = {str(d) for d in (doc.get("bill_date"), doc.get("posting_date")) if d}
		row["balance"] = flt(row.balance, PRECISION)
	return rows


def _imported_payment_bills(payment_entries: list[str]) -> dict[str, list[str]]:
	"""Payment Entry imported from Tally -> the bill names its voucher opened (New Ref / Advance)."""
	if not payment_entries:
		return {}
	out: dict[str, list[str]] = {}
	for log in frappe.get_all(
		"Tally Sync Log",
		filters={
			"direction": "Tally to ERPNext",
			"reference_doctype": "Payment Entry",
			"reference_name": ["in", payment_entries],
		},
		fields=["reference_name", "payload"],
	):
		payload = frappe.parse_json(log.payload or "{}") or {}
		names = [
			bill.get("name")
			for entry in payload.get("entries") or []
			for bill in entry.get("bills") or []
			if bill.get("name") and bill.get("bill_type") in ("New Ref", "Advance")
		]
		if names:
			out[log.reference_name] = names
	return out


# ---------------------------------------------------------------- comparison (no I/O)


def _status(tally: float, erp: float, tolerance: float) -> str:
	return MATCH if abs(flt(tally - erp, PRECISION)) <= tolerance else DIFFERENT


def compare_parties(
	party_type: str, tally: dict, erp: dict, ledger_map: dict[str, list[str]], tolerance: float
) -> list[PartyRow]:
	rows: list[PartyRow] = []
	mapped = {party for parties in ledger_map.values() for party in parties}
	for ledger, rec in sorted(tally.items()):
		parties = ledger_map.get(ledger, [])
		row = PartyRow(
			party_type,
			ledger,
			sorted(parties),
			flt(rec.balance, PRECISION),
			currency=rec.currency,
			tally_foreign=flt(rec.foreign, PRECISION),
		)
		for party in parties:
			base, foreign, currency = erp.get(party, (0.0, 0.0, ""))
			row.erp_balance += base
			row.erp_foreign += foreign
			row.currency = row.currency or currency
		row.erp_balance = flt(row.erp_balance, PRECISION)
		row.erp_foreign = flt(row.erp_foreign, PRECISION)
		if not parties:
			if abs(row.tally_balance) <= tolerance:
				continue  # a Tally ledger with no balance and no ERPNext party says nothing
			row.status, row.note = ONLY_TALLY, _("No ERPNext party is mapped to this ledger.")
		else:
			row.status = _status(row.tally_balance, row.erp_balance, tolerance)
		rows.append(row)
	for ledger, parties in sorted(ledger_map.items()):
		if ledger in tally:
			continue
		balance = flt(sum(erp.get(p, (0.0, 0.0, ""))[0] for p in parties), PRECISION)
		rows.append(
			PartyRow(
				party_type,
				ledger,
				sorted(parties),
				0.0,
				balance,
				status=DIFFERENT if abs(balance) > tolerance else MATCH,
				note=_("Tally has no ledger of this name under {0}.").format(PARTY_GROUPS[party_type]),
			)
		)
	for party, (balance, foreign, currency) in sorted(erp.items()):
		if party in mapped or abs(balance) <= tolerance:
			continue
		rows.append(
			PartyRow(
				party_type,
				"",
				[party],
				0.0,
				balance,
				currency,
				0.0,
				foreign,
				ONLY_ERPNEXT,
				_("Not mapped to a Tally ledger."),
			)
		)
	return rows


def compare_bills(
	party_type: str,
	bills: list,
	documents: list[dict],
	ledger_map: dict[str, list[str]],
	tolerance: float,
	ledger: str = "",
) -> list[BillRow]:
	party_ledger = {party: name for name, parties in ledger_map.items() for party in parties}
	by_ledger: dict[str, list[dict]] = defaultdict(list)
	for doc in documents:
		if doc.party in party_ledger:
			by_ledger[party_ledger[doc.party]].append(doc)
	ledgers = set(ledger_map)
	rows: list[BillRow] = []
	used: set[tuple[str, str]] = set()
	for bill in bills:
		if bill.ledger not in ledgers or (ledger and bill.ledger != ledger):
			continue
		key = _key(bill.name)
		free = [d for d in by_ledger.get(bill.ledger, []) if (d.voucher_type, d.voucher_no) not in used]
		doc = next((d for d in free if key in {_key(k) for k in d["keys"]}), None)
		paired_by = BY_NAME if doc else ""
		if doc is None and bill.bill_date:
			# Names differ (an invoice entered in Tally, or migrated): pair only when exactly one open document
			# of this party has the bill's date and amount.
			same = [
				d
				for d in free
				if bill.bill_date in d.get("dates", ())
				and abs(flt(d.balance - bill.balance, PRECISION)) <= tolerance
			]
			if len(same) == 1:
				doc, paired_by = same[0], BY_DATE_AMOUNT
		row = BillRow(
			party_type,
			bill.ledger,
			bill.name,
			bill.bill_date,
			flt(bill.balance, PRECISION),
			paired_by=paired_by,
		)
		if doc is None:
			row.status = ONLY_TALLY
		else:
			used.add((doc.voucher_type, doc.voucher_no))
			row.erp_voucher_type, row.erp_voucher, row.erp_party, row.erp_balance = (
				doc.voucher_type,
				doc.voucher_no,
				doc.party,
				doc.balance,
			)
			row.status = _status(row.tally_balance, row.erp_balance, tolerance)
		rows.append(row)
	for name, docs in sorted(by_ledger.items()):
		if ledger and name != ledger:
			continue
		for doc in docs:
			if (doc.voucher_type, doc.voucher_no) in used or abs(doc.balance) <= tolerance:
				continue
			rows.append(
				BillRow(
					party_type,
					name,
					"",
					"",
					0.0,
					doc.voucher_type,
					doc.voucher_no,
					doc.party,
					doc.balance,
					ONLY_ERPNEXT,
				)
			)
	return rows


def _key(name: str) -> str:
	return " ".join((name or "").casefold().split())


# ---------------------------------------------------------------- entry point


def compare(
	erp_company: str,
	as_on,
	party_types: list[str],
	view: str = "Party",
	tolerance: float = 1.0,
	ledger: str = "",
) -> list:
	"""Rows for the report. Only Export requests are sent to Tally."""
	tally_company = tally_company_for(erp_company)
	client = TallyClient.from_settings(get_settings())
	from tally_connector.tally_connector.sync.company_check import company_counter

	_counter, company_error = company_counter(client, tally_company)
	if company_error:
		raise TallyUnavailable(company_error)
	bills = tally_open_bills(client, tally_company, as_on) if view == "Bill" else None
	rows: list = []
	for party_type in party_types:
		if view == "Bill":
			# A ledger with no open bill is not in the bills; discovery's copy of Tally's ledgers still names it.
			known = {bill.ledger for bill in bills} | set(
				frappe.get_all(
					"Tally Ledger",
					filters={"tally_company": tally_company, "is_present": 1},
					pluck="ledger_name",
				)
			)
			ledger_map = ledger_parties(tally_company, party_type, known)
			documents = erp_open_documents(erp_company, party_type, as_on)
			rows.extend(compare_bills(party_type, bills, documents, ledger_map, tolerance, ledger))
		else:
			tally = tally_party_balances(client, tally_company, party_type, as_on)
			ledger_map = ledger_parties(tally_company, party_type, tally)
			rows.extend(
				compare_parties(
					party_type,
					tally,
					erp_party_balances(erp_company, party_type, as_on),
					ledger_map,
					tolerance,
				)
			)
	return rows
