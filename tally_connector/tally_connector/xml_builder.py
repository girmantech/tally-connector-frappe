# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Build Tally XML envelopes. Keep this independent of Frappe so payloads stay easy to test."""

from __future__ import annotations

import re
from xml.sax.saxutils import escape

from tally_connector.tally_connector.voucher_model import (
	ACCOUNTING_VIEW,
	BASE_CURRENCY,
	BatchAllocation,
	BillAllocation,
	GstHeader,
	InventoryLine,
	LedgerLine,
	TallyVoucher,
	VoucherCancel,
)


def xml_text(value) -> str:
	if value is None:
		return ""
	return escape(str(value), {'"': "&quot;", "'": "&apos;"})


def format_amount(amount: float) -> str:
	return f"{float(amount):.2f}"


def make_remote_id(company: str, reference_name: str, site_key: str = "") -> str:
	"""
	Stable Tally REMOTEID: one per ERPNext document.

	``site_key`` names the ERPNext site. Without it, two sites posting the same document
	name to one Tally company produce the same REMOTEID, and Tally silently overwrites the first
	site's voucher with the second's (seen three times in testing). Vouchers posted before the key
	keep the REMOTEID they were posted with (outbox.voucher_remote_id).

	Verified live: on import Tally matches a voucher
	by this value. A repeat ACTION="Create" with the same REMOTEID ALTERS the existing voucher
	(ALTERED=1, same LASTVCHID, ALTERID rises, no second voucher). A cancel is matched by it
	too. But Tally does not keep it for export: the exported REMOTEID attribute is the voucher's
	own GUID. So it can be used to post and cancel, never to look a voucher up.
	"""
	site = f"{site_key}-" if site_key else ""
	raw = f"ERPNEXT-{company or ''}-{site}{reference_name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT")[:100]


def make_ledger_remote_id(company: str, doctype: str, name: str) -> str:
	"""REMOTEID for party/ledger masters (Customer / Supplier)."""
	raw = f"ERPNEXT-LEDGER-{company or ''}-{doctype or ''}-{name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT-LEDGER")[:100]


def make_unit_remote_id(company: str, name: str) -> str:
	"""REMOTEID for UOM → Tally Unit masters."""
	raw = f"ERPNEXT-UNIT-{company or ''}-{name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT-UNIT")[:100]


def make_stock_group_remote_id(company: str, name: str) -> str:
	"""REMOTEID for Item Group → Tally Stock Group masters."""
	raw = f"ERPNEXT-SG-{company or ''}-{name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT-SG")[:100]


def make_stock_item_remote_id(company: str, name: str) -> str:
	"""REMOTEID for Item → Tally Stock Item masters."""
	raw = f"ERPNEXT-SI-{company or ''}-{name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT-SI")[:100]


def tally_stock_group_parent(parent_item_group: str, *, parent_is_root: bool = False) -> str:
	"""Tally top-level Stock Group uses empty PARENT. Never send account-group 'Primary' (G0)."""
	parent = (parent_item_group or "").strip()
	if not parent or parent_is_root:
		return ""
	return parent


def tally_unit_symbol(uom_name: str, override: str = "") -> str:
	"""Tally Unit NAME cannot contain spaces (U0: 'SPIKE Nos' → BAD UNIT NAME)."""
	raw = (override or uom_name or "").strip()
	return "".join(raw.split())


def tally_date(iso_date: str) -> str:
	"""Convert YYYY-MM-DD (or already YYYYMMDD) to Tally DATE format."""
	if not iso_date:
		raise ValueError("Date is required")
	digits = str(iso_date).replace("-", "")[:8]
	if len(digits) != 8 or not digits.isdigit():
		raise ValueError(f"Invalid date for Tally: {iso_date}")
	return digits


def build_current_company_xml(company: str = "") -> str:
	"""
	With no company: whatever is UI-focused in Tally right now (legacy probe shape).

	With a company: scope SVCURRENTCOMPANY to it, same as every real push does, so this
	checks "is this company loaded and reachable" rather than "is it the one someone has
	tabbed to" -- a site with several companies open can have any of them focused without
	that affecting whether pushes to a *specific* company succeed.
	"""
	company_xml = f"\n\t\t\t\t<SVCURRENTCOMPANY>{xml_text(company)}</SVCURRENTCOMPANY>" if company else ""
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>CompanyInfo</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>{company_xml}</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<OBJECT NAME="CurrentCompany">
						<LOCALFORMULA>CurrentCompany:##SVCURRENTCOMPANY</LOCALFORMULA>
					</OBJECT>
					<COLLECTION NAME="CompanyInfo">
						<OBJECTS>CurrentCompany</OBJECTS>
					</COLLECTION>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_payment_voucher_xml(
	*,
	company: str,
	date: str,
	party_ledger: str,
	cash_ledger: str,
	amount: float,
	narration: str,
	remote_id: str = "",
) -> str:
	"""Payment voucher matching the proven PoC XML (Dr party, Cr cash/bank)."""
	from tally_connector.tally_connector.voucher_renderer import render_import

	voucher = payment_voucher(
		date=date,
		party_ledger=party_ledger,
		cash_ledger=cash_ledger,
		amount=amount,
		narration=narration,
		remote_id=remote_id,
	)
	return render_import(voucher, company)


