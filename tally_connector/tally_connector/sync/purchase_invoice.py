# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Push submitted Purchase Invoices to Tally as Purchase vouchers (invoice mode), and their returns
as Debit Notes: stock out of the godown, against the original bill.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt

from tally_connector.tally_connector.sync import documents
from tally_connector.tally_connector.sync.gst_header import party_gst_header
from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	already_synced,
	find_log,
	narration_with_remote_id,
	voucher_remote_id,
)
from tally_connector.tally_connector.voucher_model import AGAINST_REF, NEW_REF, TallyVoucher
from tally_connector.tally_connector.xml_builder import purchase_voucher

DOCTYPE = "Purchase Invoice"
VOUCHER_TYPE = "Purchase"
DEBIT_NOTE = "Debit Note"  # both the Sync Rule document and Tally's voucher type
MAX_ROUNDING_DIFF = 1.0
PURCHASE_GROUP = "Purchase Accounts"
VALUATION_ONLY = "Valuation"
VALUATION_AND_TOTAL = "Valuation and Total"


class PurchaseInvoiceAdapter(documents.DocumentAdapter):
	"""Works in a background job and stays quiet: submit must not wait on master pushes."""

	doctype = DOCTYPE
	voucher_type_name = VOUCHER_TYPE
	payload_key = "purchase_invoice"

	def rule_document(self, doc) -> str:
		return DEBIT_NOTE if cint(doc.get("is_return")) else DOCTYPE

	def standard_voucher_type(self, doc) -> str:
		return DEBIT_NOTE if cint(doc.get("is_return")) else VOUCHER_TYPE

	def not_ready(self, doc, manual: bool) -> dict | None:
		if doc.docstatus == 1:
			return None
		# Cancelled (or never submitted) before the queued job ran -- nothing to post.
		if manual:
			frappe.throw(_("Submit the Purchase Invoice before syncing to Tally."))
		return {"ok": True, "skipped": True, "message": "Not submitted"}

	def build(self, doc, settings) -> documents.Built:
		payload = build_purchase_invoice_payload(doc, settings)
		payload = {**payload, "voucher_type": self.voucher_type(settings, doc)}
		payload = documents.apply_numbering(
			payload,
			self.rule_row(settings, doc),
			name=doc.name,
			posting_date=doc.posting_date,
			bill_no=doc.get("bill_no") or "",
			bill_date=doc.get("bill_date"),
		)
		return documents.Built(payload, purchase_voucher_from_payload(payload))


# hooks.py points here. Kept as names so hooks.py stays untouched, and so a job queued by the
# previous version (run_sync_job, run_cancel_job with name only) still runs during a deploy.
on_insert = documents.on_insert
on_submit = documents.on_submit
on_cancel = documents.on_cancel


def run_sync_job(name: str):
	documents.run_sync_job(DOCTYPE, name)


def run_cancel_job(name: str):
	documents.run_cancel_job(DOCTYPE, name)


def sync_purchase_invoice(name: str, trigger: str = "manual") -> dict:
	return documents.sync_document(DOCTYPE, name, trigger=trigger)


def cancel_purchase_invoice(name: str, trigger: str = "cancel") -> dict:
	return documents.cancel_document(DOCTYPE, name, trigger=trigger)


def purchase_voucher_from_payload(payload: dict) -> TallyVoucher:
	"""The voucher a stored Purchase Invoice payload describes (B1.2). The payload stays the persisted record."""
	return purchase_voucher(
		date=payload["date"],
		party_ledger=payload["party_ledger"],
		party_amount=payload["party_amount"],
		bill_ref=payload["bill_ref"],
		narration=payload["narration"],
		remote_id=payload["remote_id"],
		# A Sync Rule's Reference No. replaces the supplier bill number the payload always carries.
		supplier_invoice_no=payload["reference"]
		if "reference" in payload
		else payload["supplier_invoice_no"],
		supplier_invoice_date=payload["reference_date"]
		if "reference" in payload
		else payload["supplier_invoice_date"],
		inventory_lines=payload["inventory_lines"],
		ledger_lines=payload["ledger_lines"],
		voucher_type=payload.get("voucher_type") or VOUCHER_TYPE,
		bill_type=payload.get("bill_type") or NEW_REF,
		outward=bool(payload.get("is_return")),
		voucher_number=payload.get("voucher_number") or "",
		gst=payload.get("gst_header") or None,
		currency=payload.get("currency") or "",
		party_foreign_amount=payload.get("party_foreign_amount") or 0.0,
		# A payload queued before the base currency was resolved keeps the old "₹".
		**({"base_currency": payload["base_currency"]} if payload.get("base_currency") else {}),
	)


