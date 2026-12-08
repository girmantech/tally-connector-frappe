# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Push submitted Sales Invoices to Tally as Sales vouchers (invoice mode), and their
returns as Credit Notes: stock back into the godown, against the original bill.

The mirror of purchase_invoice.py. What differs, and why:
* A stock line carries the selling value (the row's net amount), not the Stock Ledger value:
  Tally values the stock going out itself, as ERPNext does for its own cost of goods sold.
* The bill is the invoice's own name, and it is also sent as the voucher number. Tally keeps
  that number only if the voucher type's numbering allows it (live: with automatic numbering
  it assigns its own; the read-back does not compare numbers).
* A batch must already be in Tally. Tally accepts a sale from a batch it has never seen and
  silently opens it (live, S3). Tally gives no way to read a batch by name (live, E2), so the
  connector only sends a batch that it has itself carried into this Tally company before.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt

from tally_connector.tally_connector.sync import documents
from tally_connector.tally_connector.sync.gst_header import party_gst_header
from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	find_log,
	narration_with_remote_id,
	voucher_remote_id,
)
from tally_connector.tally_connector.voucher_model import AGAINST_REF, NEW_REF, TallyVoucher
from tally_connector.tally_connector.xml_builder import sales_voucher

DOCTYPE = "Sales Invoice"
VOUCHER_TYPE = "Sales"
CREDIT_NOTE = "Credit Note"  # both the Sync Rule document and Tally's voucher type
MAX_ROUNDING_DIFF = 1.0
SALES_GROUP = "Sales Accounts"


class SalesInvoiceAdapter(documents.DocumentAdapter):
	"""Works in a background job and stays quiet: submit must not wait on master pushes."""

	doctype = DOCTYPE
	voucher_type_name = VOUCHER_TYPE
	payload_key = "sales_invoice"

	def rule_document(self, doc) -> str:
		return CREDIT_NOTE if cint(doc.get("is_return")) else DOCTYPE

	def standard_voucher_type(self, doc) -> str:
		return CREDIT_NOTE if cint(doc.get("is_return")) else VOUCHER_TYPE

	def not_ready(self, doc, manual: bool) -> dict | None:
		if doc.docstatus == 1:
			return None
		if manual:
			frappe.throw(_("Submit the Sales Invoice before syncing to Tally."))
		return {"ok": True, "skipped": True, "message": "Not submitted"}

	def build(self, doc, settings) -> documents.Built:
		payload = build_sales_invoice_payload(doc, settings)
		payload = {**payload, "voucher_type": self.voucher_type(settings, doc)}
		payload = documents.apply_numbering(
			payload, self.rule_row(settings, doc), name=doc.name, posting_date=doc.posting_date
		)
		return documents.Built(payload, sales_voucher_from_payload(payload))


on_insert = documents.on_insert
on_submit = documents.on_submit
on_cancel = documents.on_cancel


def run_sync_job(name: str):
	documents.run_sync_job(DOCTYPE, name)


def run_cancel_job(name: str):
	documents.run_cancel_job(DOCTYPE, name)


def sync_sales_invoice(name: str, trigger: str = "manual") -> dict:
	return documents.sync_document(DOCTYPE, name, trigger=trigger)


def cancel_sales_invoice(name: str, trigger: str = "cancel") -> dict:
	return documents.cancel_document(DOCTYPE, name, trigger=trigger)


def sales_voucher_from_payload(payload: dict) -> TallyVoucher:
	"""The voucher a stored Sales Invoice payload describes. The payload stays the persisted record."""
	return sales_voucher(
		date=payload["date"],
		party_ledger=payload["party_ledger"],
		party_amount=payload["party_amount"],
		bill_ref=payload["bill_ref"],
		narration=payload["narration"],
		remote_id=payload["remote_id"],
		voucher_number=payload.get("voucher_number") or "",
		reference=payload.get("reference") or "",
		reference_date=payload.get("reference_date") or "",
		gst=payload.get("gst_header") or None,
		inventory_lines=payload["inventory_lines"],
		ledger_lines=payload["ledger_lines"],
		voucher_type=payload.get("voucher_type") or VOUCHER_TYPE,
		bill_type=payload.get("bill_type") or NEW_REF,
		is_return=bool(payload.get("is_return")),
		currency=payload.get("currency") or "",
		party_foreign_amount=payload.get("party_foreign_amount") or 0.0,
		# A payload queued before the base currency was resolved keeps the old "₹".
		**({"base_currency": payload["base_currency"]} if payload.get("base_currency") else {}),
	)