def payment_voucher(
	*,
	date: str,
	party_ledger: str,
	cash_ledger: str,
	amount: float,
	narration: str,
	remote_id: str = "",
	voucher_type: str = "Payment",
) -> TallyVoucher:
	"""The Payment voucher a Payment Entry payload describes: Dr party, Cr cash/bank."""
	return TallyVoucher(
		voucher_type=voucher_type,
		date=date,
		narration=narration,
		party_ledger=party_ledger,
		remote_id=remote_id,
		view=ACCOUNTING_VIEW,
		ledger_lines=(
			LedgerLine(party_ledger, amount, is_party=True),
			LedgerLine(cash_ledger, -amount),
		),
	)


def build_voucher_cancel_xml(
	*,
	company: str,
	master_id: str,
	remote_id: str = "",
	voucher_type: str = "Payment",
) -> str:
	"""
	Cancel a voucher Tally already holds.

	Tally finds the voucher by REMOTEID, not by MASTERID (verified on TallyPrime): with the REMOTEID the
	voucher was created with, ALTERED=1 and the same LASTVCHID. With a MASTERID only, or the
	voucher's GUID as REMOTEID, Tally answers "The date 0-0-0 is Out of Range!", and if a DATE
	or VOUCHERNUMBER is added it CREATES a new empty cancelled voucher. So always pass the
	REMOTEID the voucher was posted with; a voucher posted without one cannot be cancelled by
	import. MASTERID is kept in the message because the proven shape carries it.

	Cancelling rather than deleting is deliberate: Tally keeps the voucher with entries
	voided, which preserves the audit trail on both sides.

	Verified live for Payment vouchers (standalone tally_connector
	docs/PHASE_0A_IMPLEMENTATION.md item 5): Tally answers ALTERED=1 with the same LASTVCHID
	and ERRORS=0, and a repeat cancel is idempotent. Verified live for Purchase vouchers too
	(the response is the same, and the voucher shows Cancelled).
	"""
	from tally_connector.tally_connector.voucher_renderer import render_cancel

	return render_cancel(VoucherCancel(master_id, voucher_type, remote_id), company)


DEFAULT_GODOWN = "Main Location"


def format_quantity(qty: float) -> str:
	text = f"{float(qty):.3f}".rstrip("0").rstrip(".")
	return text or "0"


def format_rate(rate: float) -> str:
	text = f"{float(rate):.4f}".rstrip("0").rstrip(".")
	return text or "0"


def build_purchase_voucher_xml(
	*,
	company: str,
	date: str,
	party_ledger: str,
	party_amount: float,
	bill_ref: str,
	narration: str,
	remote_id: str = "",
	supplier_invoice_no: str = "",
	supplier_invoice_date: str = "",
	inventory_lines: list[dict] | None = None,
	ledger_lines: list[dict] | None = None,
	godown: str = DEFAULT_GODOWN,
) -> str:
	"""
	Purchase voucher in invoice mode.

	party_amount: total credited to the supplier (positive).
	inventory_lines: {item_name, qty, unit, rate, amount, ledger} -- amount positive (debit). Optional
	per line: godown, and batches [{batch, qty, amount, mfg_date, expiry_date}].
	ledger_lines: {ledger, amount} -- positive = debit (expense, input tax), negative = credit (TDS, round-down).
	The party gets a "New Ref" bill allocation named bill_ref, which inbound payments are matched against.

	Verified live: a stock line plus party with New Ref bill, mapped
	to a ledger under Purchase Accounts. Not yet verified live: non-stock ledger lines, GST tax
	lines, Deduct (TDS) lines and the round-off line.
	"""
	from tally_connector.tally_connector.voucher_renderer import render_import

	voucher = purchase_voucher(
		date=date,
		party_ledger=party_ledger,
		party_amount=party_amount,
		bill_ref=bill_ref,
		narration=narration,
		remote_id=remote_id,
		supplier_invoice_no=supplier_invoice_no,
		supplier_invoice_date=supplier_invoice_date,
		inventory_lines=inventory_lines,
		ledger_lines=ledger_lines,
		godown=godown,
	)
	return render_import(voucher, company)


