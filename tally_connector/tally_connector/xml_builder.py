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


def build_ledger_create_xml(
	*,
	company: str,
	ledger_name: str,
	parent: str,
	remote_id: str = "",
) -> str:
	"""Create (or remount-alter) a party ledger under Sundry Debtors/Creditors."""
	company_xml = xml_text(company)
	name_xml = xml_text(ledger_name)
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
					<LEDGER{remote_attr} Action="Create">
						<NAME>{name_xml}</NAME>
						<PARENT>{parent_xml}</PARENT>
					</LEDGER>
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""
