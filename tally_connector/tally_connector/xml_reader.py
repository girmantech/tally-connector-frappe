# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Parse Tally collection Export responses into plain records. No Frappe dependency."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from lxml import etree


@dataclass(frozen=True)
class CompanyRecord:
	name: str
	guid: str = ""


@dataclass(frozen=True)
class GroupRecord:
	name: str
	parent: str = ""
	masterid: str = ""
	guid: str = ""


@dataclass(frozen=True)
class LedgerRecord:
	name: str
	parent: str = ""
	masterid: str = ""
	guid: str = ""
	is_billwise: bool = False
	gstin: str = ""
	opening_balance: float = 0.0
	aliases: tuple[str, ...] = field(default_factory=tuple)
	tax_type: str = ""
	gst_duty_head: str = ""


def parse_companies(xml: str) -> list[CompanyRecord]:
	"""Company collection Export. Skip CMPINFO <COMPANY>0</COMPANY> count nodes (no NAME)."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	seen = set()
	for el in _find_all(root, "COMPANY"):
		name = _master_name(el)
		if not name or name in seen:
			continue
		seen.add(name)
		records.append(CompanyRecord(name=name, guid=_direct_text(el, "GUID")))
	return records


@dataclass(frozen=True)
class UnitRecord:
	name: str
	guid: str = ""
	alter_id: str = ""


def parse_units(xml: str) -> list[UnitRecord]:
	"""Unit collection Export. Skip CMPINFO <UNIT>0</UNIT> count nodes (no NAME)."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	seen = set()
	for el in _find_all(root, "UNIT"):
		name = _master_name(el)
		if not name or name in seen:
			continue
		seen.add(name)
		records.append(
			UnitRecord(
				name=name,
				guid=_direct_text(el, "GUID"),
				alter_id=_direct_text(el, "ALTERID"),
			)
		)
	return records


@dataclass(frozen=True)
class StockGroupRecord:
	name: str
	parent: str = ""
	guid: str = ""
	alter_id: str = ""


def parse_stock_groups(xml: str) -> list[StockGroupRecord]:
	"""Stock Group collection Export. Skip CMPINFO count nodes (no NAME)."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	seen = set()
	for el in _find_all(root, "STOCKGROUP"):
		name = _master_name(el)
		if not name or name in seen:
			continue
		seen.add(name)
		records.append(
			StockGroupRecord(
				name=name,
				parent=_direct_text(el, "PARENT"),
				guid=_direct_text(el, "GUID"),
				alter_id=_direct_text(el, "ALTERID"),
			)
		)
	return records


@dataclass(frozen=True)
class StockItemRecord:
	name: str
	parent: str = ""
	base_unit: str = ""
	guid: str = ""
	alter_id: str = ""


def parse_stock_items(xml: str) -> list[StockItemRecord]:
	"""Stock Item collection Export. Skip CMPINFO count nodes (no NAME)."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	seen = set()
	for el in _find_all(root, "STOCKITEM"):
		name = _master_name(el)
		if not name or name in seen:
			continue
		seen.add(name)
		records.append(
			StockItemRecord(
				name=name,
				parent=_direct_text(el, "PARENT"),
				base_unit=_direct_text(el, "BASEUNITS"),
				guid=_direct_text(el, "GUID"),
				alter_id=_direct_text(el, "ALTERID"),
			)
		)
	return records


def parse_groups(xml: str) -> list[GroupRecord]:
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "GROUP"):
		name = _master_name(el)
		if not name:
			continue
		records.append(
			GroupRecord(
				name=name,
				parent=_direct_text(el, "PARENT"),
				masterid=_direct_text(el, "MASTERID"),
				guid=_direct_text(el, "GUID"),
			)
		)
	return records


