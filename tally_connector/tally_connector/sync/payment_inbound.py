# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Pull Payment vouchers from Tally and create submitted ERPNext Payment Entries against
the Purchase Invoices they settle.

Identity and dedup: one Tally Sync Log per Tally voucher (direction "Tally to ERPNext",
tally_guid = voucher GUID). A voucher whose log is Synced is never imported again.
Unmatched vouchers get a Failed log and no Payment Entry; they are re-tried on every poll
while inside the window, so fixing the mapping is enough to import them.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime, nowdate

from tally_connector.tally_connector.sync import readback, routing
from tally_connector.tally_connector.sync.outbox import (
	DIRECTION_TALLY_TO_ERP,
	MappingError,
	get_settings,
	is_connector_enabled,
	is_rule_enabled,
)
from tally_connector.tally_connector.tally_client import TallyClient
from tally_connector.tally_connector.xml_builder import build_payment_vouchers_export_xml
from tally_connector.tally_connector.xml_reader import (
	VoucherLedgerEntry,
	VoucherRecord,
	inspect_response,
	parse_vouchers,
)

RULE_DOCUMENT = "Payment Entry (Pay)"
RECEIPT_RULE_DOCUMENT = "Payment Entry (Receive)"
PAY, RECEIVE = "Pay", "Receive"
# One import per side: Tally Payment vouchers -> Payment Entry (Pay) against Purchase
# Invoices, Tally Receipt vouchers -> Payment Entry (Receive) against Sales Invoices.
SIDES = {
	PAY: frappe._dict(rule=RULE_DOCUMENT, voucher_class="Payment", noun="payments"),
	RECEIVE: frappe._dict(rule=RECEIPT_RULE_DOCUMENT, voucher_class="Receipt", noun="receipts"),
}
CUSTOMER_GROUP = "Sundry Debtors"
FIRST_RUN_DAYS = 7
SLICE_DAYS = 10
SUPPLIER_GROUP = "Sundry Creditors"
AMOUNT_TOLERANCE = 0.01
ERPNEXT_REMOTE_PREFIX = "ERPNEXT-"


def poll_tally_payments():
	"""Scheduler entry point."""
	settings = get_settings()
	for side, config in SIDES.items():
		if not is_rule_enabled(config.rule, DIRECTION_TALLY_TO_ERP, settings):
			continue

		def pull(side=side, config=config):
			try:
				pull_payments(settings, trigger="scheduler", side=side)
			except Exception:
				frappe.log_error(title=f"Tally Connector: {config.noun} pull failed")

		routing.for_each(pull)