def build_purchase_invoice_payload(pi, settings) -> dict:
	"""
	Everything the Purchase voucher needs, resolved from ERPNext. Raises MappingError on any gap.

	Side effect: queues any Supplier / UOM / Item Group / Item not yet in Tally, and lists
	their Sync Logs in depends_on_logs so the voucher waits for them.
	"""
	from tally_connector.tally_connector.sync.mapping import (
		assert_gst_ledgers,
		resolve_godown,
		resolve_mapped_ledgers,
		resolve_tax_lines,
		tally_base_currency,
		tally_currency,
	)
	from tally_connector.tally_connector.sync.masters import resolve_party_ledger_name
	from tally_connector.tally_connector.sync.payment_entry import assert_company_mapped
	from tally_connector.tally_connector.sync.sales_invoice import _is_gst_ledger, _split_foreign
	from tally_connector.tally_connector.sync.stock_masters import resolve_stock_item

	_validate_supported(pi)
	assert_company_mapped(pi.company, settings)
	tally_company = settings.tally_company
	is_return = cint(pi.get("is_return"))

	stock_rows, ledger_rows = [], []
	for row in pi.items:
		if cint(frappe.get_cached_value("Item", row.item_code, "is_stock_item")):
			stock_rows.append(row)
		else:
			ledger_rows.append(row)
	if is_return and stock_rows and not cint(pi.update_stock):
		# The stock went back on a Purchase Return, which is not sent to Tally .
		raise MappingError(
			_(
				"Debit Notes with stock items are synced only with Update Stock on. "
				"A return made through a Purchase Return is not supported yet."
			)
		)

	stock_values = _stock_ledger_values(pi)
	taxes = [
		t
		for t in pi.get("taxes") or []
		if (stock_values is not None or t.category != VALUATION_ONLY)
		and flt(t.base_tax_amount_after_discount_amount)
	]

	# Account legs first: local, side-effect free. Master queueing only once the voucher is postable.
	account_refs = {("Account", row.expense_account) for row in pi.items}
	missing_account = [r.idx for r in pi.items if not r.expense_account]
	if missing_account:
		raise MappingError(_("Expense Account is missing on item row(s) {0}.").format(missing_account))
	ledgers = resolve_mapped_ledgers(sorted(account_refs), tally_company=tally_company)
	_assert_purchase_ledgers(
		{row.expense_account: ledgers[("Account", row.expense_account)] for row in stock_rows},
		tally_company,
		(settings.get("tally_purchase_parent") or "").strip() or PURCHASE_GROUP,
	)
	# A tax row may split into rate-wise ledgers; each part is checked like a whole row was.
	tax_lines = resolve_tax_lines(pi, taxes, tally_company)
	assert_gst_ledgers(
		[
			(t.get("gst_tax_type"), t.account_head, ledger)
			for t, parts in zip(taxes, tax_lines, strict=True)
			for ledger, _part in parts
		],
		tally_company,
	)

	# A foreign currency invoice, as on the sales side: lines and other charges carry
	# their amount in the invoice's currency, GST and round-off stay in rupees, the supplier is owed the
	# invoice in its currency without GST. A stock line's rupees may include valuation charges (freight,
	# customs), so its foreign amount is its rupees at the invoice's rate, keeping both at one rate.
	company_currency = frappe.get_cached_value("Company", pi.company, "default_currency")
	invoice_currency = getattr(pi, "currency", None) or company_currency
	foreign = bool(invoice_currency) and invoice_currency != company_currency
	currency = tally_currency(invoice_currency, tally_company) if foreign else ""
	base_currency = tally_base_currency(pi.company, tally_company) if foreign else ""
	rate = flt(getattr(pi, "conversion_rate", None)) or 1.0

	inventory_lines = []
	for row in stock_rows:
		item_name, unit = resolve_stock_item(row.item_code)
		if not unit:
			raise MappingError(_("Set Stock UOM on Item {0} before syncing to Tally.").format(row.item_code))
		# A return has quantity and amount negative: Tally takes the quantity as it is and the sign
		# from the amount (credit: stock out).
		qty = abs(flt(row.stock_qty))
		amount = (
			flt(row.base_net_amount, 2) if stock_values is None else _stock_line_amount(row, stock_values)
		)
		if not qty:
			raise MappingError(_("Row {0}: quantity is zero.").format(row.idx))
		line = {
			"item_code": row.item_code,
			"item_name": item_name,
			"qty": qty,
			"unit": unit,
			"rate": amount / flt(row.stock_qty),
			"amount": amount,
			"ledger": ledgers[("Account", row.expense_account)],
		}
		# Only when set: a voucher with neither keeps the payload and the XML it always had.
		godown = resolve_godown(row.get("warehouse"), tally_company)
		if godown:
			line["godown"] = godown
		if foreign:
			line["foreign_amount"] = flt(row.net_amount, 2) if stock_values is None else flt(amount / rate, 2)
		_assert_within_accepted(row, pi)
		batches = _row_batches(row, pi, qty, amount)
		if batches and foreign:
			_split_foreign(batches, line["foreign_amount"], amount)
		if batches:
			line["batches"] = batches
		inventory_lines.append(line)

	ledger_totals: dict[str, float] = {}
	ledger_foreign: dict[str, float] = {}

	def add_foreign(ledger, value):
		ledger_foreign[ledger] = ledger_foreign.get(ledger, 0.0) + value

	for row in ledger_rows:
		ledger = ledgers[("Account", row.expense_account)]
		ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) + flt(row.base_net_amount, 2)
		if foreign:
			add_foreign(ledger, flt(row.net_amount, 2))
	for t, parts in zip(taxes, tax_lines, strict=True):
		sign = -1 if t.add_deduct_tax == "Deduct" else 1
		base_total = flt(t.base_tax_amount_after_discount_amount, 2)
		for ledger, part in parts:
			signed = sign * part
			in_currency = (
				foreign
				and base_total
				and not (t.get("gst_tax_type") or _is_gst_ledger(ledger, tally_company))
			)
			signed_foreign = (
				sign * flt(t.tax_amount_after_discount_amount) * part / base_total if in_currency else 0.0
			)
			if t.category != VALUATION_ONLY:
				ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) + signed
				add_foreign(ledger, signed_foreign)
			# The stock line already carries this tax, so credit it back, as ERPNext's GL does.
			if stock_values is not None and t.category in (VALUATION_ONLY, VALUATION_AND_TOTAL):
				ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) - signed
				add_foreign(ledger, -signed_foreign)

	party_amount = flt(pi.base_rounded_total or pi.base_grand_total, 2)
	if is_return and party_amount >= 0:
		raise MappingError(_("A Debit Note's Grand Total must be below zero."))
	if not is_return and party_amount <= 0:
		raise MappingError(_("Grand Total must be greater than zero."))

	# Whatever does not reconcile (rounding adjustment, per-line rounding) goes to the round-off ledger.
	balance = flt(
		party_amount - sum(line["amount"] for line in inventory_lines) - sum(ledger_totals.values()), 2
	)
	if abs(balance) > MAX_ROUNDING_DIFF:
		raise MappingError(
			_("Voucher does not balance: items + taxes differ from the total by {0}.").format(balance)
		)
	if balance:
		round_off_account = frappe.get_cached_value("Company", pi.company, "round_off_account")
		if not round_off_account:
			raise MappingError(_("Set a Round Off Account on Company {0}.").format(pi.company))
		round_off = resolve_mapped_ledgers([("Account", round_off_account)], tally_company=tally_company)
		ledger = round_off[("Account", round_off_account)]
		ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) + balance

	ledger_lines = []
	for ledger, amount in ledger_totals.items():
		if not flt(amount, 2):
			continue
		line = {"ledger": ledger, "amount": flt(amount, 2)}
		if flt(ledger_foreign.get(ledger), 2):
			line["foreign_amount"] = flt(ledger_foreign[ledger], 2)
		ledger_lines.append(line)
	party_foreign = 0.0
	if foreign:
		party_foreign = flt(
			sum(line.get("foreign_amount", 0.0) for line in inventory_lines)
			+ sum(line.get("foreign_amount", 0.0) for line in ledger_lines),
			2,
		)
		if not party_foreign:
			raise MappingError(
				_("A {0} invoice must have an amount in {0} to send to Tally.").format(invoice_currency)
			)

	party_ledger = resolve_party_ledger_name("Supplier", pi.supplier)
	bill_ref, bill_type, original_logs = bill_ref_for(pi), NEW_REF, []
	if is_return and cint(pi.get("update_outstanding_for_self")):
		# ERPNext keeps this Debit Note as its own bill and leaves the invoice's outstanding alone. It copies
		# the supplier's bill number from the invoice, so its own name is the bill, not that number.
		bill_ref = pi.name[:100]
	elif is_return and pi.get("return_against"):
		bill_ref, original_logs = _original_bill(pi.return_against)
		bill_type = AGAINST_REF
	depends_on_logs = original_logs + _queue_missing_masters(
		pi.supplier, [row.item_code for row in stock_rows]
	)

	remote_id = voucher_remote_id(DOCTYPE, pi.name, tally_company)
	remarks = (pi.remarks or "").strip()
	narration = pi.name if not remarks or remarks == "No Remarks" else f"{pi.name}: {remarks}"
	narration = narration_with_remote_id(narration, remote_id)

	payload = {
		"company": tally_company,
		"purchase_invoice": pi.name,
		"date": str(pi.posting_date),
		"party_ledger": party_ledger,
		"party_amount": party_amount,
		"bill_ref": bill_ref,
		"supplier_invoice_no": (pi.bill_no or "").strip(),
		"supplier_invoice_date": str(pi.bill_date) if pi.bill_date else "",
		"narration": narration,
		"remote_id": remote_id,
		"inventory_lines": inventory_lines,
		"ledger_lines": ledger_lines,
		"depends_on_logs": depends_on_logs,
	}
	if is_return:
		# Only on a return, so a Purchase keeps the payload it always had.
		# A Debit Note voucher type may number by hand (NUMBERINGSTYLE Manual, seen on a client's Tally), and Tally
		# then refuses a voucher with no number (EXCEPTIONS 1, no reason). Under automatic numbering it ignores it.
		payload.update(is_return=1, bill_type=bill_type, voucher_number=pi.name)
	if foreign:
		payload.update(
			currency=currency,
			base_currency=base_currency,
			party_foreign_amount=party_foreign,
			conversion_rate=rate,
		)
	gst = party_gst_header(
		pi,
		party_ledger=party_ledger,
		tally_company=tally_company,
		gstin_field="supplier_gstin",
		address_field="supplier_address",
	)
	if gst:
		# Only when there is one, so a voucher without it keeps the payload it always had.
		payload["gst_header"] = gst
	return payload