def purchase_voucher(
	*,
	date: str,
	party_ledger: str,
	party_amount: float,
	bill_ref: str,
	narration: str,
	remote_id: str = "",
	supplier_invoice_no: str = "",
	supplier_invoice_date: str = "",
	inventory_lines: list[dict] | None = None,
	ledger_lines: list[dict] | None = None,
	godown: str = DEFAULT_GODOWN,
	voucher_type: str = "Purchase",
	bill_type: str = "New Ref",
	outward: bool = False,
	voucher_number: str = "",
	gst: dict | None = None,
	currency: str = "",
	party_foreign_amount: float = 0.0,
	base_currency: str = BASE_CURRENCY,
) -> TallyVoucher:
	"""
	The Purchase voucher described by a Purchase Invoice payload, as a TallyVoucher.

	A foreign currency invoice names Tally's currency; lines and the party may carry
	``foreign_amount`` with the same sign convention as their rupee amount.

	Amount conventions of the payload (party_amount positive = credited to the supplier; stock and
	ledger lines positive = debit) are turned into the model's single convention here: debit
	positive, credit negative. The party gets a ``bill_type`` bill named bill_ref.

	A Debit Note is the same payload with every amount negative, ``outward`` set and
	an "Agst Ref" to the original bill.
	"""
	godown = godown or DEFAULT_GODOWN
	return TallyVoucher(
		voucher_type=voucher_type,
		date=date,
		narration=narration,
		party_ledger=party_ledger,
		remote_id=remote_id,
		voucher_number=voucher_number,
		gst=GstHeader(**gst) if gst else None,
		reference=supplier_invoice_no,
		reference_date=supplier_invoice_date,
		inventory_lines=tuple(
			InventoryLine(
				item_name=line["item_name"],
				qty=line["qty"],
				unit=line["unit"],
				rate=line["rate"],
				amount=line["amount"],
				ledger=line["ledger"],
				godown=line.get("godown") or godown,
				batches=tuple(
					BatchAllocation(
						b["batch"],
						b["qty"],
						b["amount"],
						b.get("mfg_date") or "",
						b.get("expiry_date") or "",
						foreign_amount=b.get("foreign_amount") or 0.0,
					)
					for b in line.get("batches") or ()
				),
				foreign_amount=line.get("foreign_amount") or 0.0,
			)
			for line in (inventory_lines or [])
		),
		outward=outward,
		currency=currency,
		base_currency=base_currency,
		ledger_lines=(
			LedgerLine(
				party_ledger,
				-party_amount,
				is_party=True,
				bills=(
					BillAllocation(bill_ref, -party_amount, bill_type, foreign_amount=-party_foreign_amount),
				),
				foreign_amount=-party_foreign_amount,
			),
			*(
				LedgerLine(line["ledger"], line["amount"], foreign_amount=line.get("foreign_amount") or 0.0)
				for line in (ledger_lines or [])
			),
		),
	)


def sales_voucher(
	*,
	date: str,
	party_ledger: str,
	party_amount: float,
	bill_ref: str,
	narration: str,
	remote_id: str = "",
	voucher_number: str = "",
	inventory_lines: list[dict] | None = None,
	ledger_lines: list[dict] | None = None,
	godown: str = DEFAULT_GODOWN,
	voucher_type: str = "Sales",
	bill_type: str = "New Ref",
	is_return: bool = False,
	reference: str = "",
	reference_date: str = "",
	gst: dict | None = None,
	currency: str = "",
	party_foreign_amount: float = 0.0,
	base_currency: str = BASE_CURRENCY,
) -> TallyVoucher:
	"""
	The Sales voucher (or Credit Note) a Sales Invoice payload describes.

	A foreign currency invoice names Tally's currency in ``currency``; each line and the
	party may carry ``foreign_amount`` with the same sign as its rupee amount.

	The payload keeps ERPNext's signs: a sale is positive (party debited, income and tax credited),
	a return negative. The model wants debit positive, so the party keeps its sign and every other
	leg is negated. A Sales voucher sends stock out (``outward``), as a Debit Note does; a Credit
	Note brings it back, as a Purchase does (verified on TallyPrime).
	"""
	godown = godown or DEFAULT_GODOWN
	return TallyVoucher(
		voucher_type=voucher_type,
		date=date,
		narration=narration,
		party_ledger=party_ledger,
		remote_id=remote_id,
		voucher_number=voucher_number,
		gst=GstHeader(**gst) if gst else None,
		reference=reference,
		reference_date=reference_date,
		inventory_lines=tuple(
			InventoryLine(
				item_name=line["item_name"],
				qty=line["qty"],
				unit=line["unit"],
				rate=line["rate"],
				amount=-line["amount"],
				ledger=line["ledger"],
				godown=line.get("godown") or godown,
				batches=tuple(
					BatchAllocation(
						b["batch"],
						b["qty"],
						-b["amount"],
						b.get("mfg_date") or "",
						b.get("expiry_date") or "",
						foreign_amount=-(b.get("foreign_amount") or 0.0),
					)
					for b in line.get("batches") or ()
				),
				foreign_amount=-(line.get("foreign_amount") or 0.0),
			)
			for line in (inventory_lines or [])
		),
		outward=not is_return,
		currency=currency,
		base_currency=base_currency,
		ledger_lines=(
			LedgerLine(
				party_ledger,
				party_amount,
				is_party=True,
				bills=(
					BillAllocation(bill_ref, party_amount, bill_type, foreign_amount=party_foreign_amount),
				),
				foreign_amount=party_foreign_amount,
			),
			*(
				LedgerLine(
					line["ledger"], -line["amount"], foreign_amount=-(line.get("foreign_amount") or 0.0)
				)
				for line in (ledger_lines or [])
			),
		),
	)


LEDGER_FETCH_FIELDS = (
	"NAME",
	"PARENT",
	"GUID",
	"MASTERID",
	"ISBILLWISEON",
	"PARTYGSTIN",
	"GSTIN",
	"OPENINGBALANCE",
	"LANGUAGEALIAS",
	"TAXTYPE",
	"GSTDUTYHEAD",
	# A GST duty ledger's rate, and a party's GST registration. Verified on a client's Tally.
	"RATEOFTAXCALCULATION",
	"LEDSTATENAME",
	"GSTREGISTRATIONTYPE",
	"COUNTRYOFRESIDENCE",
)

GROUP_FETCH_FIELDS = (
	"NAME",
	"PARENT",
	"GUID",
	"MASTERID",
)


