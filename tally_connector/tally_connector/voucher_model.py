# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
One plain description of a Tally voucher .

Until now every voucher type had its own hand-written XML builder, and the debit/credit sign
was decided separately in each. This module is the single in-memory shape; voucher_renderer.py
turns it into XML. No Frappe, no XML here, so it is easy to test and to reuse.

Amount convention for the whole model: **debit is positive, credit is negative**, the way an
accountant reads a ledger. Tally's XML is different (it writes a debit as a negative AMOUNT, and
in an invoice view it keeps ISDEEMEDPOSITIVE=Yes on a credit line and only flips the sign).
That translation lives in two functions below, tally_amount() and deemed_positive(), and nowhere
else.

Fields that Phase C/D/E/F/G will need (GST header, batch, tracking) are present as optional
fields so the model does not have to be reshaped later. The renderer refuses to write any of
them until the step that proves their XML on a real TallyPrime, instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

INVOICE_VIEW = "Invoice Voucher View"
ACCOUNTING_VIEW = "Accounting Voucher View"

NEW_REF = "New Ref"
AGAINST_REF = "Agst Ref"

# ISDEEMEDPOSITIVE of the party line in an invoice view, and of a stock line (and its accounting
# allocation) on the purchase side.
_PARTY_FLAG = "No"
STOCK_LINE_FLAG = "Yes"
# A voucher whose stock goes out (Debit Note, Sales) has every one of these the other way round:
# party Yes, stock line and every other line No (verified on TallyPrime).


@dataclass(frozen=True)
class BillAllocation:
	"""A bill-wise reference on a party line. ``amount`` follows the model convention (credit negative)."""

	name: str
	amount: float
	bill_type: str = NEW_REF


@dataclass(frozen=True)
class BatchAllocation:
	"""One batch of a stock line. ``amount`` is the debit (positive), like the line's."""

	batch: str
	qty: float
	amount: float
	mfg_date: str = ""
	expiry_date: str = ""


@dataclass(frozen=True)
class LedgerLine:
	"""One ledger leg. ``amount`` > 0 debits the ledger, < 0 credits it."""

	ledger: str
	amount: float
	is_party: bool = False
	bills: tuple[BillAllocation, ...] = ()


@dataclass(frozen=True)
class InventoryLine:
	"""A stock line and the ledger its value is posted to. ``amount`` is the debit (positive)."""

	item_name: str
	qty: float
	unit: str
	rate: float
	amount: float
	ledger: str
	godown: str = ""  # empty: the renderer uses the default godown
	batches: tuple[BatchAllocation, ...] = ()  # empty: Tally files the line under its Primary Batch


@dataclass(frozen=True)
class GstHeader:
	"""Voucher-level GST fields. Reserved: the renderer does not write it yet."""

	party_gstin: str = ""
	place_of_supply: str = ""
	company_gstin: str = ""


@dataclass(frozen=True)
class TallyVoucher:
	voucher_type: str
	date: str  # ISO, YYYY-MM-DD
	narration: str
	party_ledger: str
	view: str = INVOICE_VIEW
	ledger_lines: tuple[LedgerLine, ...] = field(default_factory=tuple)
	inventory_lines: tuple[InventoryLine, ...] = field(default_factory=tuple)
	remote_id: str = ""
	action: str = "Create"
	reference: str = ""  # the supplier's / customer's own document number
	reference_date: str = ""  # ISO
	gst: GstHeader | None = None
	outward: bool = False  # stock leaves the godown: Debit Note, Sales

	@property
	def is_invoice(self) -> bool:
		return self.view == INVOICE_VIEW

	@property
	def entry_mode(self) -> str:
		return "Item Invoice" if self.inventory_lines else "Accounting Invoice"


@dataclass(frozen=True)
class VoucherCancel:
	"""Cancel a voucher Tally already holds. Tally finds it by ``remote_id`` (verified on TallyPrime), not by master_id."""

	master_id: str
	voucher_type: str = "Payment"
	remote_id: str = ""


def tally_amount(debit: float, *, view: str = INVOICE_VIEW) -> str:
	"""
	The AMOUNT text Tally wants for a leg whose model amount is ``debit`` (debit positive).

	Tally writes a debit as a negative AMOUNT and a credit as a positive one. In an invoice view
	a zero is written "0.00", never "-0.00", as the purchase builder always did; the accounting
	view keeps the plain sign, as the payment builder always did.
	"""
	text = -float(debit)
	if view == INVOICE_VIEW:
		text = text or 0.0
	return f"{text:.2f}"


def stock_line_flag(*, outward: bool = False) -> str:
	"""ISDEEMEDPOSITIVE of a stock line and its accounting allocation, in an invoice view."""
	return "No" if outward else STOCK_LINE_FLAG


def deemed_positive(line: LedgerLine, *, view: str = INVOICE_VIEW, outward: bool = False) -> str:
	"""
	The ISDEEMEDPOSITIVE flag of a leg.

	Invoice view: Yes on every line except the party, whatever its side; only the AMOUNT sign
	says Dr/Cr (live: flipping the flag imports correctly but
	the screen then adds the line and a re-save in Tally rewrites it as a debit).
	An outward voucher (``outward``) is the mirror: Yes on the party, No on every other line.
	Accounting view: the flag follows the side, Yes for a debit and No for a credit.
	"""
	if view == INVOICE_VIEW:
		if outward:
			return "No" if not line.is_party else "Yes"
		return _PARTY_FLAG if line.is_party else "Yes"
	return "Yes" if line.amount > 0 else "No"