def bill_ref_for(pi) -> str:
	"""Tally bill-wise reference for this invoice. Inbound payments are matched back on this."""
	return ((pi.bill_no or "").strip() or pi.name)[:100]


def _stock_ledger_values(pi) -> dict[tuple[str, str], float] | None:
	"""
	Stock value by (row, warehouse) when this voucher itself moved stock with accounts,
	else None and lines use the row amount: a PR-based PI has no entries of its own, and without
	perpetual inventory ERPNext books no valuation tax in GL, so that is what ties.
	"""
	if (
		not cint(pi.update_stock)
		or not cint(frappe.get_cached_value("Company", pi.company, "enable_perpetual_inventory"))
		or pi.get("is_opening") == "Yes"
		or cint(pi.get("is_internal_supplier"))
	):
		return None
	values: dict[tuple[str, str], float] = {}
	for entry in frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": DOCTYPE, "voucher_no": pi.name, "is_cancelled": 0},
		fields=["voucher_detail_no", "warehouse", "stock_value_difference"],
	):
		key = (entry.voucher_detail_no, entry.warehouse)
		values[key] = values.get(key, 0.0) + flt(entry.stock_value_difference)
	return values


def _stock_line_amount(row, stock_values: dict[tuple[str, str], float]) -> float:
	"""The row's value in the Stock Ledger. A Landed Cost Voucher added later is left for its own voucher (Phase H)."""
	# Keyed by warehouse because rejected quantity moves on the same row into the rejected warehouse.
	value = stock_values.get((row.name, row.warehouse))
	if value is None:
		raise MappingError(_("Row {0}: {1} has no Stock Ledger Entry yet.").format(row.idx, row.item_code))
	return flt(value - flt(row.get("landed_cost_voucher_amount")), 2)


