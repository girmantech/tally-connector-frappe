# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Read a voucher back from Tally after a push and compare it with what was sent .

Why: "CREATED 1" only means Tally accepted the message. Tally has dropped lines and still
said CREATED 1 (a stock line whose ledger was not under Purchase Accounts). "Synced" has to mean *the voucher is in Tally and says what we sent*.

What is compared, per voucher: the voucher type, the party ledger and its amount, the amount per
ledger over all ledger lines (stock-line postings included), the number of stock lines, and the
amount per item, batch and godown. Batch dates are not compared: the first voucher of a batch
sets them, and Tally drops an expiry on an item that is not perishable. Amounts are the
signed AMOUNT values as written in our request and as Tally exports them; the sign convention
is the same in both directions (checked live for Purchase vouchers, see tests).

Live-verified on POC Test Company: Purchase vouchers (13 real ones) and a Payment voucher
(fixtures/payment_voucher_readback_live_*.xml, 2026-11-01).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from tally_connector.tally_connector.xml_builder import (
	_tally_date_or_empty,
	build_voucher_by_masterid_export_xml,
)
from tally_connector.tally_connector.xml_reader import (
	_direct_text,
	_find_all,
	_localname,
	_parse_xml,
	inspect_response,
)

LEDGER_LIST_TAGS = {"LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST"}
INVENTORY_LIST_TAGS = {"ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"}
BATCH_LIST_TAG = "BATCHALLOCATIONS.LIST"
# Live: a stock line sent with no batch comes back under this name.
DEFAULT_BATCH = "Primary Batch"

# Outcomes of a read-back
MATCH = "match"
MISMATCH = "mismatch"
FOUND = "found"  # lookup only: the voucher exists (contents not compared)
MISSING = "missing"  # Tally answered and has no voucher with that MASTERID
UNAVAILABLE = "unavailable"  # no usable answer: Tally busy, offline or sent a broken reply


@dataclass
class VoucherShape:
	"""The comparable part of a voucher, from our request or from Tally's export."""

	party: str = ""
	voucher_type: str = ""
	ledger_totals: dict[str, Decimal] = field(default_factory=dict)
	stock_lines: int = 0
	batch_totals: dict[tuple[str, str, str], Decimal] = field(default_factory=dict)  # (item, batch, godown)
	# Only from an export
	masterid: str = ""
	guid: str = ""
	alter_id: str = ""
	voucher_number: str = ""
	is_cancelled: bool = False


@dataclass
class ReadBack:
	state: str
	diffs: list[str] = field(default_factory=list)
	shape: VoucherShape | None = None
	detail: str = ""
	transient: bool = False  # UNAVAILABLE because Tally could not be reached (not a bad reply)

	def message(self) -> str:
		return "; ".join(self.diffs) or self.detail


def _amount(text: str) -> Decimal:
	"""
	A voucher AMOUNT in the company's currency. A foreign currency leg reads
	"-100.00 $ @ ₹ 106.20/ $ = -₹ 10620.00": its rupees are after "=". Read as a plain
	number it was 0, so such a voucher compared equal whatever Tally held.
	"""
	raw = (text or "0").replace(",", "").strip() or "0"
	if "=" in raw and "@" in raw:
		right = raw.rsplit("=", 1)[1]
		match = re.search(r"\d+(?:\.\d+)?", right)
		if not match:
			return Decimal("0.00")
		raw = ("-" if "-" in right[: match.start()] else "") + match.group(0)
	try:
		return Decimal(raw).quantize(Decimal("0.01"))
	except InvalidOperation:
		return Decimal("0.00")


def _add(totals: dict[str, Decimal], ledger: str, amount: Decimal) -> None:
	ledger = (ledger or "").strip()
	if ledger:
		totals[ledger] = totals.get(ledger, Decimal("0.00")) + amount


def _add_batches(totals: dict[tuple[str, str, str], Decimal], stock_line) -> None:
	item = _direct_text(stock_line, "STOCKITEMNAME").strip()
	for allocation in stock_line:
		if _localname(allocation).upper() != BATCH_LIST_TAG:
			continue
		godown = _direct_text(allocation, "GODOWNNAME").strip()
		key = (item, _direct_text(allocation, "BATCHNAME").strip() or DEFAULT_BATCH, godown)
		totals[key] = totals.get(key, Decimal("0.00")) + _amount(_direct_text(allocation, "AMOUNT"))