def build_collection_xml(
	*,
	company: str,
	collection_id: str,
	tally_type: str,
	fetch_fields: tuple[str, ...] | list[str],
) -> str:
	"""
	Export a Tally collection with an explicit FETCH list.

	Do not request NATIVEMETHOD=*. At 1–5k ledgers that is a multi-megabyte dump
	over the tunnel; FETCH asks only for the fields the mirror stores.
	"""
	company_xml = xml_text(company)
	id_xml = xml_text(collection_id)
	type_xml = xml_text(tally_type)
	fetch_xml = "\n\t\t\t\t\t\t".join(f"<FETCH>{xml_text(field)}</FETCH>" for field in fetch_fields)

	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>{id_xml}</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No" NAME="{id_xml}">
						<TYPE>{type_xml}</TYPE>
						{fetch_xml}
					</COLLECTION>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


# Tally's own test for a voucher type's class, so client-defined types ("Bank Payment", "Bank
# Receipt") come too. $$IsReceipt verified on a large client company.
VOUCHER_CLASS_TESTS = {"Payment": "$$IsPayment", "Receipt": "$$IsReceipt"}


def build_company_counters_xml() -> str:
	"""
	Every loaded company with its voucher alteration counter AltVchId. No SVCURRENTCOMPANY: it names
	no company, so it cannot hang Tally on a company that is not loaded. Read live 2026-12-07: answers at once;
	the counter rises by 1 on a voucher's create, alter and cancel and by 2 on a delete.
	"""
	return """<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ERPNextCompanyCounters</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="ERPNextCompanyCounters" ISINITIALIZE="Yes">
						<TYPE>Company</TYPE>
						<FETCH>Name</FETCH>
						<FETCH>AltVchId</FETCH>
					</COLLECTION>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_payment_vouchers_export_xml(
	company: str,
	from_date: str,
	to_date: str,
	voucher_class: str = "Payment",
	*,
	after_alter_id: int | None = None,
	master_ids: list[str] | None = None,
	ids_only: bool = False,
) -> str:
	"""
	Export Payment-class (or Receipt-class) vouchers, custom types included, dated from_date..to_date.

	Shape follows tally_erpnext's proven Custom Voucher Collection; filters use $$IsPayment so
	client-defined voucher types like "Bank Payment" are included.

	FETCH must name the internal method AllLedgerEntries -- not "ALLLEDGERENTRIES.LIST", which is
	only how Tally labels the list in its output. With the .LIST name Tally returns the ledger
	lines without their BILLALLOCATIONS NAME/BILLTYPE. Verified live (
	request shape in tally_connector/docs/method/TALLY_PULL_SPIKE.md).
	"""
	company_xml = xml_text(company)
	from_xml = xml_text(tally_date(from_date))
	to_xml = xml_text(tally_date(to_date))
	test = VOUCHER_CLASS_TESTS[voucher_class]
	# Only vouchers altered after the counter, or only these MASTERIDs; and only their ids.
	# Tally reads every voucher of the date range whatever the filter (a client, all years 11-13 s, one
	# year 2.8 s, even when nothing matches), so callers keep the range short.
	extra_filters, extra_formulae = "", ""
	if after_alter_id is not None:
		extra_filters += ", ERPNextAfterAlter"
		extra_formulae += f'\n\t\t\t\t\t<SYSTEM TYPE="Formulae" NAME="ERPNextAfterAlter">$AlterId &gt; {int(after_alter_id)}</SYSTEM>'
	if master_ids:
		ids = " OR ".join(f"$MasterId = {int(str(m).strip())}" for m in master_ids)
		extra_filters += ", ERPNextOnlyThese"
		extra_formulae += f'\n\t\t\t\t\t<SYSTEM TYPE="Formulae" NAME="ERPNextOnlyThese">{ids}</SYSTEM>'
	fetch = (
		"GUID",
		"MASTERID",
		"ALTERID",
		"VOUCHERTYPENAME",
		"VOUCHERNUMBER",
		"DATE",
		"ISCANCELLED",
		"ISOPTIONAL",
	)
	if not ids_only:
		fetch = (
			"GUID",
			"MASTERID",
			"ALTERID",
			"VOUCHERTYPENAME",
			"VOUCHERNUMBER",
			"DATE",
			"PARTYLEDGERNAME",
			"NARRATION",
			"ISCANCELLED",
			"ISOPTIONAL",
			"AllLedgerEntries",
		)
	fetch_xml = "\n".join(f"\t\t\t\t\t\t<FETCH>{f}</FETCH>" for f in fetch)
	# The Payment request keeps the exact shape it was verified with.
	collection = (
		"ERPNext Payment Vouchers" if voucher_class == "Payment" else f"ERPNext {voucher_class} Vouchers"
	)
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>{collection}</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				<SVFROMDATE TYPE="Date">{from_xml}</SVFROMDATE>
				<SVTODATE TYPE="Date">{to_xml}</SVTODATE>
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No" NAME="{collection}">
						<TYPE>Voucher</TYPE>
						<FILTERS>ERPNextIsPayment, ERPNextInDateRange{extra_filters}</FILTERS>
{fetch_xml}
					</COLLECTION>
					<SYSTEM TYPE="Formulae" NAME="ERPNextIsPayment">{test}:$VoucherTypeName</SYSTEM>
					<SYSTEM TYPE="Formulae" NAME="ERPNextInDateRange">$Date &gt;= ##SVFromDate AND $Date &lt;= ##SVToDate</SYSTEM>{extra_formulae}
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


# Voucher exports search only the dates they are given. Without SVFROMDATE/SVTODATE Tally searches
# its current period alone, and a voucher dated outside it comes back as an empty collection, as if it
# did not exist. This span covers any books.
WIDEST_FROM = "19900401"
WIDEST_TO = "20990331"


def _period_xml(from_date: str, to_date: str) -> str:
	return (
		f'<SVFROMDATE TYPE="Date">{from_date}</SVFROMDATE>\n'
		f'\t\t\t\t<SVTODATE TYPE="Date">{to_date}</SVTODATE>'
	)


def _tally_date_or_empty(value) -> str:
	try:
		return tally_date(str(value or "")) if value else ""
	except ValueError:
		return ""


def financial_year_of(value) -> tuple[str, str]:
	"""The Indian financial year (April to March) holding ``value``; the widest span when it is no date."""
	digits = _tally_date_or_empty(value)
	if not digits:
		return WIDEST_FROM, WIDEST_TO
	year = int(digits[:4]) if int(digits[4:6]) >= 4 else int(digits[:4]) - 1
	return f"{year}0401", f"{year + 1}0331"


def build_voucher_by_masterid_export_xml(
	company: str, master_id: str, from_date: str = "", to_date: str = ""
) -> str:
	"""
	Export the one voucher whose MASTERID is ``master_id`` (read-back after a push, A4.2), searching
	``from_date``..``to_date`` (YYYY-MM-DD or YYYYMMDD); the widest span when they are not given.
	A one-day span is the quick one (0.1 s on a large client company against 9 s for the widest).

	The shape is the one that was run live on TallyPrime 7.1 / POC Test Company on 2026-11-01
	for Purchase voucher 68 : a plain collection
	name, FETCH AllLedgerEntries (not ALLLEDGERENTRIES.LIST, see build_payment_vouchers_export_xml)
	and AllInventoryEntries, and a $MasterId filter. Keep the collection name free of spaces and
	hyphens: a first version with "ERPNext Voucher Read-back" was sent right before Tally stopped
	answering (cause not proven), so it was dropped. An id that does not exist returns an
	empty collection, not an error.
	"""
	company_xml = xml_text(company)
	master_xml = xml_text(str(master_id).strip())
	period = _period_xml(
		_tally_date_or_empty(from_date) or WIDEST_FROM, _tally_date_or_empty(to_date) or WIDEST_TO
	)
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ERPNextReadBack</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				{period}
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="ERPNextReadBack" ISINITIALIZE="Yes">
						<TYPE>Voucher</TYPE>
						<FILTERS>ERPNextRBF</FILTERS>
						<FETCH>MasterId</FETCH>
						<FETCH>Guid</FETCH>
						<FETCH>AlterId</FETCH>
						<FETCH>Date</FETCH>
						<FETCH>VoucherNumber</FETCH>
						<FETCH>VoucherTypeName</FETCH>
						<FETCH>PartyLedgerName</FETCH>
						<FETCH>Narration</FETCH>
						<FETCH>Reference</FETCH>
						<FETCH>IsCancelled</FETCH>
						<FETCH>AllLedgerEntries</FETCH>
						<FETCH>AllInventoryEntries</FETCH>
					</COLLECTION>
					<SYSTEM TYPE="Formulae" NAME="ERPNextRBF">$MasterId = {master_xml}</SYSTEM>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_vouchers_carrying_remote_id_xml(company: str, remote_id: str, voucher_date: str = "") -> str:
	"""
	Every voucher whose narration carries "[remote_id]" (cancelled ones too), searched in the financial
	year of ``voucher_date`` (the widest span without one). A voucher holding the id in another year is
	not seen: searching every year costs seconds per first post on a large company.

	Tally does not export a voucher's REMOTEID (the attribute comes back as its GUID), but every
	voucher the connector posts ends its narration with "[REMOTEID]". Verified live on TallyPrime 7.1
	/ POC Test Company on 2026-11-26: $Narration CONTAINS "[id]" finds the voucher, ignores case, and
	"[...-262]" does not match a narration ending "[...-2627]". No match returns an empty collection.
	"""
	company_xml = xml_text(company)
	needle = xml_text(f"[{remote_id}]".replace('"', ""))
	period = _period_xml(*financial_year_of(voucher_date))
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ERPNextRemoteIdLookup</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				{period}
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="ERPNextRemoteIdLookup" ISINITIALIZE="Yes">
						<TYPE>Voucher</TYPE>
						<FILTERS>ERPNextRIDF</FILTERS>
						<FETCH>MasterId</FETCH>
						<FETCH>VoucherTypeName</FETCH>
						<FETCH>VoucherNumber</FETCH>
						<FETCH>IsCancelled</FETCH>
					</COLLECTION>
					<SYSTEM TYPE="Formulae" NAME="ERPNextRIDF">$Narration CONTAINS "{needle}"</SYSTEM>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


# What each master lookup asks Tally for. Object export by name: verified live on
# TallyPrime 7.1 that the match ignores case and extra spaces, like Tally's own name check.
MASTER_LOOKUP_FETCH = {
	"Ledger": ("Name", "Parent", "GUID", "MasterId", "PartyGSTIN"),
	"Group": ("Name", "Parent"),
	"StockItem": ("Name", "Parent", "BaseUnits", "GUID", "MasterId", "IsBatchWiseOn"),
	"Unit": ("Name", "GUID", "MasterId"),
	"StockGroup": ("Name", "Parent", "GUID", "MasterId"),
}


def build_master_lookup_xml(company: str, tally_type: str, name: str) -> str:
	"""
	One master by name. Found: the object. Not found: a bare <ERRORMSG>Could not find ...</ERRORMSG>.

	An unknown company gives an empty object or the same "Could not find", so an absent answer
	means nothing until the company is known to be loaded (sync/master_links.py).
	"""
	fetch = MASTER_LOOKUP_FETCH[tally_type]
	fetch_xml = "".join(f"<FETCH>{xml_text(field)}</FETCH>" for field in fetch)
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Object</TYPE>
		<SUBTYPE>{xml_text(tally_type)}</SUBTYPE>
		<ID TYPE="Name">{xml_text(name)}</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVCURRENTCOMPANY>{xml_text(company)}</SVCURRENTCOMPANY>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
			</STATICVARIABLES>
			<FETCHLIST>{fetch_xml}</FETCHLIST>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_ledgers_by_gstin_xml(company: str, gstin: str) -> str:
	"""Ledgers carrying this GSTIN, whatever their name. Tally compares the text without case."""
	clean = re.sub(r"[^A-Za-z0-9]", "", gstin or "").upper()
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ERPNextGSTINLookup</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{xml_text(company)}</SVCURRENTCOMPANY>
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="ERPNextGSTINLookup" ISINITIALIZE="Yes">
						<TYPE>Ledger</TYPE>
						<FETCH>Name</FETCH>
						<FETCH>Parent</FETCH>
						<FETCH>PartyGSTIN</FETCH>
						<FILTERS>ERPNextGSTINFilter</FILTERS>
					</COLLECTION>
					<SYSTEM TYPE="Formulae" NAME="ERPNextGSTINFilter">$PartyGSTIN = "{clean}"</SYSTEM>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_ledgers_collection_xml(company: str) -> str:
	return build_collection_xml(
		company=company,
		collection_id="List of Ledgers",
		tally_type="Ledger",
		fetch_fields=LEDGER_FETCH_FIELDS,
	)


def build_groups_collection_xml(company: str) -> str:
	return build_collection_xml(
		company=company,
		collection_id="List of Groups",
		tally_type="Group",
		fetch_fields=GROUP_FETCH_FIELDS,
	)


def build_godowns_collection_xml(company: str) -> str:
	"""Shape proven live on TallyPrime 7.1 / POC Test Company, 2026-11-01 (fixtures/godowns_live_response.xml)."""
	return build_collection_xml(
		company=company,
		collection_id="List of Godowns",
		tally_type="Godown",
		fetch_fields=GROUP_FETCH_FIELDS,
	)


def build_currencies_collection_xml(company: str) -> str:
	"""A company's currencies. Read live over UTF-16 on POC and a large client company."""
	return build_collection_xml(
		company=company,
		collection_id="List of Currencies",
		tally_type="Currency",
		fetch_fields=("NAME", "EXPANDEDSYMBOL", "MAILINGNAME"),
	)