def _assert_within_accepted(row, pi) -> None:
	"""
	Bills on a receipt row must stay within its accepted quantity. ERPNext bills rejected quantity
	by default, and Tally would then hold stock that ERPNext keeps in the rejected warehouse, in the
	accepted godown, with no error. Counts every submitted bill on the row, this one included.
	"""
	if cint(pi.update_stock) or not row.get("pr_detail"):
		return
	accepted = flt(frappe.db.get_value("Purchase Receipt Item", row.pr_detail, "stock_qty"))
	bills = frappe.get_all(
		"Purchase Invoice Item", filters={"pr_detail": row.pr_detail, "docstatus": 1}, fields=["stock_qty"]
	)
	billed = sum(flt(bill.stock_qty) for bill in bills)
	if billed - accepted > 0.001:
		raise MappingError(
			_(
				"Row {0}: {1} is billed for {2} in all, but the Purchase Receipt accepted {3}. "
				"Rejected quantity cannot go to Tally as stock: bill only the accepted quantity "
				"(Buying Settings: Bill for Rejected Quantity in Purchase Invoice)."
			).format(row.idx, row.item_code, billed, accepted)
		)


def _original_bill(original: str) -> tuple[str, list[str]]:
	"""
	(the bill name Tally holds for the invoice a Debit Note returns against, Sync Logs to wait for).

	The name comes from what was sent, not recomputed, so the Agst Ref meets the bill Tally has.
	A return against an invoice Tally never got is refused: its Agst Ref would open a new bill.
	"""
	log = find_log(DOCTYPE, original)
	if not log:
		raise MappingError(
			_(
				"Purchase Invoice {0} is not in Tally. Sync it first: this Debit Note goes against its bill."
			).format(original)
		)
	status, stored = frappe.db.get_value("Tally Sync Log", log, ["status", "payload"])
	bill_ref = (frappe.parse_json(stored or "{}") or {}).get("bill_ref") or bill_ref_for(
		frappe.get_doc(DOCTYPE, original)
	)
	return bill_ref, [] if status == "Synced" else [log]


