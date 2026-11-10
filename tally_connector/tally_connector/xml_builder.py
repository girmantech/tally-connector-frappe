# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Build Tally XML envelopes. Keep this independent of Frappe so payloads stay easy to test."""

from __future__ import annotations

import re
from xml.sax.saxutils import escape

from tally_connector.tally_connector.voucher_model import (
	ACCOUNTING_VIEW,
	BatchAllocation,
	BillAllocation,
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


def make_remote_id(company: str, reference_name: str) -> str:
	"""
	Stable Tally REMOTEID: one per ERPNext document.

	Verified live: on import Tally matches a voucher
	by this value. A repeat ACTION="Create" with the same REMOTEID ALTERS the existing voucher
	(ALTERED=1, same LASTVCHID, ALTERID rises, no second voucher). A cancel is matched by it
	too. But Tally does not keep it for export: the exported REMOTEID attribute is the voucher's
	own GUID. So it can be used to post and cancel, never to look a voucher up.
	"""
	raw = f"ERPNEXT-{company or ''}-{reference_name or ''}"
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
) -> TallyVoucher:
	"""
	The Purchase voucher described by a Purchase Invoice payload, as a TallyVoucher.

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
					BatchAllocation(b["batch"], b["qty"], b["amount"], b.get("mfg_date") or "", b.get("expiry_date") or "")
					for b in line.get("batches") or ()
				),
			)
			for line in (inventory_lines or [])
		),
		outward=outward,
		ledger_lines=(
			LedgerLine(
				party_ledger, -party_amount, is_party=True, bills=(BillAllocation(bill_ref, -party_amount, bill_type),)
			),
			*(LedgerLine(line["ledger"], line["amount"]) for line in (ledger_lines or [])),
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


def build_payment_vouchers_export_xml(company: str, from_date: str, to_date: str) -> str:
	"""
	Export Payment-class vouchers (incl. custom types under Payment) dated from_date..to_date.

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
	return f"""<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>ERPNext Payment Vouchers</ID>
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
					<COLLECTION ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No" NAME="ERPNext Payment Vouchers">
						<TYPE>Voucher</TYPE>
						<FILTERS>ERPNextIsPayment, ERPNextInDateRange</FILTERS>
						<FETCH>GUID</FETCH>
						<FETCH>MASTERID</FETCH>
						<FETCH>ALTERID</FETCH>
						<FETCH>VOUCHERTYPENAME</FETCH>
						<FETCH>VOUCHERNUMBER</FETCH>
						<FETCH>DATE</FETCH>
						<FETCH>PARTYLEDGERNAME</FETCH>
						<FETCH>NARRATION</FETCH>
						<FETCH>ISCANCELLED</FETCH>
						<FETCH>ISOPTIONAL</FETCH>
						<FETCH>AllLedgerEntries</FETCH>
					</COLLECTION>
					<SYSTEM TYPE="Formulae" NAME="ERPNextIsPayment">$$IsPayment:$VoucherTypeName</SYSTEM>
					<SYSTEM TYPE="Formulae" NAME="ERPNextInDateRange">$Date &gt;= ##SVFromDate AND $Date &lt;= ##SVToDate</SYSTEM>
				</TDLMESSAGE>
			</TDL>
		</DESC>
	</BODY>
</ENVELOPE>"""


def build_voucher_by_masterid_export_xml(company: str, master_id: str) -> str:
	"""
	Export the one voucher whose MASTERID is ``master_id`` (read-back after a push, A4.2).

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
	from_xml = xml_text(tally_date(gst_applicable_from)) if gst_applicable_from else DEFAULT_GST_APPLICABLE_FROM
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
	gstin_xml = f"\n\t\t\t\t\t\t<PARTYGSTIN>{xml_text(gstin)}</PARTYGSTIN>" if gstin is not None and str(gstin).strip() else ""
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