def build_voucher_types_collection_xml(company: str) -> str:
	"""
	A company's voucher types with how each numbers its vouchers. Read live on POC and a client's data
	copy, 2026-11-30: NUMBERINGMETHOD is "Default" (automatic), "Automatic" or "Manual"; PREVENTDUPLICATES
	Yes/No. The collection name has no spaces, as was run live.
	"""
	return build_collection_xml(
		company=company,
		collection_id="ERPNextVoucherTypes",
		tally_type="VoucherType",
		fetch_fields=("NAME", "PARENT", "NUMBERINGMETHOD", "PREVENTDUPLICATES"),
	)


def _as_on_export_xml(
	company: str, collection: str, tally_type: str, fetch: tuple[str, ...], as_on, extra: str = ""
) -> str:
	"""A collection read as on a date: SVTODATE is the date, SVFROMDATE the start of its financial year."""
	period_from, _period_to = financial_year_of(as_on)
	to_date = _tally_date_or_empty(as_on) or WIDEST_TO
	fetch_xml = "".join(f"\n\t\t\t\t\t\t<FETCH>{field}</FETCH>" for field in fetch)
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>{collection}</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
				<SVCURRENTCOMPANY>{xml_text(company)}</SVCURRENTCOMPANY>
				{_period_xml(period_from, to_date)}
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="{collection}" ISINITIALIZE="Yes">
						<TYPE>{tally_type}</TYPE>{extra}{fetch_xml}
					</COLLECTION>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_party_balances_xml(company: str, group: str, as_on) -> str:
	"""
	Every ledger under ``group`` (any depth) with its closing balance as on ``as_on``. Read live on
	a large client company, 2026-11-30: the closing is cumulative to SVTODATE whatever SVFROMDATE is, so it is the
	balance on that date; 1,742 creditors in 1 s.
	"""
	return _as_on_export_xml(
		company,
		"ERPNextPartyBalances",
		"Ledger",
		("Name", "Parent", "ClosingBalance"),
		as_on,
		extra=f"\n\t\t\t\t\t\t<CHILDOF>{xml_text(group)}</CHILDOF>\n\t\t\t\t\t\t<BELONGSTO>Yes</BELONGSTO>",
	)