def pull_payments(
	settings=None, trigger: str = "manual", from_date: str | None = None, side: str = PAY
) -> dict:
	"""
	Bring this side's vouchers over from Tally (Driven by Tally's voucher counter AltVchId).

	* The counter has not moved since the last complete pull: nothing is asked of Tally beyond the counter.
	* It moved: only vouchers altered since (``$AlterId >`` the stored counter) are read, whatever their date,
	  within the scan range (the cut-over date or the start of the previous financial year, the later).
	* It went back (a restore or a data repair in Tally), or there is no stored counter yet: the whole range
	  is read, in 10-day slices.
	* Once a day every voucher id in range is compared with the logs: vouchers deleted in Tally, failed ones
	  and ones that slipped by are found (a voucher that is not ours is remembered as Skipped).
	* A manual pull from a date reads that range whole.
	The counter is stored only after a pull that covered the whole range ended cleanly.
	"""
	# Inside a company the settings passed in are the un-routed ones.
	settings = (None if routing.active() else settings) or get_settings()
	config = SIDES[side]
	manual = trigger == "manual"
	if not is_connector_enabled(settings):
		frappe.throw(_("Enable Tally Connector in Tally Settings first."))
	if not is_rule_enabled(config.rule, DIRECTION_TALLY_TO_ERP, settings):
		frappe.throw(_("Add an enabled Sync Rule: {0} · {1}.").format(config.rule, DIRECTION_TALLY_TO_ERP))

	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		frappe.throw(_("Set Tally Company Name in Tally Settings."))

	lock_key = f"tally_pull_payments:{frappe.local.site}" + ("" if side == PAY else f":{side}")
	lock = frappe.cache().lock(lock_key, timeout=900)
	if not lock.acquire(blocking=False):
		return {
			"ok": False,
			"message": _("A {0} pull is already running. Try again in a minute.").format(config.noun),
		}

	try:
		client = TallyClient.from_settings(settings)
		today = getdate(nowdate())
		counter, error = _company_counter(client, tally_company)
		if error:
			return _pull_failed(error, config, manual, tally_company, side)

		cursor = _cursor(tally_company, side)
		floor = _scan_floor(settings, today)
		last = cint(cursor.get("last_alter_id"))
		if from_date:
			mode, start = FULL, getdate(from_date)
		elif not last:
			mode, start = FULL, floor
		elif counter < last:
			mode, start = RESET, floor
		elif counter == last:
			mode, start = IDLE, floor
		else:
			mode, start = CHANGES, floor
		recheck = not from_date and mode in (IDLE, CHANGES) and _recheck_due(cursor)

		if mode == IDLE and not recheck:
			message = _("No change in Tally since the last pull.")
			_save_cursor(tally_company, side, result=message)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			return {"ok": True, "mode": mode, "message": message, "created": 0, "skipped": 0, "failed": 0}

		state = frappe._dict(
			counts={"created": 0, "skipped": 0, "failed": 0}, out_of_window=0, deleted=0, rechecked=0, more=0
		)
		if mode in (FULL, RESET):
			error = _read_window(client, settings, tally_company, start, today, side, state)
		else:
			error = (
				_read_changes(client, settings, tally_company, start, today, last, side, state)
				if mode == CHANGES
				else ""
			)
			if not error and recheck:
				error = _recheck(client, settings, tally_company, start, today, side, state)
		if error:
			return _pull_failed(error, config, manual, tally_company, side, state.counts)

		message = _summary(config, RECHECK if recheck and mode == IDLE else mode, start, today, state)
		covered = getdate(start) <= floor
		_save_cursor(
			tally_company,
			side,
			result=message,
			# A re-check cut short is not marked done, so the next poll finishes it; the counter can move.
			counter=counter if covered else None,
			recheck_on=now_datetime()
			if covered and (mode in (FULL, RESET) or recheck) and not state.more
			else None,
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return {
			"ok": True,
			"mode": RECHECK if recheck and mode == IDLE else mode,
			"message": message,
			"out_of_window": state.out_of_window,
			"deleted": state.deleted,
			**state.counts,
		}
	finally:
		try:
			lock.release()
		except Exception:
			pass


FULL, RESET, IDLE, CHANGES, RECHECK = (
	"Full read",
	"Counter went back",
	"No change",
	"Changes",
	"Daily re-check",
)
RECHECK_HOURS = 24
CHANGES_SLICE_DAYS = (
	92  # Tally reads every voucher of a slice whatever the filter; this only keeps replies small
)
RECHECK_FETCH_LIMIT = 200  # vouchers fetched in full by one re-check; the rest wait for the next poll
FETCH_CHUNK = 40


def _company_counter(client, tally_company: str) -> tuple[int, str]:
	"""(Tally's voucher counter for the company, error); see sync/company_check.py."""
	from tally_connector.tally_connector.sync.company_check import company_counter

	return company_counter(client, tally_company)


def _pull_failed(
	error: str, config, manual: bool, tally_company: str, side: str, counts: dict | None = None
) -> dict:
	"""Leave the counter alone: what was read is kept, and reading it again is harmless."""
	if manual:
		frappe.throw(_("Could not read {0} from Tally: {1}").format(config.noun, error))
	frappe.log_error(title=f"Tally Connector: {config.noun} pull rejected", message=error)
	_save_cursor(tally_company, side, result=_("Failed: {0}").format(error)[:1000])
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return {"ok": False, "message": error, **(counts or {"created": 0, "skipped": 0, "failed": 0})}


def _read_reply(client, xml: str, slice_start, slice_end) -> tuple[str, str]:
	"""(raw reply, error). A reply with line errors or one the parser cannot trust is an error."""
	result = client.post_xml(xml)
	raw = result.raw or ""
	unreadable, repairs = inspect_response(raw) if result.ok else ("", [])
	if not result.ok or "<LINEERROR>" in raw.upper() or unreadable:
		error = (
			result.error
			or (unreadable and _("Tally sent an unusable reply: {0}").format(unreadable))
			or raw[:500]
			or _("unknown error")
		)
		return raw, _("{0} (slice {1} to {2})").format(error, slice_start, slice_end)
	_report_repairs(repairs, slice_start, slice_end)
	return raw, ""


def _process_reply(
	raw: str, settings, side: str, slice_start, slice_end, state, seen_guids: set | None = None
) -> None:
	for voucher in parse_vouchers(raw):
		if not _in_slice(voucher, slice_start, slice_end):
			# Tally is asked for a date range with a filter, and some builds have ignored the
			# upper bound before. A voucher outside what was asked for is not trusted.
			state.out_of_window += 1
			continue
		if seen_guids is not None:
			seen_guids.add(voucher.guid)
		state.counts[process_payment_voucher(voucher, settings, raw_response=raw, side=side)] += 1


def _read_window(client, settings, tally_company: str, start, end, side: str, state) -> str:
	"""Every voucher dated start..end, oldest 10-day slice first, then the deletion check."""
	config = SIDES[side]
	seen_guids: set[str] = set()
	# Each slice is a short, separate request (~16 KB per voucher comes back), so a big window is many
	# small calls on Tally's single thread instead of one huge one.
	for slice_start, slice_end in _slices(start, end):
		raw, error = _read_reply(
			client,
			build_payment_vouchers_export_xml(
				tally_company, str(slice_start), str(slice_end), voucher_class=config.voucher_class
			),
			slice_start,
			slice_end,
		)
		if error:
			return error
		_process_reply(raw, settings, side, slice_start, slice_end, state, seen_guids)
	# Every slice was read whole, so an imported voucher that is not in the window is missing from
	# Tally or has moved date: tell the two apart.
	state.deleted += _flag_deleted_vouchers(client, tally_company, start, end, seen_guids, side=side)
	return ""


def _read_changes(client, settings, tally_company: str, start, end, after: int, side: str, state) -> str:
	"""Only the vouchers Tally altered after counter ``after``, whatever their date inside start..end."""
	config = SIDES[side]
	for slice_start, slice_end in _slices(start, end, CHANGES_SLICE_DAYS):
		raw, error = _read_reply(
			client,
			build_payment_vouchers_export_xml(
				tally_company,
				str(slice_start),
				str(slice_end),
				voucher_class=config.voucher_class,
				after_alter_id=after,
			),
			slice_start,
			slice_end,
		)
		if error:
			return error
		_process_reply(raw, settings, side, slice_start, slice_end, state)
	return ""


def _recheck(client, settings, tally_company: str, start, end, side: str, state) -> str:
	"""
	Compare every voucher id in range with the logs. Imported ones changed in Tally are flagged; new, failed
	and changed Skipped ones are fetched in full (by date, a few MASTERIDs at a time) and processed; imported
	ones missing from Tally go to the deletion check.
	"""
	config = SIDES[side]
	ids: list[VoucherRecord] = []
	for slice_start, slice_end in _slices(start, end, CHANGES_SLICE_DAYS):
		raw, error = _read_reply(
			client,
			build_payment_vouchers_export_xml(
				tally_company,
				str(slice_start),
				str(slice_end),
				voucher_class=config.voucher_class,
				ids_only=True,
			),
			slice_start,
			slice_end,
		)
		if error:
			return error
		ids.extend(v for v in parse_vouchers(raw) if v.guid and _in_slice(v, slice_start, slice_end))

	logs = _inbound_logs([v.guid for v in ids])
	to_fetch = []
	for voucher in ids:
		log = logs.get(voucher.guid)
		if log and log.status == "Synced":
			_note_change_after_import(log.name, voucher)
		elif log and log.status == "Skipped" and (log.tally_alter_id or "") == (voucher.alter_id or ""):
			continue
		else:
			to_fetch.append(voucher)
	state.rechecked = len(ids)
	state.more = max(len(to_fetch) - RECHECK_FETCH_LIMIT, 0)

	by_date: dict[str, list[str]] = {}
	for voucher in to_fetch[:RECHECK_FETCH_LIMIT]:
		by_date.setdefault(voucher.date, []).append(voucher.masterid)
	for day, master_ids in sorted(by_date.items()):
		for i in range(0, len(master_ids), FETCH_CHUNK):
			raw, error = _read_reply(
				client,
				build_payment_vouchers_export_xml(
					tally_company,
					day,
					day,
					voucher_class=config.voucher_class,
					master_ids=master_ids[i : i + FETCH_CHUNK],
				),
				day,
				day,
			)
			if error:
				return error
			_process_reply(raw, settings, side, day, day, state)

	state.deleted += _flag_deleted_vouchers(
		client, tally_company, start, end, {v.guid for v in ids}, side=side
	)
	return ""


def _inbound_logs(guids: list[str]) -> dict:
	out = {}
	for i in range(0, len(guids), 500):
		for row in frappe.get_all(
			"Tally Sync Log",
			filters={"direction": DIRECTION_TALLY_TO_ERP, "tally_guid": ["in", guids[i : i + 500]]},
			fields=["name", "tally_guid", "status", "tally_alter_id"],
		):
			out[row.tally_guid] = row
	return out


def _summary(config, mode: str, start, end, state) -> str:
	counts = state.counts
	message = _("Tally {0} {1} to {2} ({3}): {4} created, {5} failed, {6} skipped.").format(
		config.noun, start, end, _(mode), counts["created"], counts["failed"], counts["skipped"]
	)
	if state.rechecked:
		message += " " + _("{0} voucher(s) re-checked.").format(state.rechecked)
	if state.more:
		message += " " + _("{0} more to fetch on the next pull.").format(state.more)
	if state.out_of_window:
		message += " " + _("{0} voucher(s) outside the requested dates were ignored.").format(
			state.out_of_window
		)
	if state.deleted:
		message += " " + _("{0} imported voucher(s) no longer exist in Tally.").format(state.deleted)
	return message


def _report_repairs(repairs: list[str], slice_start, slice_end) -> None:
	"""
	Log what the recovering parser repaired beyond the expected control characters (A2.1).

	The same reply is read again on every poll while the voucher stays in the window, so a
	given set of repairs is logged once a day, not every ten minutes.
	"""
	if not repairs:
		return
	message = (
		_(
			"Slice {0} to {1}: Tally's reply needed repair. Vouchers after a damaged spot may be missing."
		).format(slice_start, slice_end)
		+ "\n"
		+ "\n".join(repairs)
	)
	key = "tally_xml_repairs:" + hashlib.sha1(" | ".join(repairs).encode()).hexdigest()[:16]
	if frappe.cache().get_value(key):
		return
	frappe.cache().set_value(key, 1, expires_in_sec=24 * 3600)
	frappe.log_error(title="Tally Connector: Tally reply needed repair", message=message)


def process_payment_voucher(
	voucher: VoucherRecord, settings, *, raw_response: str = "", side: str = PAY
) -> str:
	"""Import one Tally Payment (or Receipt) voucher. Returns "created", "skipped" or "failed"."""
	log_name = _find_inbound_log(voucher.guid)
	log_status, log_alter = (
		frappe.db.get_value("Tally Sync Log", log_name, ["status", "tally_alter_id"])
		if log_name
		else ("", "")
	)
	if log_status == "Synced":
		# Imported already. It is never imported twice, but Tally may have changed it since.
		_note_change_after_import(log_name, voucher)
		return "skipped"
	if log_status == "Skipped" and (log_alter or "") == (voucher.alter_id or ""):
		return "skipped"

	# Not this connector's business: remembered as Skipped, so the daily re-check does not
	# fetch it again until Tally changes it. No mail, no Failed row.
	reason = ""
	if (voucher.remote_id or "").startswith(ERPNEXT_REMOTE_PREFIX):
		reason = _("Posted from ERPNext by this connector.")
	elif side == RECEIVE and not _is_customer_receipt(voucher, settings.tally_company):
		# Most of a client's receipts are not from customers (fixed deposits, export incentives, GST
		# refunds, income): not a Payment Entry against a Sales Invoice.
		reason = _("Not a receipt from a customer.")
	elif side == PAY and not _is_supplier_payment(voucher, settings.tally_company):
		# a client's payments are mostly expenses, salaries, taxes and deposits (1,593 of 4,006 in a year).
		reason = _("Not a payment to a supplier.")
	elif voucher.is_cancelled or voucher.is_optional:
		reason = _("Cancelled or optional in Tally.")
	if reason:
		_write_inbound_log(voucher, "Skipped", error=reason, side=side)
		return "skipped"

	existing_pe = frappe.db.get_value("Payment Entry", {"tally_guid": voucher.guid, "docstatus": 1}, "name")
	if existing_pe:
		_write_inbound_log(voucher, "Synced", pe_name=existing_pe, raw_response=raw_response, side=side)
		return "skipped"

	try:
		pe = build_payment_entry(voucher, settings) if side == PAY else build_receipt_entry(voucher, settings)
		pe.insert(ignore_permissions=True)
		pe.submit()
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception as exc:
		frappe.db.rollback()
		error = str(exc) or type(exc).__name__
		# The same voucher fails the same way on every poll while it stays in the window. Say it
		# once: no Error Log, no log save, no attempts++ (TSL-00025 reached 232 attempts in a day
		# and a half). Anything that changed -- a new reason, or the
		# voucher edited in Tally -- is a new failure and is written.
		if _is_repeat_failure(voucher, error):
			return "failed"
		if not isinstance(exc, frappe.ValidationError):
			frappe.log_error(
				title=f"Tally Connector: import of Tally {SIDES[side].voucher_class.lower()} {voucher.guid} crashed"
			)
		# raw_response is the whole poll's XML (may cover several vouchers) -- kept here
		# purely so a Failed row can be inspected without re-running the pull with logging on.
		_write_inbound_log(voucher, "Failed", error=error, raw_response=raw_response, side=side)
		return "failed"

	_write_inbound_log(voucher, "Synced", pe_name=pe.name, raw_response=raw_response, side=side)
	return "created"


def build_payment_entry(voucher: VoucherRecord, settings):
	"""Unsaved, fully allocated Payment Entry for a Tally Payment voucher. Raises MappingError on any gap."""
	tally_company = settings.tally_company
	company = _erp_company(settings)

	party_entry, bank_entry = _split_entries(voucher)
	amount = flt(party_entry.amount, 2)

	bills = party_entry.bills
	if not bills:
		raise MappingError(
			_("Payment has no bill-wise allocation in Tally. Only payments made against a bill are imported.")
		)
	not_against = sorted({b.bill_type or "?" for b in bills if b.bill_type != "Agst Ref"})
	if not_against:
		raise MappingError(
			_("Payment has {0} allocations. Only 'Agst Ref' (against a bill) is imported.").format(
				", ".join(not_against)
			)
		)
	if abs(sum(b.amount for b in bills) - amount) > AMOUNT_TOLERANCE:
		raise MappingError(_("Bill allocations do not add up to the payment amount {0}.").format(amount))

	supplier = resolve_supplier(party_entry.ledger, tally_company)
	bank_account = resolve_bank_account(bank_entry.ledger, tally_company, company)

	bill_invoices = [(bill, find_purchase_invoice(supplier, company, bill.name)) for bill in bills]
	invoices = {}
	for _bill, pi_name in bill_invoices:
		if pi_name not in invoices:
			invoices[pi_name] = frappe.db.get_value(
				"Purchase Invoice", pi_name, ["outstanding_amount", "credit_to"]
			)
	payable_accounts = {credit_to for _outstanding, credit_to in invoices.values()}
	if len(payable_accounts) != 1:
		raise MappingError(
			_("The bills belong to different payable accounts: {0}.").format(sorted(payable_accounts))
		)
	payable = next(iter(payable_accounts))

	# Foreign currency: a payable or bank account in a currency takes the line's amount in it,
	# at Tally's rate; bills are allocated in the payable account's currency. Rupees as before.
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	payable_currency = frappe.get_cached_value("Account", payable, "account_currency") or company_currency
	bank_currency = frappe.get_cached_value("Account", bank_account, "account_currency") or company_currency
	received_amount, target_rate = _amount_in(
		party_entry,
		payable_currency,
		company_currency,
		tally_company,
		_("Payable account {0}").format(payable),
	)
	paid_amount, source_rate = _amount_in(
		bank_entry, bank_currency, company_currency, tally_company, _("Bank account {0}").format(bank_account)
	)

	allocations: dict[str, float] = {}
	for bill, pi_name in bill_invoices:
		share = bill.foreign_amount if payable_currency != company_currency else bill.amount
		allocations[pi_name] = flt(allocations.get(pi_name, 0.0) + share, 2)
	for pi_name, allocated in allocations.items():
		outstanding = invoices[pi_name][0]
		if flt(allocated, 2) - flt(outstanding, 2) > AMOUNT_TOLERANCE:
			raise MappingError(
				_(
					"Purchase Invoice {0} has only {1} outstanding but the Tally payment allocates {2}."
				).format(pi_name, flt(outstanding, 2), flt(allocated, 2))
			)

	reference = voucher.voucher_number or voucher.guid
	remarks = _("Imported from Tally {0} {1}.").format(voucher.voucher_type or "Payment", reference)
	if voucher.narration:
		remarks = f"{remarks} {voucher.narration}"

	pe = frappe.new_doc("Payment Entry")
	pe.update(
		{
			"payment_type": "Pay",
			"company": company,
			"posting_date": voucher.date,
			"party_type": "Supplier",
			"party": supplier,
			"paid_from": bank_account,
			"paid_from_account_currency": bank_currency,
			"paid_to": payable,
			"paid_to_account_currency": payable_currency,
			"paid_amount": paid_amount,
			"received_amount": received_amount,
			"source_exchange_rate": source_rate,
			"target_exchange_rate": target_rate,
			"reference_no": reference[:140],
			"reference_date": voucher.date,
			"remarks": remarks,
			"tally_guid": voucher.guid,
			"tally_sync_status": "Synced",
		}
	)
	for pi_name, allocated in allocations.items():
		pe.append(
			"references",
			{
				"reference_doctype": "Purchase Invoice",
				"reference_name": pi_name,
				"allocated_amount": flt(allocated, 2),
			},
		)
	return pe


def _amount_in(
	entry: VoucherLedgerEntry, account_currency: str, company_currency: str, tally_company: str, what: str
) -> tuple[float, float]:
	"""
	(amount in the account's currency, rupees per unit) of a voucher line. An account in the company's
	currency takes the rupees; one in a foreign currency takes the line's amount in it, which must be
	the same currency in Tally, at the rate Tally's own rupees give.
	"""
	from tally_connector.tally_connector.sync.mapping import tally_currency

	rupees = abs(flt(entry.amount, 2))
	if not account_currency or account_currency == company_currency:
		return rupees, 1.0
	if not entry.currency or tally_currency(account_currency, tally_company) != entry.currency:
		raise MappingError(
			_("{0} is in {1}, but the Tally line is in {2}.").format(
				what, account_currency, entry.currency or company_currency
			)
		)
	foreign = abs(flt(entry.foreign_amount, 2))
	if not foreign:
		raise MappingError(_("The Tally line for {0} has no {1} amount.").format(what, account_currency))
	return foreign, rupees / foreign


def _split_entries(voucher: VoucherRecord) -> tuple[VoucherLedgerEntry, VoucherLedgerEntry]:
	"""MVP shape: exactly one party debit and one bank/cash credit of the same amount."""
	debits = [e for e in voucher.entries if e.amount > 0]
	credits = [e for e in voucher.entries if e.amount < 0]
	if len(debits) != 1 or len(credits) != 1:
		raise MappingError(
			_(
				"Only simple payments (one party, one bank/cash ledger) are imported. This voucher has "
				"{0} debit and {1} credit ledger(s)."
			).format(len(debits), len(credits))
		)
	party, bank = debits[0], credits[0]
	# Tally names the voucher's party itself. The debit side is assumed to be that party, so when
	# Tally says otherwise (a reversed or unusual voucher) refuse instead of importing against
	# whatever sits on the debit side. All 15 simple payments in the fixture agree.
	named = (voucher.party_ledger or "").strip()
	if named and named != (party.ledger or "").strip():
		raise MappingError(
			_("Tally names '{0}' as the party of this voucher, but the debited ledger is '{1}'.").format(
				named, party.ledger
			)
		)
	if abs(party.amount + bank.amount) > AMOUNT_TOLERANCE:
		raise MappingError(_("Party and bank amounts differ in this voucher."))
	if party.amount <= 0:
		raise MappingError(_("Payment amount must be greater than zero."))
	return party, bank


def resolve_supplier(ledger: str, tally_company: str) -> str:
	"""Tally party ledger → Supplier: explicit map, then tally_ledger_name, then supplier_name."""
	from tally_connector.tally_connector.sync.mapping import get_mapped_erp_names

	names = set(get_mapped_erp_names("Supplier", ledger, tally_company))
	names |= set(frappe.get_all("Supplier", filters={"tally_ledger_name": ledger}, pluck="name"))
	for row in frappe.get_all(
		"Supplier", filters={"supplier_name": ledger}, fields=["name", "tally_ledger_name"]
	):
		if not (row.tally_ledger_name or "").strip():
			names.add(row.name)
	if len(names) == 1:
		return names.pop()
	if not names:
		raise MappingError(_("No Supplier found for Tally ledger '{0}'.").format(ledger))
	raise MappingError(_("Tally ledger '{0}' matches several Suppliers: {1}.").format(ledger, sorted(names)))


def resolve_bank_account(ledger: str, tally_company: str, company: str) -> str:
	"""Tally bank/cash ledger → ERPNext Bank/Cash Account, via Tally Ledger Map only."""
	from tally_connector.tally_connector.sync.mapping import get_mapped_erp_names

	names = [
		name
		for name in get_mapped_erp_names("Account", ledger, tally_company)
		if frappe.db.get_value("Account", name, ["company", "account_type"])
		in ((company, "Bank"), (company, "Cash"))
	]
	if len(names) == 1:
		return names[0]
	if not names:
		raise MappingError(
			_("Map Tally ledger '{0}' to a Bank/Cash Account of {1} in Tally Ledger Map.").format(
				ledger, company
			)
		)
	raise MappingError(
		_("Tally ledger '{0}' is mapped to several Bank/Cash Accounts: {1}.").format(ledger, names)
	)


def find_purchase_invoice(supplier: str, company: str, bill_ref: str) -> str:
	"""Reverse of purchase_invoice.bill_ref_for: bill_no, else the PI name (when it had no bill_no)."""
	base = {"supplier": supplier, "company": company, "docstatus": 1, "is_return": 0}
	rows = frappe.get_all(
		"Purchase Invoice", filters={**base, "bill_no": bill_ref}, fields=["name", "outstanding_amount"]
	)
	if not rows:
		rows = [
			r
			for r in frappe.get_all(
				"Purchase Invoice",
				filters={**base, "name": bill_ref},
				fields=["name", "outstanding_amount", "bill_no"],
			)
			if not (r.bill_no or "").strip()
		]
	if len(rows) > 1:
		# A supplier can reuse an invoice number across years; prefer the one still open.
		open_rows = [r for r in rows if flt(r.outstanding_amount) > 0]
		rows = open_rows if open_rows else rows
	if len(rows) == 1:
		return rows[0].name
	if not rows:
		raise MappingError(
			_("No submitted Purchase Invoice of {0} with Supplier Invoice No / name '{1}'.").format(
				supplier, bill_ref
			)
		)
	raise MappingError(
		_("Bill '{0}' matches several open Purchase Invoices of {1}: {2}.").format(
			bill_ref, supplier, [r.name for r in rows]
		)
	)


# ---------------------------------------------------------------- receipts

UNALLOCATED_BILL_TYPES = ("New Ref", "On Account", "Advance")


def _receipt_party(voucher: VoucherRecord) -> str:
	"""The ledger a Receipt is from: the one Tally names, else the only credited line."""
	named = (voucher.party_ledger or "").strip()
	if named:
		return named
	credits = [e.ledger for e in voucher.entries if e.amount < 0]
	return credits[0] if len(credits) == 1 else ""


def _is_customer_receipt(voucher: VoucherRecord, tally_company: str) -> bool:
	"""
	A Receipt whose party ledger sits under Sundry Debtors (or a group inside it) in Tally. A ledger the
	mirror does not know yet counts as a customer, so a new customer is tried rather than missed.
	"""
	from tally_connector.tally_connector.sync.mapping import ledger_group_chain

	party = _receipt_party(voucher)
	if not party:
		return False
	chain = ledger_group_chain(tally_company, party)
	if chain is None:
		return True
	return any(group.casefold() == CUSTOMER_GROUP.casefold() for group in chain)


def _is_supplier_payment(voucher: VoucherRecord, tally_company: str) -> bool:
	"""
	A Payment with a debited ledger under Sundry Creditors (or a group inside it). A debited ledger the mirror
	does not know counts as a supplier, so a new supplier is tried rather than missed (as for receipts).
	"""
	from tally_connector.tally_connector.sync.mapping import ledger_group_chain

	named = (voucher.party_ledger or "").strip()
	candidates = [named] if named else [e.ledger for e in voucher.entries if e.amount > 0]
	for ledger in candidates:
		chain = ledger_group_chain(tally_company, ledger)
		if chain is None or any(group.casefold() == SUPPLIER_GROUP.casefold() for group in chain):
			return True
	return False


def resolve_customer(ledger: str, tally_company: str) -> str:
	"""Tally party ledger → Customer: explicit map, then tally_ledger_name, then customer_name."""
	from tally_connector.tally_connector.sync.mapping import get_mapped_erp_names

	names = set(get_mapped_erp_names("Customer", ledger, tally_company))
	names |= set(frappe.get_all("Customer", filters={"tally_ledger_name": ledger}, pluck="name"))
	for row in frappe.get_all(
		"Customer", filters={"customer_name": ledger}, fields=["name", "tally_ledger_name"]
	):
		if not (row.tally_ledger_name or "").strip():
			names.add(row.name)
	if len(names) == 1:
		return names.pop()
	if not names:
		raise MappingError(_("No Customer found for Tally ledger '{0}'.").format(ledger))
	raise MappingError(_("Tally ledger '{0}' matches several Customers: {1}.").format(ledger, sorted(names)))


def find_sales_invoice(customer: str, company: str, bill_ref: str) -> str:
	"""The bill a Sales Invoice goes to Tally with is its own name (sales_invoice.py)."""
	name = frappe.db.get_value(
		"Sales Invoice",
		{"name": bill_ref, "customer": customer, "company": company, "docstatus": 1, "is_return": 0},
		"name",
	)
	if not name:
		raise MappingError(_("No submitted Sales Invoice {0} of {1}.").format(bill_ref, customer))
	return name


def _deduction_account(ledger: str, tally_company: str, company: str) -> str:
	"""A TDS or bank charges line → the ERPNext Account mapped to its Tally ledger."""
	from tally_connector.tally_connector.sync.mapping import get_mapped_erp_names

	names = [
		n
		for n in get_mapped_erp_names("Account", ledger, tally_company)
		if frappe.db.get_value("Account", n, "company") == company
	]
	if len(names) == 1:
		return names[0]
	if not names:
		raise MappingError(
			_("Map Tally ledger '{0}' to an Account of {1} in Tally Ledger Map.").format(ledger, company)
		)
	raise MappingError(_("Tally ledger '{0}' is mapped to several Accounts: {1}.").format(ledger, names))


def build_receipt_entry(voucher: VoucherRecord, settings):
	"""
	Unsaved Payment Entry (Receive) for a Tally Receipt voucher. Raises MappingError on any gap.

	One customer line (credit) and debits: exactly one of them goes to a Bank/Cash account, any other
	(TDS, bank charges) becomes a deduction. Agst Ref bills are allocated to the Sales Invoices of those
	names; New Ref / On Account money stays unallocated, as an advance for a later reconciliation.
	In a foreign currency, a customer account in that currency takes the dollars at Tally's rate.
	"""
	tally_company = settings.tally_company
	company = _erp_company(settings)
	company_currency = frappe.get_cached_value("Company", company, "default_currency")

	credits = [e for e in voucher.entries if e.amount < 0]
	debits = [e for e in voucher.entries if e.amount > 0]
	if len(credits) != 1 or not debits:
		raise MappingError(
			_(
				"Only receipts from one customer are imported. This voucher has {0} credit and {1} debit ledger(s)."
			).format(len(credits), len(debits))
		)
	party_entry = credits[0]
	named = (voucher.party_ledger or "").strip()
	if named and named != (party_entry.ledger or "").strip():
		raise MappingError(
			_("Tally names '{0}' as the party of this voucher, but the credited ledger is '{1}'.").format(
				named, party_entry.ledger
			)
		)
	customer = resolve_customer(party_entry.ledger, tally_company)

	bank, deductions = None, []
	for entry in debits:
		try:
			account = resolve_bank_account(entry.ledger, tally_company, company)
		except MappingError:
			deductions.append(entry)
			continue
		if bank:
			raise MappingError(
				_("Receipt has more than one bank/cash line ({0}, {1}).").format(bank[0].ledger, entry.ledger)
			)
		bank = (entry, account)
	if not bank:
		raise MappingError(
			_("No line of this receipt is a mapped Bank/Cash Account of {0}: {1}.").format(
				company, ", ".join(e.ledger for e in debits)
			)
		)
	bank_entry, bank_account = bank

	party_rupees = flt(-party_entry.amount, 2)
	if party_rupees <= 0:
		raise MappingError(_("Receipt amount must be greater than zero."))
	if abs(party_rupees - flt(bank_entry.amount + sum(e.amount for e in deductions), 2)) > AMOUNT_TOLERANCE:
		raise MappingError(
			_("Bank and deduction lines do not add up to the receipt amount {0}.").format(party_rupees)
		)

	receivable = _receivable_account(customer, company)
	receivable_currency = (
		frappe.get_cached_value("Account", receivable, "account_currency") or company_currency
	)
	bank_currency = frappe.get_cached_value("Account", bank_account, "account_currency") or company_currency

	party_amount, source_rate = _amount_in(
		party_entry,
		receivable_currency,
		company_currency,
		tally_company,
		_("Receivable account {0}").format(receivable),
	)
	received_amount, target_rate = _amount_in(
		bank_entry, bank_currency, company_currency, tally_company, _("Bank account {0}").format(bank_account)
	)
	if deductions and receivable_currency != company_currency:
		raise MappingError(_("Deductions on a foreign currency receipt are not imported yet."))
	# ERPNext's paid_amount on a Receive is what reaches the bank; deductions come on top of it, and
	# the customer is credited with both (found live: given the customer's total, ERPNext credited the
	# deduction twice as an advance).
	deducted = flt(sum(e.amount for e in deductions), 2)
	paid_amount = flt(party_amount - deducted, 2)

	allocations: dict[str, float] = {}
	unknown = sorted(
		{
			b.bill_type or "?"
			for b in party_entry.bills
			if b.bill_type not in ("Agst Ref", *UNALLOCATED_BILL_TYPES)
		}
	)
	if unknown:
		raise MappingError(
			_("Receipt has {0} allocations, which are not imported.").format(", ".join(unknown))
		)
	for bill in party_entry.bills:
		if bill.bill_type != "Agst Ref":
			continue
		si_name = find_sales_invoice(customer, company, bill.name)
		amount = bill.foreign_amount if receivable_currency != company_currency else bill.amount
		allocations[si_name] = flt(allocations.get(si_name, 0.0) + amount, 2)
	for si_name, allocated in allocations.items():
		outstanding, debit_to = frappe.db.get_value(
			"Sales Invoice", si_name, ["outstanding_amount", "debit_to"]
		)
		if debit_to != receivable:
			raise MappingError(
				_("Sales Invoice {0} is booked to {1}, not to {2}.").format(si_name, debit_to, receivable)
			)
		if flt(allocated, 2) - flt(outstanding, 2) > AMOUNT_TOLERANCE:
			raise MappingError(
				_("Sales Invoice {0} has only {1} outstanding but the Tally receipt allocates {2}.").format(
					si_name, flt(outstanding, 2), flt(allocated, 2)
				)
			)
	if sum(allocations.values()) - party_amount > AMOUNT_TOLERANCE:
		raise MappingError(_("Bill allocations exceed the receipt amount {0}.").format(party_amount))

	reference = voucher.voucher_number or voucher.guid
	remarks = _("Imported from Tally {0} {1}.").format(voucher.voucher_type or "Receipt", reference)
	advances = [b.name for b in party_entry.bills if b.bill_type in UNALLOCATED_BILL_TYPES and b.name]
	if advances:
		remarks += " " + _("Unallocated (advance) against Tally bill(s): {0}.").format(", ".join(advances))
	if voucher.narration:
		remarks = f"{remarks} {voucher.narration}"

	pe = frappe.new_doc("Payment Entry")
	pe.update(
		{
			"payment_type": "Receive",
			"company": company,
			"posting_date": voucher.date,
			"party_type": "Customer",
			"party": customer,
			"paid_from": receivable,
			"paid_from_account_currency": receivable_currency,
			"paid_to": bank_account,
			"paid_to_account_currency": bank_currency,
			"paid_amount": flt(paid_amount, 2),
			"received_amount": flt(received_amount, 2),
			"source_exchange_rate": source_rate,
			"target_exchange_rate": target_rate,
			"reference_no": reference[:140],
			"reference_date": voucher.date,
			"remarks": remarks,
			"tally_guid": voucher.guid,
			"tally_sync_status": "Synced",
		}
	)
	if deductions:
		cost_center = frappe.get_cached_value("Company", company, "cost_center")
		for entry in deductions:
			pe.append(
				"deductions",
				{
					"account": _deduction_account(entry.ledger, tally_company, company),
					"cost_center": cost_center,
					"amount": flt(entry.amount, 2),
				},
			)
	for si_name, allocated in allocations.items():
		pe.append(
			"references",
			{"reference_doctype": "Sales Invoice", "reference_name": si_name, "allocated_amount": allocated},
		)
	return pe


def _receivable_account(customer: str, company: str) -> str:
	from erpnext.accounts.party import get_party_account

	account = get_party_account("Customer", customer, company)
	if not account:
		raise MappingError(_("Customer {0} has no receivable account in {1}.").format(customer, company))
	return account


def retry_inbound_log(log_name: str) -> dict:
	"""
	Fetch this one voucher from Tally again (its day, its MASTERID) and process it: not a replay of the stored
	payload, which would repeat the old failure even after a mapping or a parsing fix. A Skipped voucher is
	looked at again too (its party may be known now). Nothing else is read, and the counter is not touched.
	"""
	log = frappe.get_doc("Tally Sync Log", log_name)
	payload = frappe.parse_json(log.payload) or {}
	voucher_date, master_id = payload.get("date") or "", str(payload.get("masterid") or "").strip()
	if not voucher_date or not master_id:
		frappe.throw(_("This log has no voucher date or MASTERID to fetch from Tally."))
	side = payload.get("side") or PAY
	settings = get_settings()
	tally_company = (settings.tally_company or "").strip()
	lock = frappe.cache().lock(
		f"tally_pull_payments:{frappe.local.site}" + ("" if side == PAY else f":{side}"), timeout=300
	)
	if not lock.acquire(blocking=False):
		return {"ok": False, "status": log.status, "message": _("A pull is running. Try again in a minute.")}
	try:
		client = TallyClient.from_settings(settings)
		_counter, error = _company_counter(client, tally_company)
		if not error:
			raw, error = _read_reply(
				client,
				build_payment_vouchers_export_xml(
					tally_company,
					voucher_date,
					voucher_date,
					voucher_class=SIDES[side].voucher_class,
					master_ids=[master_id],
				),
				voucher_date,
				voucher_date,
			)
		if error:
			return {"ok": False, "status": log.status, "message": error}
		if log.status == "Skipped":
			frappe.db.set_value("Tally Sync Log", log.name, "tally_alter_id", "", update_modified=False)
		state = frappe._dict(counts={"created": 0, "skipped": 0, "failed": 0}, out_of_window=0)
		_process_reply(raw, settings, side, voucher_date, voucher_date, state)
		if not sum(state.counts.values()):
			return {
				"ok": False,
				"status": log.status,
				"message": _("Tally has no voucher with MASTERID {0} on {1} any more.").format(
					master_id, voucher_date
				),
			}
	finally:
		try:
			lock.release()
		except Exception:
			pass

	log.reload()
	if log.status == "Synced":
		return {"ok": True, "status": "Synced", "message": log.last_result or _("Imported.")}
	return {"ok": False, "status": log.status, "message": log.error_message}


def _erp_company(settings) -> str:
	company = (getattr(settings, "erpnext_company", "") or "").strip()
	if company:
		return company
	companies = frappe.get_all("Company", pluck="name", limit=2)
	if len(companies) == 1:
		return companies[0]
	raise MappingError(_("Map the ERPNext Company for this Tally company in Tally Settings."))


def _find_inbound_log(guid: str) -> str:
	return (
		frappe.db.get_value(
			"Tally Sync Log",
			{"direction": DIRECTION_TALLY_TO_ERP, "tally_guid": guid},
			"name",
		)
		or ""
	)


TALLY_EDITED = "Edited in Tally"
TALLY_CANCELLED = "Cancelled in Tally"
TALLY_DELETED = "Deleted in Tally"
MAX_DELETE_CHECKS = 25  # Tally lookups per pull; the rest wait for the next poll


def _note_change_after_import(log_name: str, voucher: VoucherRecord) -> None:
	"""
	Flag a voucher that was edited or cancelled in Tally after its Payment Entry was created.

	Tally counts every edit in ALTERID. The Payment Entry is never touched here: unwinding a
	payment that is already allocated and posted is an accountant's decision, so the log is
	marked and managers are told once per change.
	"""
	stored_alter, change, payload = frappe.db.get_value(
		"Tally Sync Log", log_name, ["tally_alter_id", "tally_change", "payload"]
	)
	# Logs written before AlterID was kept have it only inside their stored payload.
	seen = stored_alter or (frappe.parse_json(payload or "{}") or {}).get("alter_id") or ""
	current = voucher.alter_id or ""

	if voucher.is_cancelled:
		if change == TALLY_CANCELLED:
			return
		new_change = TALLY_CANCELLED
	elif current and seen and current != seen:
		new_change = TALLY_EDITED
	else:
		if current and not stored_alter:
			frappe.db.set_value("Tally Sync Log", log_name, "tally_alter_id", current, update_modified=False)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return

	frappe.db.set_value("Tally Sync Log", log_name, {"tally_change": new_change, "tally_alter_id": current})
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	from tally_connector.tally_connector.sync.notify import notify_tally_change

	notify_tally_change(log_name, new_change)


def _flag_deleted_vouchers(
	client, tally_company: str, start, end, seen_guids: set[str], side: str = PAY
) -> int:
	"""
	Flag imported vouchers that were deleted in Tally (A3.4). Returns how many were flagged.

	A voucher that is not in a clean read of the whole window is either deleted or was given a
	date outside the window (the window filters on date). The export cannot say which, so each
	candidate is looked up by its MASTERID: gone -> "Deleted in Tally"; still there -> left
	alone (an edit shows up through its AlterID when it is next seen). If Tally cannot answer,
	nothing is flagged and the next pull tries again. The Payment Entry is never touched.

	Known limit: Tally can reuse a deleted voucher's MASTERID for a new voucher; the lookup then
	finds the new one. Not seen so far; the check below compares the GUID, which would only
	differ if the company GUID changed.
	"""
	candidates = []
	rows = frappe.get_all(
		"Tally Sync Log",
		filters={"direction": DIRECTION_TALLY_TO_ERP, "status": "Synced", **routing.log_filter()},
		fields=["name", "tally_guid", "tally_change", "payload"],
		order_by="creation desc",
		limit=2000,
	)
	for row in rows:
		if row.tally_change in (TALLY_CANCELLED, TALLY_DELETED) or row.tally_guid in seen_guids:
			continue
		payload = frappe.parse_json(row.payload or "{}") or {}
		if (payload.get("side") or PAY) != side:
			# Only this pull's own kind of voucher was read, so only those can be missing from it.
			continue
		voucher_date = str(payload.get("date") or "")
		masterid = str(payload.get("masterid") or "").strip()
		if masterid and str(start) <= voucher_date <= str(end):
			candidates.append((row, masterid, voucher_date))

	flagged = 0
	for row, masterid, voucher_date in candidates[:MAX_DELETE_CHECKS]:
		# The voucher's last known date first, then every year: a voucher whose date was
		# changed in Tally is still found, not flagged as deleted.
		looked = readback.lookup(client, tally_company, masterid, voucher_date)
		if looked.state == readback.UNAVAILABLE:
			break
		if looked.state == readback.FOUND and looked.shape.guid == row.tally_guid:
			continue
		frappe.db.set_value("Tally Sync Log", row.name, "tally_change", TALLY_DELETED)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		from tally_connector.tally_connector.sync.notify import notify_tally_change

		notify_tally_change(row.name, TALLY_DELETED)
		flagged += 1
	return flagged


def _is_repeat_failure(voucher: VoucherRecord, error: str) -> bool:
	"""True if this voucher's inbound log is already Failed with this error for this exact voucher."""
	name = _find_inbound_log(voucher.guid)
	if not name:
		return False
	status, stored_error, stored_payload = frappe.db.get_value(
		"Tally Sync Log", name, ["status", "error_message", "payload"]
	)
	if status != "Failed" or (stored_error or "") != (error or "")[:1000]:
		return False
	# Round-trip through JSON so tuples compare equal to the lists that were stored.
	current = frappe.parse_json(frappe.as_json(asdict(voucher)))
	stored = frappe.parse_json(stored_payload or "{}") or {}
	stored.pop("side", None)
	return current == stored


def _write_inbound_log(
	voucher: VoucherRecord,
	status: str,
	*,
	pe_name: str = "",
	error: str = "",
	raw_response: str = "",
	side: str = PAY,
):
	name = _find_inbound_log(voucher.guid)
	log = frappe.get_doc("Tally Sync Log", name) if name else frappe.new_doc("Tally Sync Log")
	previous_error = log.error_message or ""
	now = now_datetime()

	log.reference_doctype = "Payment Entry"
	log.reference_name = pe_name or None
	log.direction = DIRECTION_TALLY_TO_ERP
	log.status = status
	log.tally_guid = voucher.guid
	log.tally_alter_id = voucher.alter_id or ""
	# Shown with the log, as on a pushed voucher's; the payload keeps it too, and that copy is what is read.
	log.tally_masterid = (voucher.masterid or "").strip()
	# A Receipt's log says so; a Payment's payload stays as it always was.
	log.payload = frappe.as_json({**asdict(voucher), **({} if side == PAY else {"side": side})}, indent=2)
	log.error_message = (error or "")[:1000]
	if raw_response:
		log.response_xml = raw_response
	log.attempts = int(log.attempts or 0) + 1
	log.last_attempt_on = now
	log.next_retry_on = None
	if status == "Synced":
		log.synced_on = now
		log.last_result = _("Payment Entry {0} created from Tally voucher {1}.").format(
			pe_name, voucher.voucher_number or voucher.guid
		)
	elif status == "Skipped":
		log.last_result = _("Tally voucher {0} dated {1} skipped: {2}").format(
			voucher.voucher_number or voucher.guid, voucher.date, error
		)
	else:
		log.last_result = _("Tally voucher {0} dated {1} not imported.").format(
			voucher.voucher_number or voucher.guid, voucher.date
		)
	log.flags.ignore_links = True
	log.save(ignore_permissions=True) if name else log.insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	# Polls retry Failed vouchers every few minutes; only alert when the reason is new.
	if status == "Failed" and log.error_message != previous_error:
		from tally_connector.tally_connector.sync.notify import notify_sync_failure

		notify_sync_failure(log.name, log.error_message)


def _scan_floor(settings, today):
	"""
	Where the scan starts: the cut-over date ("Import Tally Payments From"), or the start of the
	previous financial year when that is later. Tally reads every voucher of the range it is given, so the
	range must not grow with the years the connector has run (a client: one year 2.8 s, all years 11-13 s).
	"""
	from datetime import date

	from tally_connector.tally_connector.xml_builder import financial_year_of

	this_year = int(financial_year_of(str(today))[0][:4])
	return max(_import_floor(settings, today), getdate(date(this_year - 1, 4, 1)))


def _slices(start, end, days: int = SLICE_DAYS) -> list[tuple]:
	"""Split start..end (inclusive) into consecutive, non-overlapping slices of at most `days` days, oldest first."""
	slices = []
	cursor = getdate(start)
	last = getdate(end)
	while cursor <= last:
		slice_end = min(add_days(cursor, days - 1), last)
		slices.append((cursor, getdate(slice_end)))
		cursor = add_days(slice_end, 1)
	return slices


def _in_slice(voucher: VoucherRecord, slice_start, slice_end) -> bool:
	"""True when the voucher's own date lies inside the slice that was requested."""
	try:
		date = getdate(voucher.date)
	except Exception:
		return False
	return getdate(slice_start) <= date <= getdate(slice_end)


def _import_floor(settings, today):
	"""The cut-over date. Empty on the first pull: fix it at FIRST_RUN_DAYS back and keep it."""
	floor = getattr(settings, "inbound_payments_from", None)
	if floor:
		return getdate(floor)
	floor = add_days(today, -FIRST_RUN_DAYS)
	frappe.db.set_single_value("Tally Settings", "inbound_payments_from", floor)
	settings.inbound_payments_from = floor
	return getdate(floor)


def _cursor_name(tally_company: str, side: str) -> str:
	filters = {"parent": "Tally Settings", "document": SIDES[side].rule, "tally_company": tally_company}
	return frappe.db.get_value("Tally Pull Cursor", filters, "name") or ""


def _cursor(tally_company: str, side: str) -> dict:
	name = _cursor_name(tally_company, side)
	if not name:
		return {}
	return (
		frappe.db.get_value(
			"Tally Pull Cursor", name, ["last_alter_id", "last_recheck_on", "last_pulled_on"], as_dict=True
		)
		or {}
	)


def _recheck_due(cursor: dict) -> bool:
	done = cursor.get("last_recheck_on")
	return not done or (now_datetime() - get_datetime(done)).total_seconds() >= RECHECK_HOURS * 3600


def _save_cursor(
	tally_company: str, side: str, *, result: str = "", counter: int | None = None, recheck_on=None
) -> None:
	values = {"last_pulled_on": now_datetime(), "last_result": result}
	if counter is not None:
		values["last_alter_id"] = counter
	if recheck_on is not None:
		values["last_recheck_on"] = recheck_on
	name = _cursor_name(tally_company, side)
	if name:
		frappe.db.set_value("Tally Pull Cursor", name, values, update_modified=False)
		return
	# Insert the child row directly: saving Tally Settings would re-run its validation.
	frappe.get_doc(
		{
			"doctype": "Tally Pull Cursor",
			"parent": "Tally Settings",
			"parenttype": "Tally Settings",
			"parentfield": "pull_cursors",
			"idx": frappe.db.count("Tally Pull Cursor", {"parent": "Tally Settings"}) + 1,
			"tally_company": tally_company,
			"document": SIDES[side].rule,
			**values,
		}
	).db_insert()
