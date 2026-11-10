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
from frappe.utils import add_days, flt, getdate, now_datetime, nowdate

from tally_connector.tally_connector.sync import readback
from tally_connector.tally_connector.sync import routing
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
FIRST_RUN_DAYS = 7
LOOKBACK_DAYS = 45
SLICE_DAYS = 10
AMOUNT_TOLERANCE = 0.01
ERPNEXT_REMOTE_PREFIX = "ERPNEXT-"


def poll_tally_payments():
	"""Scheduler entry point."""
	settings = get_settings()
	if not is_rule_enabled(RULE_DOCUMENT, DIRECTION_TALLY_TO_ERP, settings):
		return

	def pull():
		try:
			pull_payments(settings, trigger="scheduler")
		except Exception:
			frappe.log_error(title="Tally Connector: payment pull failed")

	routing.for_each(pull)


def pull_payments(settings=None, trigger: str = "manual", from_date: str | None = None) -> dict:
	# Inside a company the settings passed in are the un-routed ones.
	settings = (None if routing.active() else settings) or get_settings()
	manual = trigger == "manual"
	if not is_connector_enabled(settings):
		frappe.throw(_("Enable Tally Connector in Tally Settings first."))
	if not is_rule_enabled(RULE_DOCUMENT, DIRECTION_TALLY_TO_ERP, settings):
		frappe.throw(_("Add an enabled Sync Rule: {0} · {1}.").format(RULE_DOCUMENT, DIRECTION_TALLY_TO_ERP))

	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		frappe.throw(_("Set Tally Company Name in Tally Settings."))

	lock = frappe.cache().lock(f"tally_pull_payments:{frappe.local.site}", timeout=900)
	if not lock.acquire(blocking=False):
		return {"ok": False, "message": _("A payment pull is already running. Try again in a minute.")}

	try:
		start, end = _window(settings, from_date)
		client = TallyClient.from_settings(settings)

		counts = {"created": 0, "skipped": 0, "failed": 0}
		out_of_window = 0
		seen_guids: set[str] = set()
		# Oldest slice first. Each one is a short, separate request (~16 KB per voucher comes back),
		# so a big window is many small calls on Tally's single thread instead of one huge one.
		for slice_start, slice_end in _slices(start, end):
			result = client.post_xml(
				build_payment_vouchers_export_xml(tally_company, str(slice_start), str(slice_end))
			)
			raw = result.raw or ""
			unreadable, repairs = inspect_response(raw) if result.ok else ("", [])
			if not result.ok or "<LINEERROR>" in raw.upper() or unreadable:
				# Stop here and leave the cursor alone. Slices already read were imported and
				# committed, and re-reading them next time is harmless (an imported voucher is skipped).
				error = result.error or (unreadable and _("Tally sent an unusable reply: {0}").format(unreadable)) or raw[:500] or _("unknown error")
				error = _("{0} (slice {1} to {2})").format(error, slice_start, slice_end)
				if manual:
					frappe.throw(_("Could not read payments from Tally: {0}").format(error))
				frappe.log_error(title="Tally Connector: payment pull rejected", message=error)
				return {"ok": False, "message": error, **counts}

			_report_repairs(repairs, slice_start, slice_end)
			for voucher in parse_vouchers(raw):
				if not _in_slice(voucher, slice_start, slice_end):
					# Tally is asked for a date range with a filter, and some builds have ignored the
					# upper bound before. A voucher outside what was asked for is not trusted.
					out_of_window += 1
					continue
				seen_guids.add(voucher.guid)
				counts[process_payment_voucher(voucher, settings, raw_response=raw)] += 1

		# Every slice was read whole (a failed one returned above), so an imported voucher that
		# is not in the window is missing from Tally or has moved date: tell the two apart.
		deleted = _flag_deleted_vouchers(client, tally_company, start, end, seen_guids)

		_touch_cursor(tally_company, now_datetime())
		frappe.db.commit()
		message = _("Tally payments {0} to {1}: {2} created, {3} failed, {4} skipped.").format(
			start, end, counts["created"], counts["failed"], counts["skipped"]
		)
		if out_of_window:
			message += " " + _("{0} voucher(s) outside the requested dates were ignored.").format(out_of_window)
		if deleted:
			message += " " + _("{0} imported voucher(s) no longer exist in Tally.").format(deleted)
		return {"ok": True, "message": message, "out_of_window": out_of_window, "deleted": deleted, **counts}
	finally:
		try:
			lock.release()
		except Exception:
			pass