def build_open_bills_xml(company: str, as_on) -> str:
	"""
	Bill-wise references open on ``as_on``: Tally lists only bills with a balance on SVTODATE (live,
	a client: 1,920 on 31-Mar-2026, 1,456 on 30-Sep-2025, 0.9 s).
	"""
	return _as_on_export_xml(
		company,
		"ERPNextOpenBills",
		"Bills",
		("Name", "Parent", "BillDate", "ClosingBalance", "IsAdvance"),
		as_on,
	)


def build_companies_collection_xml() -> str:
	"""
	List companies Tally will name in XML.

	Do not set SVCURRENTCOMPANY — a wrong name hangs Tally. Proven envelope:
	docs/method/artifacts/mc0_list_companies_request.xml. Returns loaded companies
	after a restart; names must be used exactly as returned.
	"""
	return """<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ListOfCompanies</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES>
				<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
			</STATICVARIABLES>
			<TDL>
				<TDLMESSAGE>
					<COLLECTION NAME="ListOfCompanies" ISINITIALIZE="Yes">
						<TYPE>Company</TYPE>
						<FETCH>Name</FETCH>
						<FETCH>StartingFrom</FETCH>
						<FETCH>GUID</FETCH>
					</COLLECTION>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_ledger_create_xml(
	*,
	company: str,
	ledger_name: str,
	parent: str,
	remote_id: str = "",
	is_billwise: bool = True,
	gstin: str = "",
) -> str:
	"""Create a party ledger the connector owns. PARENT is allowed only on create of an absent name."""
	company_xml = xml_text(company)
	name_xml = xml_text(ledger_name)
	parent_xml = xml_text(parent)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	billwise = "Yes" if is_billwise else "No"
	gstin_xml = f"\n\t\t\t\t\t\t<PARTYGSTIN>{xml_text(gstin)}</PARTYGSTIN>" if (gstin or "").strip() else ""

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<LEDGER{remote_attr} Action="Create">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
						<ISBILLWISEON>{billwise}</ISBILLWISEON>{gstin_xml}
					</LEDGER>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_unit_create_xml(
	*,
	company: str,
	unit_name: str,
	remote_id: str = "",
	is_simple_unit: bool = True,
	decimal_places: int = 0,
) -> str:
	"""Create a Tally Unit master. Simple unit only (e.g. Nos, Kg) -- no compound units."""
	company_xml = xml_text(company)
	name_xml = xml_text(unit_name)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	simple = "Yes" if is_simple_unit else "No"

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<UNIT{remote_attr} Action="Create">
						<NAME>{name_xml}</NAME>
						<ISSIMPLEUNIT>{simple}</ISSIMPLEUNIT>
						<DECIMALPLACES>{int(decimal_places)}</DECIMALPLACES>
					</UNIT>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_unit_alter_xml(
	*,
	company: str,
	unit_name: str,
	remote_id: str = "",
	old_name: str = "",
	is_simple_unit: bool = True,
	decimal_places: int = 0,
) -> str:
	"""
	Alter a Unit the connector created.

	Identity is the NAME attribute (current Tally name), same convention as ledger
	Alter. A NAME child that does not already exist in Tally is treated as Create.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(unit_name)
	lookup_name = (old_name or unit_name).strip()
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	name_attr = f' NAME="{xml_text(lookup_name)}"' if lookup_name else ""
	simple = "Yes" if is_simple_unit else "No"

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<UNIT{remote_attr}{name_attr} Action="Alter">
						<NAME>{name_xml}</NAME>
						<ISSIMPLEUNIT>{simple}</ISSIMPLEUNIT>
						<DECIMALPLACES>{int(decimal_places)}</DECIMALPLACES>
					</UNIT>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_stock_group_create_xml(
	*,
	company: str,
	group_name: str,
	parent: str = "",
	remote_id: str = "",
) -> str:
	"""Create a Tally Stock Group.

	Empty PARENT means top-level. Do not send account-group 'Primary' — Tally
	returns "Stock Group 'Primary' does not exist!". Nested groups use another
	Stock Group name as PARENT.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(group_name)
	parent_xml = xml_text(parent)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<STOCKGROUP{remote_attr} Action="Create">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
					</STOCKGROUP>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_stock_group_alter_xml(
	*,
	company: str,
	group_name: str,
	parent: str = "",
	remote_id: str = "",
	old_name: str = "",
) -> str:
	"""
	Alter a Stock Group the connector created.

	Identity is the NAME attribute (current Tally name). Empty PARENT keeps or
	moves the group to Tally top-level — same rule as Create.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(group_name)
	parent_xml = xml_text(parent)
	lookup_name = (old_name or group_name).strip()
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	name_attr = f' NAME="{xml_text(lookup_name)}"' if lookup_name else ""

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<STOCKGROUP{remote_attr}{name_attr} Action="Alter">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
					</STOCKGROUP>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


