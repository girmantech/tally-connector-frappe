# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Write a TallyVoucher as an Import Data message.

The output for the voucher kinds that already exist (Purchase invoice view, Payment accounting
view, Cancel) is byte-identical to what the hand-written builders produced; tests/fixtures/golden
holds the old builders' output and the requests really sent to Tally. Do not "tidy" whitespace
here: those bytes are what Tally was proven against, and what Sync Logs store.

A model field that has no proven XML yet (GST header) raises NotImplementedError rather
than being dropped silently: a voucher that Tally accepts with a field missing is the failure the
read-back (A4.2) exists to catch, and better refused up front.
"""

from __future__ import annotations

from datetime import date

from tally_connector.tally_connector.voucher_model import (
	InventoryLine,
	TallyVoucher,
	VoucherCancel,
	deemed_positive,
	forex_amount,
	forex_rate,
	stock_line_flag,
	tally_amount,
)
from tally_connector.tally_connector.xml_builder import (
	DEFAULT_GODOWN,
	format_quantity,
	format_rate,
	tally_date,
	xml_text,
)

_HEADER = """<ENVELOPE>
	<HEADER>
		<TALLYREQUEST>Import Data</TALLYREQUEST>
	</HEADER>
	<BODY>
		<IMPORTDATA>
			<REQUESTDESC>
				<REPORTNAME>Vouchers</REPORTNAME>
				<STATICVARIABLES>
					<SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>
				</STATICVARIABLES>
			</REQUESTDESC>
			<REQUESTDATA>
				<TALLYMESSAGE xmlns:UDF="TallyUDF">
"""

_FOOTER = """
				</TALLYMESSAGE>
			</REQUESTDATA>
		</IMPORTDATA>
	</BODY>
</ENVELOPE>"""


def _envelope(company: str, voucher_xml: str) -> str:
	return _HEADER.format(company=xml_text(company)) + voucher_xml + _FOOTER


def render_import(voucher: TallyVoucher, company: str) -> str:
	"""The Import Data message for ``voucher`` in Tally company ``company``."""
	if voucher.gst is not None and voucher.gst.tags() and not voucher.is_invoice:
		raise NotImplementedError("A GST header is written on invoice-view vouchers only.")
	if voucher.currency and not voucher.is_invoice:
		raise NotImplementedError("A foreign currency voucher is written in the invoice view only.")
	if voucher.is_invoice:
		return _envelope(company, _invoice_voucher(voucher))
	return _envelope(company, _accounting_voucher(voucher))


def render_cancel(cancel: VoucherCancel, company: str) -> str:
	"""The Import Data message that cancels (never deletes) a voucher Tally already holds."""
	master_id = (cancel.master_id or "").strip()
	if not master_id:
		raise ValueError("master_id (Tally LASTVCHID / tally_guid) is required to cancel a voucher")
	vch_type = xml_text(cancel.voucher_type)
	remote_attr = f' REMOTEID="{xml_text(cancel.remote_id)}"' if cancel.remote_id else ""
	voucher_xml = f"""					<VOUCHER{remote_attr} VCHTYPE="{vch_type}" ACTION="Cancel">
						<MASTERID>{xml_text(master_id)}</MASTERID>
						<VOUCHERTYPENAME>{vch_type}</VOUCHERTYPENAME>
						<ISCANCELLED>Yes</ISCANCELLED>
					</VOUCHER>"""
	return _envelope(company, voucher_xml)


def _remote_attr(voucher: TallyVoucher) -> str:
	return f' REMOTEID="{xml_text(voucher.remote_id)}"' if voucher.remote_id else ""


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _expiry_text(value: str) -> str:
	"""'1-Oct-2027', the form proven live for EXPIRYPERIOD (verified on TallyPrime)."""
	day = date.fromisoformat(str(value)[:10])
	return f"{day.day}-{MONTHS[day.month - 1]}-{day.year}"


def _amount(debit: float, foreign: float, v: TallyVoucher | None, view: str) -> str:
	"""A leg's AMOUNT: in rupees, or "<foreign> $ @ ₹ <rate>/ $ = ₹ <rupees>" on a foreign currency leg."""
	if v is not None and v.currency and foreign:
		# Currency names come from Tally's and ERPNext's own records; escaped like any other text.
		return forex_amount(debit, foreign, xml_text(v.currency), base=xml_text(v.base_currency), view=view)
	return tally_amount(debit, view=view)