def _report_repairs(repairs: list[str], slice_start, slice_end) -> None:
	"""
	Log what the recovering parser repaired beyond the expected control characters (A2.1).

	The same reply is read again on every poll while the voucher stays in the window, so a
	given set of repairs is logged once a day, not every ten minutes.
	"""
	if not repairs:
		return
	message = _("Slice {0} to {1}: Tally's reply needed repair. Vouchers after a damaged spot may be missing.").format(
		slice_start, slice_end
	) + "\n" + "\n".join(repairs)
	key = "tally_xml_repairs:" + hashlib.sha1(" | ".join(repairs).encode()).hexdigest()[:16]
	if frappe.cache().get_value(key):
		return
	frappe.cache().set_value(key, 1, expires_in_sec=24 * 3600)
	frappe.log_error(title="Tally Connector: Tally reply needed repair", message=message)


def process_payment_voucher(voucher: VoucherRecord, settings, *, raw_response: str = "") -> str:
	"""Import one Tally Payment voucher. Returns "created", "skipped" or "failed"."""
	if (voucher.remote_id or "").startswith(ERPNEXT_REMOTE_PREFIX):
		# Posted from ERPNext by this connector -- already has its own document here.
		return "skipped"

	log_name = _find_inbound_log(voucher.guid)
	if log_name and frappe.db.get_value("Tally Sync Log", log_name, "status") == "Synced":
		# Imported already. It is never imported twice, but Tally may have changed it since.
		_note_change_after_import(log_name, voucher)
		return "skipped"

	if voucher.is_cancelled or voucher.is_optional:
		return "skipped"

	existing_pe = frappe.db.get_value("Payment Entry", {"tally_guid": voucher.guid, "docstatus": 1}, "name")
	if existing_pe:
		_write_inbound_log(voucher, "Synced", pe_name=existing_pe, raw_response=raw_response)
		return "skipped"

	try:
		pe = build_payment_entry(voucher, settings)
		pe.insert(ignore_permissions=True)
		pe.submit()
		frappe.db.commit()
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
			frappe.log_error(title=f"Tally Connector: import of Tally payment {voucher.guid} crashed")
		# raw_response is the whole poll's XML (may cover several vouchers) -- kept here
		# purely so a Failed row can be inspected without re-running the pull with logging on.
		_write_inbound_log(voucher, "Failed", error=error, raw_response=raw_response)
		return "failed"

	_write_inbound_log(voucher, "Synced", pe_name=pe.name, raw_response=raw_response)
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

	allocations: dict[str, float] = {}
	for bill in bills:
		pi_name = find_purchase_invoice(supplier, company, bill.name)
		allocations[pi_name] = allocations.get(pi_name, 0.0) + bill.amount

	payable_accounts = set()
	for pi_name, allocated in allocations.items():
		outstanding, credit_to = frappe.db.get_value("Purchase Invoice", pi_name, ["outstanding_amount", "credit_to"])
		payable_accounts.add(credit_to)
		if flt(allocated, 2) - flt(outstanding, 2) > AMOUNT_TOLERANCE:
			raise MappingError(
				_("Purchase Invoice {0} has only {1} outstanding but the Tally payment allocates {2}.").format(
					pi_name, flt(outstanding, 2), flt(allocated, 2)
				)
			)
	if len(payable_accounts) != 1:
		raise MappingError(_("The bills belong to different payable accounts: {0}.").format(sorted(payable_accounts)))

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
			"paid_to": payable_accounts.pop(),
			"paid_amount": amount,
			"received_amount": amount,
			"source_exchange_rate": 1,
			"target_exchange_rate": 1,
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
	for row in frappe.get_all("Supplier", filters={"supplier_name": ledger}, fields=["name", "tally_ledger_name"]):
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
		if frappe.db.get_value("Account", name, ["company", "account_type"]) in ((company, "Bank"), (company, "Cash"))
	]
	if len(names) == 1:
		return names[0]
	if not names:
		raise MappingError(
			_("Map Tally ledger '{0}' to a Bank/Cash Account of {1} in Tally Ledger Map.").format(ledger, company)
		)
	raise MappingError(_("Tally ledger '{0}' is mapped to several Bank/Cash Accounts: {1}.").format(ledger, names))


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
				"Purchase Invoice", filters={**base, "name": bill_ref}, fields=["name", "outstanding_amount", "bill_no"]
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
			_("No submitted Purchase Invoice of {0} with Supplier Invoice No / name '{1}'.").format(supplier, bill_ref)
		)
	raise MappingError(
		_("Bill '{0}' matches several open Purchase Invoices of {1}: {2}.").format(
			bill_ref, supplier, [r.name for r in rows]
		)
	)