DEFAULT_GST_APPLICABLE_FROM = "20200401"


def _stock_item_gst_details_xml(gst_hsn_code: str, gst_applicable_from: str = "") -> str:
	"""
	HSN/SAC only -- no GST rate (rate depends on the client's choice: item vs. ledger).

	KNOWN NOT WORKING on TallyPrime 7.1: Tally accepts this block but the item shows
	"Source of details: Not Available", so the HSN does not land. This is the pre-TallyPrime-3
	shape; the correct shape must come from exporting a manually configured item .
	"""
	hsn = (gst_hsn_code or "").strip()
	if not hsn:
		return ""
	hsn_xml = xml_text(hsn)
	from_xml = (
		xml_text(tally_date(gst_applicable_from)) if gst_applicable_from else DEFAULT_GST_APPLICABLE_FROM
	)
	return f"""
						<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE>
						<GSTDETAILS.LIST>
							<APPLICABLEFROM>{from_xml}</APPLICABLEFROM>
							<HSNCODE>{hsn_xml}</HSNCODE>
							<TAXABILITY>Taxable</TAXABILITY>
						</GSTDETAILS.LIST>"""


def _stock_item_batch_xml(has_batch_no: int | None, has_expiry_date: int | None) -> str:
	"""
	Batch flags of a Stock Item. None leaves the XML as it was, for items with no batches.

	Live on TallyPrime 7.1: Tally keeps these on the item with the company's
	own batch flag off, and Alter can turn them on and off. With ISPERISHABLEON off it silently
	drops a batch's expiry, so the flag has to be right before a voucher carries one.
	"""
	if has_batch_no is None:
		return ""
	batch = "Yes" if has_batch_no else "No"
	expiry = "Yes" if has_batch_no and has_expiry_date else "No"
	return f"""
						<ISBATCHWISEON>{batch}</ISBATCHWISEON>
						<HASMFGDATE>{batch}</HASMFGDATE>
						<ISPERISHABLEON>{expiry}</ISPERISHABLEON>"""


