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
	tax_rate: float = 0.0
	state: str = ""
	registration_type: str = ""
	country: str = ""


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


@dataclass(frozen=True)
class CurrencyRecord:
	name: str  # Tally names a currency by its symbol: "$", "€", "₹"
	expanded_symbol: str = ""  # "US Dollar"
	mailing_name: str = ""


def parse_currencies(xml: str) -> list[CurrencyRecord]:
	"""Currency collection Export. CMPINFO has a <CURRENCY> count node with no name: it is skipped."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "CURRENCY"):
		name = _master_name(el)
		if not name:
			continue
		records.append(
			CurrencyRecord(
				name=name,
				expanded_symbol=_direct_text(el, "EXPANDEDSYMBOL"),
				mailing_name=_direct_text(el, "MAILINGNAME"),
			)
		)
	return records


@dataclass
class VoucherTypeRecord:
	name: str
	parent: str = ""  # the predefined type it belongs to: Sales, Purchase, Credit Note, ...
	numbering_method: str = ""  # "Default", "Automatic", "Manual", ...
	prevent_duplicates: bool = False


def parse_voucher_types(xml: str) -> list[VoucherTypeRecord]:
	"""VoucherType collection Export. CMPINFO's <VOUCHERTYPE> count node has no name: skipped."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "VOUCHERTYPE"):
		name = _master_name(el)
		if not name:
			continue
		records.append(
			VoucherTypeRecord(
				name=name,
				parent=_direct_text(el, "PARENT"),
				numbering_method=_direct_text(el, "NUMBERINGMETHOD"),
				prevent_duplicates=_direct_text(el, "PREVENTDUPLICATES").strip().casefold() == "yes",
			)
		)
	return records


@dataclass
class PartyBalanceRecord:
	name: str
	parent: str = ""
	balance: float = 0.0  # in the company's currency, debit positive
	foreign: float = 0.0  # in ``currency``, debit positive; 0.0 for a ledger in the company's currency
	currency: str = ""


@dataclass
class BillRecord:
	name: str
	ledger: str
	bill_date: str = ""  # YYYY-MM-DD
	balance: float = 0.0  # in the company's currency, debit positive
	foreign: float = 0.0
	currency: str = ""
	is_advance: bool = False


def _debit_positive(value: str) -> tuple[float, float, str]:
	"""Tally writes a debit balance negative; the comparison wants debit positive."""
	amount, foreign, currency = parse_tally_amount(value)
	return -amount, -foreign, currency


def parse_company_counters(xml: str) -> dict[str, int]:
	"""Loaded company -> its AltVchId. A company without a readable counter is left out."""
	root = _parse_xml(xml)
	if root is None:
		return {}
	out = {}
	for el in _find_all(root, "COMPANY"):
		name = _attr(el, "NAME") or _master_name(el)
		value = _direct_text(el, "ALTVCHID").strip()
		if name and value.lstrip("-").isdigit():
			out[name] = int(value)
	return out