def _row_batches(row, pi, qty: float, amount: float) -> list[dict]:
	"""
	The batches of a stock row, for an item kept in batches. [] for any other item.

	Refuses rather than sends a line with no batch: Tally would accept it and file the stock
	under Primary Batch with no error (verified on TallyPrime).
	"""
	if not cint(frappe.get_cached_value("Item", row.item_code, "has_batch_no")):
		return []
	if cint(pi.update_stock):
		bundle, batch_no = row.get("serial_and_batch_bundle"), row.get("batch_no")
	elif row.get("pr_detail"):
		# The stock came in on the Purchase Receipt, so the batches are recorded there.
		bundle, batch_no = frappe.db.get_value(
			"Purchase Receipt Item", row.pr_detail, ["serial_and_batch_bundle", "batch_no"]
		) or (None, None)
	else:
		bundle, batch_no = None, None

	quantities: dict[str, float] = {}
	if bundle:
		for entry in frappe.get_all(
			"Serial and Batch Entry", filters={"parent": bundle}, fields=["batch_no", "qty"]
		):
			if not entry.batch_no:
				raise MappingError(
					_("Row {0}: {1} has a serial number with no batch.").format(row.idx, row.item_code)
				)
			quantities[entry.batch_no] = quantities.get(entry.batch_no, 0.0) + abs(flt(entry.qty))
	elif batch_no:
		quantities[batch_no] = qty
	if not quantities:
		raise MappingError(
			_("Row {0}: {1} is kept in batches but no batch was found for this row.").format(
				row.idx, row.item_code
			)
		)
	received = sum(quantities.values())
	if not cint(pi.update_stock) and len(quantities) == 1 and qty < received:
		# Part of a receipt with one batch: that batch is the only one this can be.
		quantities = dict.fromkeys(quantities, qty)
	elif abs(received - qty) > 0.001:
		raise MappingError(
			_(
				"Row {0}: {1} batches add up to {2}, the row has {3}. "
				"A row cannot be split by batch when it bills part of a multi-batch receipt."
			).format(row.idx, row.item_code, received, qty)
		)

	batches, left = [], amount
	for position, (batch, batch_qty) in enumerate(quantities.items(), start=1):
		# The last batch takes what rounding left over, so the allocations add up to the line.
		batch_amount = left if position == len(quantities) else flt(amount * batch_qty / qty, 2)
		left = flt(left - batch_amount, 2)
		mfg_date, expiry_date = frappe.db.get_value(
			"Batch", batch, ["manufacturing_date", "expiry_date"]
		) or (None, None)
		batches.append(
			{
				"batch": batch,
				"qty": batch_qty,
				"amount": batch_amount,
				"mfg_date": str(mfg_date) if mfg_date else "",
				"expiry_date": str(expiry_date) if expiry_date else "",
			}
		)
	return batches