def _compare_batches(sent: dict, found: dict) -> list[str]:
	"""Names as Tally reads them: it stores 'lot-d' under an existing 'LOT-D' (verified on TallyPrime)."""

	def fold(totals):
		return {tuple(_name_key(part) for part in key): (key, amount) for key, amount in totals.items()}

	def label(names):
		return f"'{names[0]}' batch '{names[1]}' in '{names[2]}'"

	sent_by, found_by = fold(sent), fold(found)
	diffs = []
	for key in sorted(set(sent_by) | set(found_by)):
		if key not in found_by:
			diffs.append(f"stock {label(sent_by[key][0])}: sent {sent_by[key][1]}, missing in Tally")
		elif key not in sent_by:
			diffs.append(f"stock {label(found_by[key][0])}: not sent, Tally has {found_by[key][1]}")
		elif sent_by[key][1] != found_by[key][1]:
			diffs.append(
				f"stock {label(sent_by[key][0])}: sent {sent_by[key][1]}, Tally has {found_by[key][1]}"
			)
	return diffs


def shape_from_request(request_xml: str) -> VoucherShape | None:
	"""What our import message says the voucher should contain."""
	root = _parse_xml(request_xml)
	if root is None:
		return None
	vouchers = _find_all(root, "VOUCHER")
	if not vouchers:
		return None
	voucher = vouchers[0]
	shape = VoucherShape(
		party=_direct_text(voucher, "PARTYLEDGERNAME").strip(),
		voucher_type=_direct_text(voucher, "VOUCHERTYPENAME").strip(),
	)
	for child in voucher:
		name = _localname(child).upper()
		if name in LEDGER_LIST_TAGS:
			_add(
				shape.ledger_totals, _direct_text(child, "LEDGERNAME"), _amount(_direct_text(child, "AMOUNT"))
			)
		elif name in INVENTORY_LIST_TAGS:
			shape.stock_lines += 1
			_add_batches(shape.batch_totals, child)
			for allocation in child:
				if _localname(allocation).upper() == "ACCOUNTINGALLOCATIONS.LIST":
					_add(
						shape.ledger_totals,
						_direct_text(allocation, "LEDGERNAME"),
						_amount(_direct_text(allocation, "AMOUNT")),
					)
	return shape


def shape_from_export(export_xml: str, master_id: str = "") -> VoucherShape | None:
	"""
	The voucher in a by-MASTERID export, or None when the collection is empty.

	``master_id`` picks the matching voucher when an export holds several (the filter should
	leave exactly one; this is a second guard so a wrong voucher is never compared).
	"""
	root = _parse_xml(export_xml)
	if root is None:
		return None
	vouchers = [
		el
		for el in _find_all(root, "VOUCHER")
		if _direct_text(el, "MASTERID")
		and (not master_id or _direct_text(el, "MASTERID").strip() == str(master_id).strip())
	]
	if not vouchers:
		return None
	voucher = vouchers[0]
	shape = VoucherShape(
		party=_direct_text(voucher, "PARTYLEDGERNAME").strip(),
		voucher_type=_direct_text(voucher, "VOUCHERTYPENAME").strip(),
		masterid=_direct_text(voucher, "MASTERID").strip(),
		guid=_direct_text(voucher, "GUID").strip(),
		alter_id=_direct_text(voucher, "ALTERID").strip(),
		voucher_number=_direct_text(voucher, "VOUCHERNUMBER").strip(),
		is_cancelled=_direct_text(voucher, "ISCANCELLED").strip().lower() == "yes",
	)
	for child in voucher:
		name = _localname(child).upper()
		# The export lists every ledger leg under ALLLEDGERENTRIES.LIST (stock-line postings
		# included). LEDGERENTRIES.LIST is a second view of the party leg: counting it would
		# double the party.
		if name == "ALLLEDGERENTRIES.LIST":
			_add(
				shape.ledger_totals, _direct_text(child, "LEDGERNAME"), _amount(_direct_text(child, "AMOUNT"))
			)
		elif name in INVENTORY_LIST_TAGS and _direct_text(child, "STOCKITEMNAME").strip():
			# Tally exports an empty <ALLINVENTORYENTRIES.LIST> on a voucher with no stock (live,
			# a Payment): only a line with an item counts.
			shape.stock_lines += 1
			_add_batches(shape.batch_totals, child)
	return shape


def _name_key(name: str) -> str:
	"""Tally's own name match: case and runs of spaces do not count (verified live)."""
	return " ".join((name or "").split()).casefold()