def parse_party_balances(xml: str) -> list[PartyBalanceRecord]:
	"""Ledger collection with ClosingBalance. CMPINFO's <LEDGER> count node has no name: skipped."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "LEDGER"):
		name = _master_name(el)
		if not name:
			continue
		balance, foreign, currency = _debit_positive(_direct_text(el, "CLOSINGBALANCE"))
		records.append(PartyBalanceRecord(name, _direct_text(el, "PARENT"), balance, foreign, currency))
	return records


def parse_bills(xml: str) -> list[BillRecord]:
	"""Bills collection: one row per open bill, PARENT is the party ledger."""
	root = _parse_xml(xml)
	if root is None:
		return []
	records = []
	for el in _find_all(root, "BILL"):
		name = _direct_text(el, "NAME") or _attr(el, "NAME")
		ledger = _direct_text(el, "PARENT")
		if not name or not ledger:
			continue
		balance, foreign, currency = _debit_positive(_direct_text(el, "CLOSINGBALANCE"))
		records.append(
			BillRecord(
				name=name,
				ledger=ledger,
				bill_date=_iso_date(_direct_text(el, "BILLDATE")),
				balance=balance,
				foreign=foreign,
				currency=currency,
				is_advance=_direct_text(el, "ISADVANCE").strip().casefold() == "yes",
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
				tax_rate=_as_amount(_direct_text(el, "RATEOFTAXCALCULATION")),
				state=_choice(_direct_text(el, "LEDSTATENAME")),
				registration_type=_choice(_direct_text(el, "GSTREGISTRATIONTYPE")),
				country=_choice(_direct_text(el, "COUNTRYOFRESIDENCE")),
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
	foreign_amount: float = 0.0  # absolute, in the line's foreign currency; 0.0 for a bill in ₹


@dataclass(frozen=True)
class VoucherLedgerEntry:
	ledger: str
	amount: float  # debit positive, credit negative; in the company's currency
	bills: tuple[BillAllocation, ...] = field(default_factory=tuple)
	# A line Tally holds in a foreign currency ("-10500.00 $ @ ₹ 94.476/ $ = -₹ 991998.00"): the
	# currency symbol and the amount in it, same sign as ``amount``. "" and 0.0 for a line in ₹.
	currency: str = ""
	foreign_amount: float = 0.0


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
					amount=abs(parse_tally_amount(_direct_text(b, "AMOUNT"))[0]),
					signed_amount=-parse_tally_amount(_direct_text(b, "AMOUNT"))[0],
					bill_date=_iso_date(_direct_text(b, "BILLDATE") or _direct_text(b, "BILLCREATIONDATE")),
					foreign_amount=abs(parse_tally_amount(_direct_text(b, "AMOUNT"))[1]),
				)
				for b in list(child)
				# On Account has a BILLTYPE but no NAME; the empty block Tally puts on a bank/cash
				# line has neither .
				if _localname(b).upper() == "BILLALLOCATIONS.LIST"
				and (_direct_text(b, "NAME") or _direct_text(b, "BILLTYPE"))
			)
			base, foreign, currency = parse_tally_amount(_direct_text(child, "AMOUNT"))
			entries.append(
				VoucherLedgerEntry(
					ledger=ledger,
					amount=-base,
					bills=bills,
					currency=currency,
					foreign_amount=-foreign if currency else 0.0,
				)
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


@dataclass(frozen=True)
class MasterRecord:
	"""One master from an Object export."""

	name: str
	parent: str = ""
	guid: str = ""
	masterid: str = ""
	gstin: str = ""
	base_unit: str = ""
	is_batchwise: bool = False


def parse_master_object(xml: str, tally_type: str) -> MasterRecord | None:
	"""
	The master in an Object export, or None when Tally holds none.

	None covers "<ERRORMSG>Could not find ...", and the nameless object Tally returns for an
	unknown company. Telling those two apart is the caller's job.
	"""
	root = _parse_xml(xml)
	if root is None:
		return None
	for el in _find_all(root, tally_type.upper()):
		name = _master_name(el).strip()
		if not name:
			continue
		parent = _direct_text(el, "PARENT").strip()
		return MasterRecord(
			name=name,
			parent="" if parent in {"", "Primary"} else parent,
			guid=_direct_text(el, "GUID").strip(),
			masterid=_direct_text(el, "MASTERID").strip(),
			gstin=(_direct_text(el, "PARTYGSTIN") or "").strip().upper().replace(" ", ""),
			base_unit=_direct_text(el, "BASEUNITS").strip(),
			is_batchwise=_as_bool(_direct_text(el, "ISBATCHWISEON")),
		)
	return None


def is_not_found_reply(xml: str) -> bool:
	"""Tally's answer to an Object export of a name it does not hold."""
	text = (xml or "").strip()
	return text.upper().startswith("<ERRORMSG>") and "could not find" in text.lower()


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


def _choice(value: str) -> str:
	"""A Tally list value without its marker character: "\x04 Unknown" (exported as &#4;) becomes "Unknown"."""
	return re.sub(r"^(?:&#4;|\x04)\s*", "", (value or "").strip()).strip()


def _as_bool(value: str) -> bool:
	return (value or "").strip().lower() in {"yes", "true", "1"}


def _signed_number(text: str) -> float:
	"""The first number in ``text``, negative when a minus comes before it ("-₹ 991998.00" is -991998)."""
	match = re.search(r"\d+(?:\.\d+)?", text or "")
	if not match:
		return 0.0
	value = float(match.group(0))
	return -value if "-" in text[: match.start()] else value


def parse_tally_amount(value: str) -> tuple[float, float, str]:
	"""
	(amount in the company's currency, foreign amount, currency symbol) of a voucher AMOUNT.

	A foreign currency line reads "-10500.00 $ @ ₹ 94.476/ $ = -₹ 991998.00" (live, a client; over UTF-8
	the ₹ came back as "?"). The amount in the company's currency is the part after "=". Taking the
	first number instead read the dollars as rupees. A plain "-991998.00" has no currency.
	"""
	raw = (value or "").replace(",", "").strip()
	if "=" not in raw or "@" not in raw:
		return _as_amount(raw), 0.0, ""
	left, right = raw.rsplit("=", 1)
	foreign_part = left.split("@", 1)[0]
	currency = re.sub(r"[-\d.\s]", "", foreign_part)
	return _signed_number(right), _signed_number(foreign_part), currency or "?"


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