def _assert_purchase_ledgers(
	account_to_ledger: dict[str, str], tally_company: str, purchase_group: str = PURCHASE_GROUP
):
	"""
	Tally keeps a stock line only if its accounting ledger is a purchase ledger. Any other
	ledger (e.g. Cash) makes Tally drop the line silently and still report CREATED=1,
	leaving an unbalanced voucher -- so refuse before posting.
	"""
	from tally_connector.tally_connector.sync.mapping import ledger_group_chain

	for account, ledger in account_to_ledger.items():
		chain = ledger_group_chain(tally_company, ledger)
		if chain is None:
			raise MappingError(
				_(
					"Tally ledger '{0}' (mapped from {1}) is not in the ledger mirror. "
					"Run Discover Ledgers in Tally Settings."
				).format(ledger, account)
			)
		if purchase_group not in chain:
			raise MappingError(
				_(
					"Stock items need a purchase ledger: {0} is mapped to Tally ledger '{1}' (under {2}). "
					"Map it to a ledger under {3} instead."
				).format(account, ledger, chain[0] if chain else "?", purchase_group)
			)


def _validate_supported(pi):
	if pi.docstatus != 1:
		raise MappingError(_("Submit the Purchase Invoice before syncing to Tally."))
	if cint(pi.is_paid):
		raise MappingError(_("Paid Purchase Invoices (Is Paid checked) are not synced to Tally yet."))
	# A foreign currency invoice is sent in its currency (tally_currency refuses an unknown one).


def queue_missing_masters(party: str, item_codes: list[str], party_doctype: str = "Supplier") -> list[str]:
	"""
	Queue every master this voucher needs that is not yet Synced; return their Sync Logs in push order.
	Shared with the Sales Invoice adapter, whose party is a Customer.
	"""
	from tally_connector.tally_connector.sync.masters import sync_party_ledger
	from tally_connector.tally_connector.sync.stock_masters import sync_item

	deps: list[str] = []

	def need(doctype, name, sync_fn, even_if_synced=False):
		if not name or (already_synced(doctype, name) and not even_if_synced):
			return
		result = sync_fn(name, trigger="auto")
		if not result.get("ok"):
			raise MappingError(
				_("Could not queue {0} {1} for Tally sync: {2}").format(
					doctype, name, result.get("error") or _("unknown error")
				)
			)
		if result.get("status") == "Pending" and result.get("log_name") and result["log_name"] not in deps:
			deps.append(result["log_name"])

	need(party_doctype, party, lambda name, trigger: sync_party_ledger(party_doctype, name, trigger=trigger))
	for item_code in dict.fromkeys(item_codes):
		# The Item's own push brings its UOM and Item Group, and only when Tally does not hold
		# the item already: an item linked to Tally's needs neither.
		if cint(frappe.get_cached_value("Item", item_code, "has_batch_no")):
			_assert_linked_item_keeps_batches(item_code)
			# A batch item the connector made may not have the flags yet; sync_item is a no-op if it has.
			need("Item", item_code, sync_item, even_if_synced=True)
		else:
			need("Item", item_code, sync_item)
	return deps


# The name tests and older callers know.
_queue_missing_masters = queue_missing_masters


def _assert_linked_item_keeps_batches(item_code: str) -> None:
	"""A linked stock item is Tally's and is never altered, so its batch flag is checked, not set."""
	from tally_connector.tally_connector.sync import master_links

	log_name = find_log("Item", item_code)
	link = master_links.link_of(frappe.get_doc("Tally Sync Log", log_name)) if log_name else {}
	if link and not cint(link.get("tally_is_batchwise")):
		raise MappingError(
			_(
				"Item {0} has batches in ERPNext, but Tally stock item '{1}' does not maintain batches. "
				"Turn on Maintain in Batches for it in Tally, then sync the Item again."
			).format(item_code, link.get("tally_name") or item_code)
		)
