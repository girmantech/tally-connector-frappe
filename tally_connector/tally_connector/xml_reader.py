# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Parse Tally collection Export responses into plain records. No Frappe dependency."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from lxml import etree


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
			)
		)
	return records


def _parse_xml(raw: str):
	if not raw or not raw.strip():
		return None
	parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
	try:
		return etree.fromstring(raw.encode("utf-8", errors="replace"), parser=parser)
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