def retry_inbound_log(log_name: str) -> dict:
	"""
	Re-fetch this voucher's day from Tally and reprocess it -- not a replay of the stale
	stored payload. That payload is whatever Tally sent back on the original failed pull;
	replaying it locally would repeat the exact same failure forever, even after Tally is
	reachable again or a request/parsing fix (e.g. a FETCH field we'd been missing) changes
	what Tally actually sends. Re-fetching also means an unreachable Tally fails honestly
	with a connectivity error instead of restating the old data-shaped reason.
	"""
	log = frappe.get_doc("Tally Sync Log", log_name)
	voucher_date = (frappe.parse_json(log.payload) or {}).get("date") or ""
	if not voucher_date:
		frappe.throw(_("This log has no voucher date to re-fetch from Tally."))

	pull_result = pull_payments(get_settings(), trigger="manual", from_date=voucher_date)
	if not pull_result.get("ok"):
		# e.g. another pull already in progress -- nothing was re-fetched, so this log's
		# status hasn't changed and re-reporting its old error would be misleading again.
		return {"ok": False, "status": log.status, "message": pull_result.get("message")}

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
			frappe.db.commit()
		return

	frappe.db.set_value("Tally Sync Log", log_name, {"tally_change": new_change, "tally_alter_id": current})
	frappe.db.commit()

	from tally_connector.tally_connector.sync.notify import notify_tally_change

	notify_tally_change(log_name, new_change)


def _flag_deleted_vouchers(client, tally_company: str, start, end, seen_guids: set[str]) -> int:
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
		voucher_date = str(payload.get("date") or "")
		masterid = str(payload.get("masterid") or "").strip()
		if masterid and str(start) <= voucher_date <= str(end):
			candidates.append((row, masterid))

	flagged = 0
	for row, masterid in candidates[:MAX_DELETE_CHECKS]:
		looked = readback.lookup(client, tally_company, masterid)
		if looked.state == readback.UNAVAILABLE:
			break
		if looked.state == readback.FOUND and looked.shape.guid == row.tally_guid:
			continue
		frappe.db.set_value("Tally Sync Log", row.name, "tally_change", TALLY_DELETED)
		frappe.db.commit()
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
	return current == frappe.parse_json(stored_payload or "{}")


def _write_inbound_log(
	voucher: VoucherRecord, status: str, *, pe_name: str = "", error: str = "", raw_response: str = ""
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
	log.payload = frappe.as_json(asdict(voucher), indent=2)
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
	else:
		log.last_result = _("Tally voucher {0} dated {1} not imported.").format(
			voucher.voucher_number or voucher.guid, voucher.date
		)
	log.flags.ignore_links = True
	log.save(ignore_permissions=True) if name else log.insert(ignore_permissions=True)
	frappe.db.commit()

	# Polls retry Failed vouchers every few minutes; only alert when the reason is new.
	if status == "Failed" and log.error_message != previous_error:
		from tally_connector.tally_connector.sync.notify import notify_sync_failure

		notify_sync_failure(log.name, log.error_message)


def _window(settings, from_date: str | None) -> tuple:
	"""
	(start, end) of the vouchers to read.

	Always the last LOOKBACK_DAYS, not "since the last pull": Tally dates a voucher by its own
	date, so a payment entered today for last week is invisible to a window that starts at the
	last pull . Re-reading is harmless -- an imported
	voucher is skipped by GUID. The window never starts before "Import Tally Payments From".
	An explicit From Date (manual pull) overrides both.
	"""
	end = getdate(nowdate())
	if from_date:
		return getdate(from_date), end
	floor = _import_floor(settings, end)
	return max(floor, add_days(end, -LOOKBACK_DAYS)), end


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


def _touch_cursor(tally_company: str, when):
	filters = {"parent": "Tally Settings", "document": RULE_DOCUMENT, "tally_company": tally_company}
	name = frappe.db.get_value("Tally Pull Cursor", filters, "name")
	if name:
		frappe.db.set_value("Tally Pull Cursor", name, "last_pulled_on", when, update_modified=False)
		return
	# Insert the child row directly: saving Tally Settings would re-run its validation.
	row = frappe.get_doc(
		{
			"doctype": "Tally Pull Cursor",
			"parent": "Tally Settings",
			"parenttype": "Tally Settings",
			"parentfield": "pull_cursors",
			"idx": frappe.db.count("Tally Pull Cursor", {"parent": "Tally Settings"}) + 1,
			"tally_company": tally_company,
			"document": RULE_DOCUMENT,
			"last_pulled_on": when,
		}
	)
	row.db_insert()