def _by_name(totals: dict) -> dict:
	"""Ledger totals keyed by Tally's name match; names that are one ledger to Tally add up."""
	out: dict = {}
	for name, amount in totals.items():
		shown, total = out.get(_name_key(name), (name, Decimal(0)))
		out[_name_key(name)] = (shown, total + amount)
	return out


def compare(sent: VoucherShape, found: VoucherShape) -> list[str]:
	"""Differences between what we sent and what Tally holds; empty when they agree."""
	diffs = []
	# Tally refuses a type it does not know, so a difference here is unexpected: it is checked
	# because a rule can name a custom type (B3). An empty side has nothing to compare.
	# Names compare as Tally reads them: 'Prason Foods' is its ledger 'Prason  Foods'.
	if (
		sent.voucher_type
		and found.voucher_type
		and _name_key(sent.voucher_type) != _name_key(found.voucher_type)
	):
		diffs.append(f"voucher type: sent '{sent.voucher_type}', Tally has '{found.voucher_type}'")
	if _name_key(sent.party) != _name_key(found.party):
		diffs.append(f"party: sent '{sent.party}', Tally has '{found.party}'")
	sent_by, found_by = _by_name(sent.ledger_totals), _by_name(found.ledger_totals)
	for key in sorted(set(sent_by) | set(found_by)):
		a = sent_by.get(key)
		b = found_by.get(key)
		if a is None:
			diffs.append(f"ledger '{b[0]}': not sent, Tally has {b[1]}")
		elif b is None:
			diffs.append(f"ledger '{a[0]}': sent {a[1]}, missing in Tally")
		elif a[1] != b[1]:
			diffs.append(f"ledger '{a[0]}': sent {a[1]}, Tally has {b[1]}")
	if sent.stock_lines != found.stock_lines:
		diffs.append(f"stock lines: sent {sent.stock_lines}, Tally has {found.stock_lines}")
	if sent.batch_totals:
		diffs.extend(_compare_batches(sent.batch_totals, found.batch_totals))
	return diffs


def lookup(client, company: str, master_id: str, voucher_date: str = "") -> ReadBack:
	"""
	Export the voucher by MASTERID. FOUND (with its shape), MISSING, or UNAVAILABLE; nothing is compared.

	Tally searches only the dates it is given: with ``voucher_date`` that one day is searched
	first, and every year only when the voucher is not on it (its date was changed in Tally). MISSING
	is only ever concluded from the widest search.
	"""
	if _tally_date_or_empty(voucher_date):
		looked = _lookup_in(client, company, master_id, voucher_date, voucher_date)
		if looked.state != MISSING:
			return looked
	return _lookup_in(client, company, master_id, "", "")


def _lookup_in(client, company: str, master_id: str, from_date: str, to_date: str) -> ReadBack:
	result = client.post_xml(build_voucher_by_masterid_export_xml(company, master_id, from_date, to_date))
	if not result.ok:
		return ReadBack(
			UNAVAILABLE,
			detail=result.error or "Tally gave no usable answer",
			transient=result.error_kind == "transient",
		)
	unreadable, _notes = inspect_response(result.raw or "")
	if unreadable or not (result.raw or "").strip():
		return ReadBack(UNAVAILABLE, detail=unreadable or "empty reply")
	found = shape_from_export(result.raw, master_id)
	if found is None:
		return ReadBack(MISSING, detail=f"Tally has no voucher with MASTERID {master_id}")
	return ReadBack(FOUND, shape=found)


def read_back(
	client, company: str, master_id: str, request_xml: str, *, cancelled: bool = False, voucher_date: str = ""
) -> ReadBack:
	"""
	Export the voucher by MASTERID and judge it.

	``cancelled=True`` is the check after a cancel push: the voucher must exist and be marked
	cancelled; its contents are not compared (a cancelled voucher exports without ledger lines).
	"""
	looked = lookup(client, company, master_id, voucher_date)
	if looked.state != FOUND:
		return looked
	found = looked.shape
	if cancelled:
		if found.is_cancelled:
			return ReadBack(MATCH, shape=found)
		return ReadBack(MISMATCH, ["Tally still shows the voucher as live after the cancel"], found)
	if found.is_cancelled:
		return ReadBack(MISMATCH, ["the voucher is marked cancelled in Tally"], found)
	sent = shape_from_request(request_xml)
	if sent is None:
		return ReadBack(UNAVAILABLE, detail="could not read our own request XML", shape=found)
	diffs = compare(sent, found)
	return ReadBack(MISMATCH if diffs else MATCH, diffs, found)