def build_sales_invoice_payload(si, settings) -> dict:
	"""
	Everything the Sales voucher needs, resolved from ERPNext. Raises MappingError on any gap.

	Side effect: queues the Customer and any Item not yet in Tally, and lists their Sync Logs in
	depends_on_logs so the voucher waits for them.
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
	from tally_connector.tally_connector.sync.purchase_invoice import queue_missing_masters
	from tally_connector.tally_connector.sync.stock_masters import resolve_stock_item

	_validate_supported(si)
	assert_company_mapped(si.company, settings)
	tally_company = settings.tally_company
	is_return = cint(si.get("is_return"))

	stock_rows, ledger_rows = [], []
	for row in si.items:
		if cint(frappe.get_cached_value("Item", row.item_code, "is_stock_item")):
			stock_rows.append(row)
		else:
			ledger_rows.append(row)
	if is_return and stock_rows and not cint(si.update_stock):
		# The stock came back on a Delivery Note return, which is not sent to Tally.
		raise MappingError(
			_(
				"Credit Notes with stock items are synced only with Update Stock on. "
				"A return made through a Delivery Note is not supported yet."
			)
		)

	taxes = [t for t in si.get("taxes") or [] if flt(t.base_tax_amount_after_discount_amount)]
	missing_account = [r.idx for r in si.items if not r.income_account]
	if missing_account:
		raise MappingError(_("Income Account is missing on item row(s) {0}.").format(missing_account))
	account_refs = {("Account", row.income_account) for row in si.items}
	ledgers = resolve_mapped_ledgers(sorted(account_refs), tally_company=tally_company)
	_assert_sales_ledgers(
		{row.income_account: ledgers[("Account", row.income_account)] for row in stock_rows},
		tally_company,
		(settings.get("tally_sales_parent") or "").strip() or SALES_GROUP,
	)
	# A tax row may split into rate-wise ledgers; each part is checked like a whole row was.
	tax_lines = resolve_tax_lines(si, taxes, tally_company)
	assert_gst_ledgers(
		[
			(t.get("gst_tax_type"), t.account_head, ledger)
			for t, parts in zip(taxes, tax_lines, strict=True)
			for ledger, _part in parts
		],
		tally_company,
	)

	# A foreign currency invoice: items and other charges carry their amount in it too; GST
	# and round-off stay in rupees, and the party owes the invoice in the currency without GST, as
	# a client's own export vouchers have it. The rupee amounts are ERPNext's base amounts throughout.
	company_currency = frappe.get_cached_value("Company", si.company, "default_currency")
	foreign = bool(si.currency) and si.currency != company_currency
	currency = tally_currency(si.currency, tally_company) if foreign else ""
	base_currency = tally_base_currency(si.company, tally_company) if foreign else ""

	inventory_lines = []
	for row in stock_rows:
		item_name, unit = resolve_stock_item(row.item_code)
		if not unit:
			raise MappingError(_("Set Stock UOM on Item {0} before syncing to Tally.").format(row.item_code))
		qty = abs(flt(row.stock_qty))
		if not qty:
			raise MappingError(_("Row {0}: quantity is zero.").format(row.idx))
		# The selling value, signed as ERPNext has it: negative on a return.
		amount = flt(row.base_net_amount, 2)
		line = {
			"item_code": row.item_code,
			"item_name": item_name,
			"qty": qty,
			"unit": unit,
			"rate": abs(amount) / qty,
			"amount": amount,
			"ledger": ledgers[("Account", row.income_account)],
		}
		godown = resolve_godown(row.get("warehouse"), tally_company)
		if godown:
			line["godown"] = godown
		if foreign:
			line["foreign_amount"] = flt(row.net_amount, 2)
		batches = _row_batches(row, si, qty, amount)
		if batches and foreign:
			_split_foreign(batches, line["foreign_amount"], amount)
		if batches:
			if not is_return:
				for batch in batches:
					_assert_batch_in_tally(item_name, batch["batch"], tally_company)
			line["batches"] = batches
		inventory_lines.append(line)

	ledger_totals: dict[str, float] = {}
	ledger_foreign: dict[str, float] = {}
	for row in ledger_rows:
		ledger = ledgers[("Account", row.income_account)]
		ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) + flt(row.base_net_amount, 2)
		if foreign:
			ledger_foreign[ledger] = ledger_foreign.get(ledger, 0.0) + flt(row.net_amount, 2)
	for t, parts in zip(taxes, tax_lines, strict=True):
		sign = -1 if t.get("add_deduct_tax") == "Deduct" else 1
		base_total = flt(t.base_tax_amount_after_discount_amount, 2)
		for ledger, part in parts:
			ledger_totals[ledger] = ledger_totals.get(ledger, 0.0) + sign * part
			if (
				foreign
				and base_total
				and not (t.get("gst_tax_type") or _is_gst_ledger(ledger, tally_company))
			):
				share = flt(t.tax_amount_after_discount_amount) * part / base_total
				ledger_foreign[ledger] = ledger_foreign.get(ledger, 0.0) + sign * share

	party_amount = flt(si.base_rounded_total or si.base_grand_total, 2)
	if is_return and party_amount >= 0:
		raise MappingError(_("A Credit Note's Grand Total must be below zero."))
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
		round_off_account = frappe.get_cached_value("Company", si.company, "round_off_account")
		if not round_off_account:
			raise MappingError(_("Set a Round Off Account on Company {0}.").format(si.company))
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
				_("A {0} invoice must have an amount in {0} to send to Tally.").format(si.currency)
			)

	party_ledger = resolve_party_ledger_name("Customer", si.customer)
	bill_ref, bill_type, original_logs = si.name[:100], NEW_REF, []
	# With Update Outstanding for Self, ERPNext keeps the Credit Note as its own bill and leaves the
	# invoice's outstanding alone, so Tally must too: a New Ref under the Credit Note's name.
	if is_return and si.get("return_against") and not cint(si.get("update_outstanding_for_self")):
		bill_ref, original_logs = _original_bill(si.return_against)
		bill_type = AGAINST_REF
	depends_on_logs = original_logs + queue_missing_masters(
		si.customer, [row.item_code for row in stock_rows], party_doctype="Customer"
	)

	remote_id = voucher_remote_id(DOCTYPE, si.name, tally_company)
	remarks = (si.remarks or "").strip()
	narration = si.name if not remarks or remarks == "No Remarks" else f"{si.name}: {remarks}"
	narration = narration_with_remote_id(narration, remote_id)

	payload = {
		"company": tally_company,
		"sales_invoice": si.name,
		"date": str(si.posting_date),
		"party_ledger": party_ledger,
		"party_amount": party_amount,
		"bill_ref": bill_ref,
		"voucher_number": si.name,
		"narration": narration,
		"remote_id": remote_id,
		"inventory_lines": inventory_lines,
		"ledger_lines": ledger_lines,
		"depends_on_logs": depends_on_logs,
	}
	if is_return:
		payload.update(is_return=1, bill_type=bill_type)
	if foreign:
		payload.update(
			currency=currency,
			base_currency=base_currency,
			party_foreign_amount=party_foreign,
			conversion_rate=flt(si.conversion_rate),
		)
	gst = party_gst_header(
		si,
		party_ledger=party_ledger,
		tally_company=tally_company,
		gstin_field="billing_address_gstin",
		address_field="customer_address",
	)
	if gst:
		# Only when there is one, so a voucher without it keeps the payload it always had.
		payload["gst_header"] = gst
	return payload


def _is_gst_ledger(ledger: str, tally_company: str) -> bool:
	"""
	A GST duty ledger in Tally (mirror Tax Type "GST"). GST on an export stays in rupees, as on a client's
	own vouchers; India Compliance's gst_tax_type is not always on the row (a company whose GST
	Settings do not list the account), so Tally's own word counts too (verified on TallyPrime).
	"""
	return (
		frappe.db.get_value(
			"Tally Ledger",
			{"tally_company": tally_company, "ledger_name": ledger, "is_present": 1},
			"tax_type",
		)
		or ""
	).upper() == "GST"


def _split_foreign(batches: list[dict], foreign: float, amount: float) -> None:
	"""Each batch's share of the line's foreign amount, in proportion to its rupees; the last takes the rounding."""
	allotted = 0.0
	for index, batch in enumerate(batches):
		if index == len(batches) - 1:
			batch["foreign_amount"] = flt(foreign - allotted, 2)
		else:
			batch["foreign_amount"] = flt(foreign * flt(batch["amount"]) / amount, 2) if amount else 0.0
			allotted += batch["foreign_amount"]


def _original_bill(original: str) -> tuple[str, list[str]]:
	"""
	(the bill name Tally holds for the invoice a Credit Note returns against, Sync Logs to wait for).
	A return against an invoice Tally never got is refused: its Agst Ref would open a new bill.
	"""
	log = find_log(DOCTYPE, original)
	if not log:
		raise MappingError(
			_(
				"Sales Invoice {0} is not in Tally. Sync it first: this Credit Note goes against its bill."
			).format(original)
		)
	status, stored = frappe.db.get_value("Tally Sync Log", log, ["status", "payload"])
	bill_ref = (frappe.parse_json(stored or "{}") or {}).get("bill_ref") or original[:100]
	return bill_ref, [] if status == "Synced" else [log]


def _row_batches(row, si, qty: float, amount: float) -> list[dict]:
	"""The batches of a stock row of a batch item; [] for any other item. Amounts keep the row's sign."""
	if not cint(frappe.get_cached_value("Item", row.item_code, "has_batch_no")):
		return []
	if cint(si.update_stock):
		bundle, batch_no = row.get("serial_and_batch_bundle"), row.get("batch_no")
	elif row.get("dn_detail"):
		# The stock left on the Delivery Note, so the batches are recorded there.
		bundle, batch_no = frappe.db.get_value(
			"Delivery Note Item", row.dn_detail, ["serial_and_batch_bundle", "batch_no"]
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
	if abs(sum(quantities.values()) - qty) > 0.001:
		raise MappingError(
			_("Row {0}: {1} batches add up to {2}, the row has {3}.").format(
				row.idx, row.item_code, sum(quantities.values()), qty
			)
		)

	batches, left = [], amount
	for position, (batch, batch_qty) in enumerate(quantities.items(), start=1):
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


def _assert_batch_in_tally(item_name: str, batch: str, tally_company: str) -> None:
	"""
	Only sell from a batch the connector has carried into this Tally company: a Synced inward
	voucher (Purchase, Credit Note) whose payload has this item and batch.
	"""
	carried = frappe.db.sql(
		"""
		select name from `tabTally Sync Log`
		where status = 'Synced' and direction = 'ERPNext to Tally' and tally_company = %(company)s
			and reference_doctype in ('Purchase Invoice', 'Sales Invoice')
			and payload like %(batch)s and payload like %(item)s
			and (reference_doctype = 'Purchase Invoice' or payload like '%%"is_return": 1%%')
		limit 1
		""",
		{
			"company": tally_company,
			"batch": _like(f'"batch": "{batch}"'),
			"item": _like(f'"item_name": "{item_name}"'),
		},
	)
	if not carried:
		raise MappingError(
			_(
				"Batch {0} of {1} was never sent to Tally by the connector, so Tally may not hold it. "
				"Tally would accept the sale and silently open a new batch. Sync the purchase that "
				"brought this batch in first."
			).format(batch, item_name)
		)


def _like(text: str) -> str:
	"""A LIKE pattern matching ``text`` anywhere, with its own % and _ taken literally."""
	return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _assert_sales_ledgers(
	account_to_ledger: dict[str, str], tally_company: str, sales_group: str = SALES_GROUP
):
	"""A stock line posts to a sales ledger, as a purchase line must post to a purchase ledger."""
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
		if sales_group not in chain:
			raise MappingError(
				_(
					"Stock items need a sales ledger: {0} is mapped to Tally ledger '{1}' (under {2}). "
					"Map it to a ledger under {3} instead."
				).format(account, ledger, chain[0] if chain else "?", sales_group)
			)


def _validate_supported(si):
	if si.docstatus != 1:
		raise MappingError(_("Submit the Sales Invoice before syncing to Tally."))
	if cint(si.get("is_pos")):
		raise MappingError(_("POS Sales Invoices (payment inside the invoice) are not synced to Tally yet."))
	if cint(si.get("is_internal_customer")):
		raise MappingError(_("Internal transfers (internal customer) are not synced to Tally yet."))
	if flt(si.get("write_off_amount")):
		raise MappingError(_("Sales Invoices with a Write Off Amount are not synced to Tally yet."))
	if flt(si.get("loyalty_amount")):
		raise MappingError(_("Sales Invoices that redeem loyalty points are not synced to Tally yet."))
	# A foreign currency invoice is sent in its currency (tally_currency refuses an unknown one).