def _batch_allocations(
	line: InventoryLine, view: str, outward: bool = False, voucher: TallyVoucher | None = None
) -> str:
	"""
	One BATCHALLOCATIONS.LIST per batch. Tags and order as proven live (verified on TallyPrime).
	Stock going out names the batch only: its dates are the ones it came in with (S3).
	"""
	godown = xml_text(line.godown or DEFAULT_GODOWN)
	unit = xml_text(line.unit)
	parts = []
	for batch in line.batches:
		amt = _amount(batch.amount, batch.foreign_amount, voucher, view)
		qty = f"{format_quantity(batch.qty)} {unit}"
		dates = ""
		if batch.mfg_date and not outward:
			dates += f"\n\t\t\t\t\t\t\t\t<MFDON>{xml_text(tally_date(batch.mfg_date))}</MFDON>"
		if batch.expiry_date and not outward:
			dates += f"\n\t\t\t\t\t\t\t\t<EXPIRYPERIOD>{_expiry_text(batch.expiry_date)}</EXPIRYPERIOD>"
		parts.append(
			f"""
							<BATCHALLOCATIONS.LIST>
								<GODOWNNAME>{godown}</GODOWNNAME>
								<BATCHNAME>{xml_text(batch.batch)}</BATCHNAME>{dates}
								<AMOUNT>{amt}</AMOUNT>
								<ACTUALQTY>{qty}</ACTUALQTY>
								<BILLEDQTY>{qty}</BILLEDQTY>
							</BATCHALLOCATIONS.LIST>"""
		)
	return "".join(parts)


