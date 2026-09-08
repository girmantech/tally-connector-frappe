# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Build Tally XML envelopes. Keep this independent of Frappe so payloads stay easy to test."""

from __future__ import annotations

import re
from xml.sax.saxutils import escape


def xml_text(value) -> str:
	if value is None:
		return ""
	return escape(str(value), {'"': "&quot;", "'": "&apos;"})


def format_amount(amount: float) -> str:
	return f"{float(amount):.2f}"


def make_remote_id(company: str, reference_name: str) -> str:
	"""Stable Tally REMOTEID so a repeat post Alters instead of duplicating."""
	raw = f"ERPNEXT-{company or ''}-{reference_name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT")[:100]


def make_ledger_remote_id(company: str, doctype: str, name: str) -> str:
	"""REMOTEID for party/ledger masters (Customer / Supplier)."""
	raw = f"ERPNEXT-LEDGER-{company or ''}-{doctype or ''}-{name or ''}"
	cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
	return (cleaned or "ERPNEXT-LEDGER")[:100]


def tally_date(iso_date: str) -> str:
	"""Convert YYYY-MM-DD (or already YYYYMMDD) to Tally DATE format."""
	if not iso_date:
		raise ValueError("Date is required")
	digits = str(iso_date).replace("-", "")[:8]
	if len(digits) != 8 or not digits.isdigit():
		raise ValueError(f"Invalid date for Tally: {iso_date}")
	return digits


def build_current_company_xml() -> str:
	return """<ENVELOPE>
	<HEADER>
		<VERSION>1</VERSION>
		<TALLYREQUEST>Export</TALLYREQUEST>
		<TYPE>Collection</TYPE>
		<ID>CompanyInfo</ID>
	</HEADER>
	<BODY>
		<DESC>
			<STATICVARIABLES />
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
	company_xml = xml_text(company)
	date_xml = xml_text(tally_date(date))
	party_xml = xml_text(party_ledger)
	cash_xml = xml_text(cash_ledger)
	amt = format_amount(amount)
	narration_xml = xml_text(narration)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>Vouchers</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<VOUCHER{remote_attr} VCHTYPE="Payment" ACTION="Create">
						<DATE>{date_xml}</DATE>
						<VOUCHERTYPENAME>Payment</VOUCHERTYPENAME>
						<PARTYLEDGERNAME>{party_xml}</PARTYLEDGERNAME>
						<NARRATION>{narration_xml}</NARRATION>
						<PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>
						<ALLLEDGERENTRIES.LIST>
							<LEDGERNAME>{party_xml}</LEDGERNAME>
							<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
							<AMOUNT>-{amt}</AMOUNT>
						</ALLLEDGERENTRIES.LIST>
						<ALLLEDGERENTRIES.LIST>
							<LEDGERNAME>{cash_xml}</LEDGERNAME>
							<ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
							<AMOUNT>{amt}</AMOUNT>
						</ALLLEDGERENTRIES.LIST>
					</VOUCHER>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def build_voucher_cancel_xml(
	*,
	company: str,
	master_id: str,
	remote_id: str = "",
	voucher_type: str = "Payment",
) -> str:
	"""
	Cancel a voucher Tally already holds.

	Identity is MASTERID (the LASTVCHID we stored as tally_guid on create). That matches
	the proven shape in tally_erpnext's cancel_voucher. REMOTEID is included when known
	as a secondary hint, but MASTERID is what Tally uses to find the voucher.

	Cancelling rather than deleting is deliberate: Tally keeps the voucher with entries
	voided, which preserves the audit trail on both sides.

	NOTE: verify against live TallyPrime before relying on this in production
	(docs/PHASE_0A_IMPLEMENTATION.md item 5 / cancel spike).
	"""
	master_id = (master_id or "").strip()
	if not master_id:
		raise ValueError("master_id (Tally LASTVCHID / tally_guid) is required to cancel a voucher")

	company_xml = xml_text(company)
	master_xml = xml_text(master_id)
	vch_type = xml_text(voucher_type)
	remote_attr = f' REMOTEID="{xml_text(remote_id)}"' if remote_id else ""

	return f"""<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>Vouchers</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company_xml}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
					<VOUCHER{remote_attr} VCHTYPE="{vch_type}" ACTION="Cancel">
						<MASTERID>{master_xml}</MASTERID>
						<VOUCHERTYPENAME>{vch_type}</VOUCHERTYPENAME>
						<ISCANCELLED>Yes</ISCANCELLED>
					</VOUCHER>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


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