def parse_godowns(xml: str) -> list[GroupRecord]:
	"""Godown collection Export. CMPINFO has a <GODOWN> count node with no name: it is skipped."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "GODOWN"):
		name = _master_name(el)
		if not name:
			continue
		records.append(
			GroupRecord(
				name=name,
				# Tally writes the root as "&#4; Primary".
				parent=_direct_text(el, "PARENT").strip("\x04 "),
				masterid=_direct_text(el, "MASTERID"),
				guid=_direct_text(el, "GUID"),
			)
		)
	return records


def parse_ledgers(xml: str) -> list[LedgerRecord]:
	root = _parse_xml(xml)
	if root is None:
		return []
	if "LEDGER" in (xml or "").upper() and not _find_all(root, "LEDGER"):
		# Recovering parser swallowed every LEDGER — treat as a parse failure, not empty Tally.
		raise ValueError("Tally response contains LEDGER tags but none could be parsed")

	records = []
	for el in _find_all(root, "LEDGER"):
		name = _master_name(el)
		if not name:
			continue
		gstin = _direct_text(el, "PARTYGSTIN") or _direct_text(el, "GSTIN")
		aliases = _aliases(el, primary=name)
		records.append(
			LedgerRecord(
				name=name,
				parent=_direct_text(el, "PARENT"),
				masterid=_direct_text(el, "MASTERID"),
				guid=_direct_text(el, "GUID"),
				is_billwise=_as_bool(_direct_text(el, "ISBILLWISEON")),
				gstin=gstin.strip().upper().replace(" ", ""),
				opening_balance=_as_amount(_direct_text(el, "OPENINGBALANCE")),
				aliases=aliases,
				tax_type=_direct_text(el, "TAXTYPE"),
				gst_duty_head=_direct_text(el, "GSTDUTYHEAD"),
			)
		)
	return records


@dataclass(frozen=True)
class BillAllocation:
	name: str
	bill_type: str
	amount: float  # absolute value
	signed_amount: float = 0.0  # same convention as VoucherLedgerEntry.amount: debit positive
	bill_date: str = ""  # YYYY-MM-DD, date of the *bill* being settled (not the voucher); "" for On Account


@dataclass(frozen=True)
class VoucherLedgerEntry:
	ledger: str
	amount: float  # debit positive, credit negative
	bills: tuple[BillAllocation, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VoucherRecord:
	guid: str
	masterid: str = ""
	alter_id: str = ""
	remote_id: str = ""
	voucher_type: str = ""
	voucher_number: str = ""
	date: str = ""  # YYYY-MM-DD
	party_ledger: str = ""
	narration: str = ""
	is_cancelled: bool = False
	is_optional: bool = False
	entries: tuple[VoucherLedgerEntry, ...] = field(default_factory=tuple)


def parse_vouchers(xml: str) -> list[VoucherRecord]:
	"""
	Voucher collection Export. Tally writes debits as negative AMOUNT; entries here carry
	debit as positive so a Payment's party leg is positive and the bank leg negative.
	"""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	seen = set()
	for el in _find_all(root, "VOUCHER"):
		guid = _direct_text(el, "GUID")
		if not guid or guid in seen:
			continue
		seen.add(guid)
		entries = []
		for child in list(el):
			if _localname(child).upper() not in {"ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST"}:
				continue
			ledger = _direct_text(child, "LEDGERNAME")
			if not ledger:
				continue
			bills = tuple(
				BillAllocation(
					name=_direct_text(b, "NAME"),
					bill_type=_direct_text(b, "BILLTYPE"),
					amount=abs(_as_amount(_direct_text(b, "AMOUNT"))),
					signed_amount=-_as_amount(_direct_text(b, "AMOUNT")),
					bill_date=_iso_date(_direct_text(b, "BILLDATE") or _direct_text(b, "BILLCREATIONDATE")),
				)
				for b in list(child)
				# On Account has a BILLTYPE but no NAME; the empty block Tally puts on a bank/cash
				# line has neither .
				if _localname(b).upper() == "BILLALLOCATIONS.LIST"
				and (_direct_text(b, "NAME") or _direct_text(b, "BILLTYPE"))
			)
			entries.append(
				VoucherLedgerEntry(ledger=ledger, amount=-_as_amount(_direct_text(child, "AMOUNT")), bills=bills)
			)
		records.append(
			VoucherRecord(
				guid=guid,
				masterid=_direct_text(el, "MASTERID"),
				alter_id=_direct_text(el, "ALTERID"),
				remote_id=_attr(el, "REMOTEID"),
				voucher_type=_direct_text(el, "VOUCHERTYPENAME") or _attr(el, "VCHTYPE"),
				voucher_number=_direct_text(el, "VOUCHERNUMBER"),
				date=_iso_date(_direct_text(el, "DATE")),
				party_ledger=_direct_text(el, "PARTYLEDGERNAME"),
				narration=_direct_text(el, "NARRATION"),
				is_cancelled=_as_bool(_direct_text(el, "ISCANCELLED")),
				is_optional=_as_bool(_direct_text(el, "ISOPTIONAL")),
				entries=tuple(entries),
			)
		)
	return records


def _iso_date(value: str) -> str:
	digits = (value or "").strip()
	if len(digits) == 8 and digits.isdigit():
		return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
	return digits


def inspect_response(xml: str) -> tuple[str, list[str]]:
	"""
	What the recovering parser had to repair, as ``(fatal, notes)``.

	``_parse_xml`` recovers on purpose: Tally puts control characters such as ``&#4;`` into
	narrations and names, and a strict parser would reject every such voucher. Recovery also
	hides real damage, so this looks at what was repaired:

	* ``fatal`` is set when the response cannot be trusted at all: it does not parse, or it was
	  cut off before ``</ENVELOPE>``. The caller must treat the read as failed.
	* ``notes`` lists every other repair. The ``&#4;`` kind is expected and not reported.
	"""
	if not xml or not xml.strip():
		return "", []
	parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
	try:
		root = etree.fromstring(xml.encode("utf-8", errors="replace"), parser=parser)
	except etree.XMLSyntaxError:
		root = None
	if root is None:
		return "the response is not readable XML", []
	if not xml.rstrip().endswith("</ENVELOPE>"):
		return "the response was cut off before </ENVELOPE>", []
	counts: dict[str, int] = {}
	for entry in parser.error_log:
		if entry.type_name == "ERR_INVALID_CHAR" and "invalid xmlChar value" in entry.message:
			continue
		note = f"line {entry.line}: {entry.message.strip()}"
		counts[note] = counts.get(note, 0) + 1
	notes = [f"{note} (x{n})" if n > 1 else note for note, n in counts.items()]
	return "", notes[:10]


# Character references XML does not allow. Tally writes "&#4;" in front of system names.
_ILLEGAL_CHAR_REF = re.compile(r"&#(?:0*(?:[0-8]|1[124-9]|2\d|3[01])|[xX]0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]));")


def strip_illegal_char_refs(raw: str) -> str:
	"""After one of these, the recovering parser drops every later "&amp;": "Duties & Taxes" became "Duties  Taxes"."""
	return _ILLEGAL_CHAR_REF.sub("", raw)


def _parse_xml(raw: str):
	if not raw or not raw.strip():
		return None
	parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
	try:
		return etree.fromstring(strip_illegal_char_refs(raw).encode("utf-8", errors="replace"), parser=parser)
	except etree.XMLSyntaxError:
		return None


def _localname(element) -> str:
	tag = element.tag
	if not isinstance(tag, str):
		return ""
	return tag.rsplit("}", 1)[-1]


def _find_all(root, tag: str) -> list:
	if root is None:
		return []
	want = tag.strip().upper()
	return [el for el in root.iter() if _localname(el).upper() == want]


def _text_of(element) -> str:
	if element is None:
		return ""
	return "".join(element.itertext()).strip()


def _direct_text(element, tag: str) -> str:
	want = tag.strip().upper()
	for child in list(element):
		if _localname(child).upper() == want:
			# Prefer the element's own text, not nested NAME.LIST dumps.
			own = (child.text or "").strip()
			if own:
				return own
			return _text_of(child)
	return ""


def _attr(element, name: str) -> str:
	for key, value in element.attrib.items():
		if key.rsplit("}", 1)[-1].upper() == name.upper():
			return (value or "").strip()
	return ""


def _master_name(element) -> str:
	"""NAME child first (Tally's real name), then the NAME attribute on the element."""
	direct = _direct_text(element, "NAME")
	if direct:
		return direct
	# NAME.LIST: first NAME is the primary, the rest are aliases.
	for child in list(element):
		local = _localname(child).upper()
		if local in {"NAME.LIST", "LANGUAGENAME.LIST", "LANGUAGEALIAS.LIST"}:
			names = _name_list(child)
			if names:
				return names[0]
	return _attr(element, "NAME")


def _name_list(element) -> list[str]:
	names = []
	for el in element.iter():
		if el is element:
			continue
		if _localname(el).upper() == "NAME":
			text = (el.text or "").strip()
			if text:
				names.append(text)
	return names


def _aliases(element, primary: str) -> tuple[str, ...]:
	found: list[str] = []
	for child in list(element):
		local = _localname(child).upper()
		if local in {"NAME.LIST", "LANGUAGENAME.LIST", "LANGUAGEALIAS.LIST", "LANGUAGEALIAS"}:
			found.extend(_name_list(child) or [_text_of(child)])
	aliases = []
	seen = {primary.casefold()}
	for name in found:
		name = (name or "").strip()
		if not name or name.casefold() in seen:
			continue
		seen.add(name.casefold())
		aliases.append(name)
	return tuple(aliases)


def _as_bool(value: str) -> bool:
	return (value or "").strip().lower() in {"yes", "true", "1"}


def _as_amount(value: str) -> float:
	raw = (value or "").strip()
	if not raw:
		return 0.0
	raw = raw.replace(",", "")
	raw = re.sub(r"\s+(dr|cr)\.?$", "", raw, flags=re.IGNORECASE)
	match = re.search(r"-?\d+(?:\.\d+)?", raw)
	if not match:
		return 0.0
	try:
		return float(match.group(0))
	except ValueError:
		return 0.0