def build_stock_item_create_xml(
	*,
	company: str,
	item_name: str,
	parent: str,
	base_unit: str,
	remote_id: str = "",
	gst_hsn_code: str = "",
	gst_applicable_from: str = "",
	has_batch_no: int | None = None,
	has_expiry_date: int | None = None,
) -> str:
	"""Create a Tally Stock Item. PARENT is a Stock Group name; BASEUNITS is a Unit name.

	Empty PARENT is valid: Tally files the item under its primary stock group.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(item_name)
	parent_xml = xml_text(parent)
	unit_xml = xml_text(base_unit)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	gst_xml = _stock_item_batch_xml(has_batch_no, has_expiry_date) + _stock_item_gst_details_xml(
		gst_hsn_code, gst_applicable_from
	)

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<STOCKITEM{remote_attr} Action="Create">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
						<BASEUNITS>{unit_xml}</BASEUNITS>{gst_xml}
					</STOCKITEM>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_stock_item_alter_xml(
	*,
	company: str,
	item_name: str,
	parent: str,
	base_unit: str,
	remote_id: str = "",
	old_name: str = "",
	gst_hsn_code: str = "",
	gst_applicable_from: str = "",
	has_batch_no: int | None = None,
	has_expiry_date: int | None = None,
) -> str:
	"""
	Alter a Stock Item the connector created.

	Identity is the NAME attribute (current Tally name). Empty PARENT moves the
	item to Tally's primary stock group.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(item_name)
	parent_xml = xml_text(parent)
	unit_xml = xml_text(base_unit)
	lookup_name = (old_name or item_name).strip()
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	name_attr = f' NAME="{xml_text(lookup_name)}"' if lookup_name else ""
	gst_xml = _stock_item_batch_xml(has_batch_no, has_expiry_date) + _stock_item_gst_details_xml(
		gst_hsn_code, gst_applicable_from
	)

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<STOCKITEM{remote_attr}{name_attr} Action="Alter">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
						<BASEUNITS>{unit_xml}</BASEUNITS>{gst_xml}
					</STOCKITEM>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_ledger_alter_xml(
	*,
	company: str,
	ledger_name: str,
	parent: str,
	remote_id: str = "",
	old_name: str = "",
	gstin: str = "",
	is_billwise: bool | None = None,
) -> str:
	"""
	Alter a ledger the connector created.

	PARENT is mandatory in Tally (Alter without it returns "Group Name not given").
	Callers must pass the *same* parent used at Create. A different parent would
	silently reparent the ledger (Phase 0A gap 2).

	Identity is the NAME attribute (current Tally name). The NAME child is the new
	name. Tally ignores a child OLDNAME tag for ledgers; Alter whose NAME child
	does not already exist is treated as Create.
	"""
	company_xml = xml_text(company)
	name_xml = xml_text(ledger_name)
	parent_xml = xml_text(parent)
	lookup_name = (old_name or ledger_name).strip()
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""
	name_attr = f' NAME="{xml_text(lookup_name)}"' if lookup_name else ""
	gstin_xml = (
		f"\n\t\t\t\t\t\t<PARTYGSTIN>{xml_text(gstin)}</PARTYGSTIN>"
		if gstin is not None and str(gstin).strip()
		else ""
	)
	billwise_xml = ""
	if is_billwise is not None:
		billwise_xml = f"\n\t\t\t\t\t\t<ISBILLWISEON>{'Yes' if is_billwise else 'No'}</ISBILLWISEON>"

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>All Masters</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<LEDGER{remote_attr}{name_attr} Action="Alter">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>{billwise_xml}{gstin_xml}
					</LEDGER>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""