def _invoice_voucher(v: TallyVoucher) -> str:
	party_xml = xml_text(v.party_ledger)
	# Only when set, so a Purchase keeps the XML it always had (golden tests).
	number_xml = (
		f"\n\t\t\t\t\t\t<VOUCHERNUMBER>{xml_text(v.voucher_number)}</VOUCHERNUMBER>"
		if v.voucher_number
		else ""
	)
	# Only when there is one, so a voucher without it keeps the XML it always had (golden tests).
	gst_xml = "".join(
		f"\n\t\t\t\t\t\t<{tag}>{xml_text(value)}</{tag}>" for tag, value in (v.gst.tags() if v.gst else ())
	)
	reference_xml = ""
	if v.reference:
		reference_xml += f"\n\t\t\t\t\t\t<REFERENCE>{xml_text(v.reference)}</REFERENCE>"
	if v.reference_date:
		reference_xml += (
			f"\n\t\t\t\t\t\t<REFERENCEDATE>{xml_text(tally_date(v.reference_date))}</REFERENCEDATE>"
		)

	stock_flag = stock_line_flag(outward=v.outward)
	parts = []
	for line in v.inventory_lines:
		amt = _amount(line.amount, line.foreign_amount, v, v.view)
		unit = xml_text(line.unit)
		qty = f"{format_quantity(line.qty)} {unit}"
		rate = f"{format_rate(line.rate)}/{unit}"
		if v.currency and line.foreign_amount and line.qty:
			rate = forex_rate(
				line.rate,
				line.foreign_amount / line.qty,
				xml_text(v.currency),
				base=xml_text(v.base_currency),
				unit=unit,
			)
		allocations = (
			_batch_allocations(line, v.view, v.outward, v)
			if line.batches
			else f"""
							<BATCHALLOCATIONS.LIST>
								<GODOWNNAME>{xml_text(line.godown or DEFAULT_GODOWN)}</GODOWNNAME>
								<AMOUNT>{amt}</AMOUNT>
								<ACTUALQTY>{qty}</ACTUALQTY>
								<BILLEDQTY>{qty}</BILLEDQTY>
							</BATCHALLOCATIONS.LIST>"""
		)
		parts.append(
			f"""
						<ALLINVENTORYENTRIES.LIST>
							<STOCKITEMNAME>{xml_text(line.item_name)}</STOCKITEMNAME>
							<ISDEEMEDPOSITIVE>{stock_flag}</ISDEEMEDPOSITIVE>
							<RATE>{rate}</RATE>
							<AMOUNT>{amt}</AMOUNT>
							<ACTUALQTY>{qty}</ACTUALQTY>
							<BILLEDQTY>{qty}</BILLEDQTY>{allocations}
							<ACCOUNTINGALLOCATIONS.LIST>
								<LEDGERNAME>{xml_text(line.ledger)}</LEDGERNAME>
								<ISDEEMEDPOSITIVE>{stock_flag}</ISDEEMEDPOSITIVE>
								<AMOUNT>{amt}</AMOUNT>
							</ACCOUNTINGALLOCATIONS.LIST>
						</ALLINVENTORYENTRIES.LIST>"""
		)

	# The party line comes after the stock lines and before the other ledger lines.
	for line in sorted(v.ledger_lines, key=lambda l: not l.is_party):
		amt = _amount(line.amount, line.foreign_amount, v, v.view)
		flag = deemed_positive(line, view=v.view, outward=v.outward)
		if line.is_party:
			bills = "".join(
				f"""
							<BILLALLOCATIONS.LIST>
								<NAME>{xml_text(bill.name)}</NAME>
								<BILLTYPE>{xml_text(bill.bill_type)}</BILLTYPE>
								<AMOUNT>{_amount(bill.amount, bill.foreign_amount, v, v.view)}</AMOUNT>
							</BILLALLOCATIONS.LIST>"""
				for bill in line.bills
			)
			parts.append(
				f"""
						<LEDGERENTRIES.LIST>
							<LEDGERNAME>{xml_text(line.ledger)}</LEDGERNAME>
							<ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>
							<ISPARTYLEDGER>Yes</ISPARTYLEDGER>
							<AMOUNT>{amt}</AMOUNT>{bills}
						</LEDGERENTRIES.LIST>"""
			)
		else:
			parts.append(
				f"""
						<LEDGERENTRIES.LIST>
							<LEDGERNAME>{xml_text(line.ledger)}</LEDGERNAME>
							<ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>
							<AMOUNT>{amt}</AMOUNT>
						</LEDGERENTRIES.LIST>"""
			)

	return f"""					<VOUCHER{_remote_attr(v)} VCHTYPE="{xml_text(v.voucher_type)}" ACTION="{xml_text(v.action)}" OBJVIEW="Invoice Voucher View">
						<DATE>{xml_text(tally_date(v.date))}</DATE>
						<VOUCHERTYPENAME>{xml_text(v.voucher_type)}</VOUCHERTYPENAME>{number_xml}{reference_xml}
						<PARTYLEDGERNAME>{party_xml}</PARTYLEDGERNAME>
						<PARTYNAME>{party_xml}</PARTYNAME>
						<NARRATION>{xml_text(v.narration)}</NARRATION>{gst_xml}
						<ISINVOICE>Yes</ISINVOICE>
						<VCHENTRYMODE>{v.entry_mode}</VCHENTRYMODE>
						<PERSISTEDVIEW>Invoice Voucher View</PERSISTEDVIEW>{"".join(parts)}
					</VOUCHER>"""


def _accounting_voucher(v: TallyVoucher) -> str:
	if v.inventory_lines:
		raise NotImplementedError("Stock lines in an accounting-view voucher are not written yet.")
	legs = "\n".join(
		f"""						<ALLLEDGERENTRIES.LIST>
							<LEDGERNAME>{xml_text(line.ledger)}</LEDGERNAME>
							<ISDEEMEDPOSITIVE>{deemed_positive(line, view=v.view)}</ISDEEMEDPOSITIVE>
							<AMOUNT>{tally_amount(line.amount, view=v.view)}</AMOUNT>
						</ALLLEDGERENTRIES.LIST>"""
		for line in v.ledger_lines
	)
	return f"""					<VOUCHER{_remote_attr(v)} VCHTYPE="{xml_text(v.voucher_type)}" ACTION="{xml_text(v.action)}">
						<DATE>{xml_text(tally_date(v.date))}</DATE>
						<VOUCHERTYPENAME>{xml_text(v.voucher_type)}</VOUCHERTYPENAME>
						<PARTYLEDGERNAME>{xml_text(v.party_ledger)}</PARTYLEDGERNAME>
						<NARRATION>{xml_text(v.narration)}</NARRATION>
						<PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>
{legs}
					</VOUCHER>"""
