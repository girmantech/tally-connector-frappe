# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A stand-in for a TallyPrime XML gateway, usable in place of ``requests.post``.

Why this exists: every interesting behaviour in the connector lives in the interaction
between a hook, a queue, a scheduler and a remote endpoint. Testing that for real needs
TallyPrime, Windows and a tunnel, so in practice it never gets tested. This double gives
the same observable behaviours -- CREATED, ALTERED on remount, LINEERROR, tunnel offline,
auth rejection, timeouts -- with no Tally, no Windows and no tunnel.

It deliberately models the behaviours the connector *depends on*, not all of Tally:

* REMOTEID is the identity of a voucher. Re-posting the same REMOTEID alters the existing
  voucher and returns ALTERED=1 with the same id, even when ACTION="Create". This is the
  idempotency law the outbox relies on.
* A single-voucher import returns LASTVCHID; a master import returns LASTMASTERID.
* Posting a voucher against a ledger Tally does not know produces LINEERROR, not a
  transport error. (Enable with ``strict_ledgers=True``.)

Usage::

    tally = FakeTally(company="Test Co")
    with patch("...tally_client.requests.post", tally):
        result = client.post_xml(xml)
"""

from __future__ import annotations

import requests
from lxml import etree

NGROK_OFFLINE_HTML = """<!DOCTYPE html>
<html lang="en-US">
  <head><meta name="author" content="ngrok"></head>
  <body>The endpoint xyz.ngrok-free.app is offline. (ERR_NGROK_3200)</body>
</html>"""


class FakeResponse:
	"""The subset of ``requests.Response`` that TallyClient touches."""

	def __init__(self, status_code: int, text: str):
		self.status_code = status_code
		self.text = text

	@property
	def content(self) -> bytes:
		return (self.text or "").encode("utf-8")


class FakeTally:
	def __init__(self, company: str = "Test Co", strict_ledgers: bool = False):
		self.company = company
		self.strict_ledgers = strict_ledgers
		# Companies Tally reports as loaded (ListOfCompanies). The working company is always one.
		self.loaded_companies: list[str] = [company]

		# remote_id -> {"id", "cancelled", "amount", "date", "party"}
		self.vouchers: dict[str, dict] = {}
		# ledger name -> {"id", "parent", "gstin", "is_billwise", "aliases", "opening_balance"}
		self.ledgers: dict[str, dict] = {}
		# group name -> {"id", "parent"}
		self.groups: dict[str, dict] = {}
		# godown name -> {"id", "parent"}. Tally always has its default godown.
		self.godowns: dict[str, dict] = {"Main Location": {"id": "99", "parent": "\x04 Primary"}}

		# Captured calls, for asserting on what the client actually sent.
		self.requests: list[dict] = []

		# Failure injection. Set one of these to simulate the environment misbehaving.
		self.offline = False
		self.raise_timeout = False
		self.raise_connection_error = False
		self.force_status: int | None = None
		self.redirect_to: str | None = None

		# Ledger names Tally silently leaves out of a stored voucher while still answering
		# CREATED 1 (seen live with a Cash ledger). Read-back must catch it.
		self.drop_ledgers: set[str] = set()
		# If set, the by-MASTERID voucher export returns this text instead (truncated / garbage replies).
		self.voucher_export_override: str | None = None
		# Answer a cancel with ALTERED 1 but leave the voucher live (to prove the cancel is checked).
		self.ignore_cancel = False

		self._next_id = 1000

	# ---------------------------------------------------------------- helpers

	def seed_ledger(
		self,
		name: str,
		parent: str = "Sundry Debtors",
		*,
		gstin: str = "",
		is_billwise: bool = False,
		aliases: list[str] | tuple[str, ...] | None = None,
		opening_balance: float = 0,
		masterid: str | None = None,
	) -> None:
		"""Pretend this ledger already exists in the Tally company."""
		self._next_id += 1
		self.ledgers[name] = {
			"id": masterid or str(self._next_id),
			"parent": parent,
			"gstin": gstin,
			"is_billwise": is_billwise,
			"aliases": list(aliases or []),
			"opening_balance": opening_balance,
		}
		if parent and parent not in self.groups:
			self.seed_group(parent)

	def seed_group(self, name: str, parent: str = "") -> None:
		if name in self.groups:
			return
		self._next_id += 1
		self.groups[name] = {"id": str(self._next_id), "parent": parent}

	def voucher_count(self, include_cancelled: bool = True) -> int:
		if include_cancelled:
			return len(self.vouchers)
		return len([v for v in self.vouchers.values() if not v["cancelled"]])

	def _new_id(self) -> str:
		self._next_id += 1
		return str(self._next_id)

	# ------------------------------------------------------------ entry point

	def __call__(self, url, data=None, headers=None, timeout=None, allow_redirects=None, **kwargs):
		body = data.decode("utf-8") if isinstance(data, bytes) else (data or "")
		self.requests.append(
			{
				"url": url,
				"body": body,
				"headers": dict(headers or {}),
				"timeout": timeout,
				"allow_redirects": allow_redirects,
			}
		)

		if self.raise_timeout:
			raise requests.Timeout("simulated read timeout")
		if self.raise_connection_error:
			raise requests.ConnectionError("simulated connection refused")
		if self.redirect_to:
			return FakeResponse(302, f'<html><body>moved to {self.redirect_to}</body></html>')
		if self.offline:
			return FakeResponse(404, NGROK_OFFLINE_HTML)
		if self.force_status:
			return FakeResponse(self.force_status, f"<html><body>HTTP {self.force_status}</body></html>")

		return self._handle(body)

	# ------------------------------------------------------------- dispatching

	def _handle(self, body: str) -> FakeResponse:
		root = _parse(body)
		if root is None:
			return FakeResponse(200, "<ENVELOPE><BODY>Unparseable request</BODY></ENVELOPE>")

		request_type = _text(root, "TALLYREQUEST").lower()
		if request_type.startswith("export"):
			return self._export(root)
		if "import" in request_type:
			return self._import(root)

		return FakeResponse(200, "<ENVELOPE><BODY>Unknown request</BODY></ENVELOPE>")

	def _export(self, root) -> FakeResponse:
		coll_id = (_text(root, "ID") or "").strip().lower()
		coll_type = ""
		for coll in _find(root, "COLLECTION"):
			coll_type = (_text(coll, "TYPE") or "").strip().lower()
			if coll_type:
				break

		if coll_id in {"ledgers", "list of ledgers", "ledger"} or coll_type == "ledger":
			return self._export_ledgers()
		if coll_id in {"groups", "list of groups", "group"} or coll_type == "group":
			return self._export_groups()
		if coll_type == "godown":
			return self._export_godowns()
		if coll_id == "listofcompanies" or coll_type == "company":
			return self._export_companies()
		if coll_id == "erpnextreadback":
			return self._export_voucher_by_masterid(root)

		return FakeResponse(
			200,
			"<ENVELOPE><BODY><DATA>"
			f"<CURRENTCOMPANY>{self.company}</CURRENTCOMPANY>"
			"</DATA></BODY></ENVELOPE>",
		)

	def _export_ledgers(self) -> FakeResponse:
		parts = []
		for name, rec in self.ledgers.items():
			billwise = "Yes" if rec.get("is_billwise") else "No"
			gstin = rec.get("gstin") or ""
			opening = rec.get("opening_balance") or 0
			aliases = rec.get("aliases") or []
			alias_xml = ""
			if aliases:
				names = "".join(f"<NAME>{_xml(a)}</NAME>" for a in aliases)
				alias_xml = f"<LANGUAGENAME.LIST><NAME.LIST>{names}</NAME.LIST></LANGUAGENAME.LIST>"
			parts.append(
				f'<LEDGER NAME="{_xml(name)}">'
				f"<NAME>{_xml(name)}</NAME>"
				f"<PARENT>{_xml(rec.get('parent') or '')}</PARENT>"
				f"<MASTERID>{_xml(str(rec.get('id') or ''))}</MASTERID>"
				f"<ISBILLWISEON>{billwise}</ISBILLWISEON>"
				f"<PARTYGSTIN>{_xml(gstin)}</PARTYGSTIN>"
				f"<OPENINGBALANCE>{opening}</OPENINGBALANCE>"
				f"<TAXTYPE>{_xml(rec.get('tax_type') or 'Others')}</TAXTYPE>"
				f"<GSTDUTYHEAD>{_xml(rec.get('gst_duty_head') or '')}</GSTDUTYHEAD>"
				f"{alias_xml}"
				f"</LEDGER>"
			)
		body = "".join(parts)
		return FakeResponse(
			200,
			f"<ENVELOPE><BODY><DATA><COLLECTION>{body}</COLLECTION></DATA></BODY></ENVELOPE>",
		)

	def _export_companies(self) -> FakeResponse:
		"""Shape of a real TallyPrime 7.1 ListOfCompanies reply, incl. the CMPINFO count node
		(tally_connector docs/method/artifacts/mc6_list_companies_response.xml)."""
		rows = "".join(
			f'<COMPANY NAME="{_xml(name)}" RESERVEDNAME=""><NAME TYPE="String">{_xml(name)}</NAME></COMPANY>'
			for name in self.loaded_companies
		)
		return FakeResponse(
			200,
			"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY>"
			"<DESC><CMPINFO><COMPANY>0</COMPANY></CMPINFO></DESC>"
			f"<DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>",
		)

	def _export_godowns(self) -> FakeResponse:
		parts = []
		for name, rec in self.godowns.items():
			parts.append(
				f'<GODOWN NAME="{_xml(name)}">'
				f"<PARENT>{(rec.get('parent') or '').replace(chr(4), '&#4;')}</PARENT>"
				f"<MASTERID>{_xml(str(rec.get('id') or ''))}</MASTERID>"
				f"</GODOWN>"
			)
		body = "".join(parts)
		return FakeResponse(
			200,
			"<ENVELOPE><BODY><DESC><CMPINFO><GODOWN>13</GODOWN></CMPINFO></DESC>"
			f"<DATA><COLLECTION>{body}</COLLECTION></DATA></BODY></ENVELOPE>",
		)

	def _export_groups(self) -> FakeResponse:
		parts = []
		for name, rec in self.groups.items():
			parts.append(
				f'<GROUP NAME="{_xml(name)}">'
				f"<NAME>{_xml(name)}</NAME>"
				f"<PARENT>{_xml(rec.get('parent') or '')}</PARENT>"
				f"<MASTERID>{_xml(str(rec.get('id') or ''))}</MASTERID>"
				f"</GROUP>"
			)
		body = "".join(parts)
		return FakeResponse(
			200,
			f"<ENVELOPE><BODY><DATA><COLLECTION>{body}</COLLECTION></DATA></BODY></ENVELOPE>",
		)

	def _import(self, root) -> FakeResponse:
		company = _text(root, "SVCURRENTCOMPANY")
		if company and company != self.company:
			return _import_result(errors=1, line_errors=[f"Company '{company}' is not open in Tally"])

		vouchers = _find(root, "VOUCHER")
		if vouchers:
			return self._import_voucher(vouchers[0])

		ledgers = _find(root, "LEDGER")
		if ledgers:
			return self._import_ledger(ledgers[0])

		return _import_result(errors=1, line_errors=["Nothing recognisable to import"])

	# --------------------------------------------------------------- vouchers

	def _import_voucher(self, voucher) -> FakeResponse:
		remote_id = _attr(voucher, "REMOTEID")
		action = (_attr(voucher, "ACTION") or _attr(voucher, "Action") or "Create").lower()

		if action == "cancel":
			# Live (A4.1): Tally finds the voucher to cancel by the REMOTEID it was posted
			# with. A MASTERID alone is not a key; without a known REMOTEID the import fails with
			# this exception (and a DATE would have created an empty cancelled voucher).
			target = remote_id if remote_id and remote_id in self.vouchers else None
			if target is None:
				return _import_result(exceptions=1, line_errors=["The date 0-0-0 is Out of Range!"])
			existing = self.vouchers[target]
			if self.ignore_cancel:
				return _import_result(altered=1, last_vch_id=existing["id"])
			existing["cancelled"] = True
			# Tally reports a cancellation as an alteration of the existing voucher.
			return _import_result(altered=1, last_vch_id=existing["id"])

		if self.strict_ledgers:
			missing = [
				name
				for name in (_text(el, "LEDGERNAME") for el in _find(voucher, "ALLLEDGERENTRIES.LIST"))
				if name and name not in self.ledgers
			]
			if missing:
				return _import_result(
					errors=1,
					line_errors=[f"Could not find Ledger '{name}'" for name in missing],
				)

		lines, items = self._voucher_lines(voucher)
		record = {
			"party": _text(voucher, "PARTYLEDGERNAME"),
			"date": _text(voucher, "DATE"),
			"amount": _text(voucher, "AMOUNT"),
			"cancelled": False,
			"ledger_lines": lines,
			"stock_items": items,
			"batches": self._voucher_batches(voucher),
		}

		# The idempotency law: a known REMOTEID alters, it does not duplicate.
		if remote_id and remote_id in self.vouchers:
			existing = self.vouchers[remote_id]
			existing.update(record)
			existing["cancelled"] = False
			existing["alter_id"] = self._new_id()
			return _import_result(altered=1, last_vch_id=existing["id"])

		record["id"] = self._new_id()
		record["alter_id"] = self._new_id()
		key = remote_id or f"_anon_{record['id']}"
		self.vouchers[key] = record
		return _import_result(created=1, last_vch_id=record["id"])

	def _voucher_lines(self, voucher) -> tuple[list[tuple[str, str]], list[str]]:
		"""Ledger legs (stock-line postings included) and stock items of a posted voucher, as Tally would store them."""
		lines, items = [], []
		for child in voucher:
			name = _localname(child).upper()
			if name in {"LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST"}:
				lines.append((_text_direct(child, "LEDGERNAME"), _text_direct(child, "AMOUNT")))
			elif name in {"ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"}:
				items.append(_text_direct(child, "STOCKITEMNAME"))
				for allocation in child:
					if _localname(allocation).upper() == "ACCOUNTINGALLOCATIONS.LIST":
						lines.append((_text_direct(allocation, "LEDGERNAME"), _text_direct(allocation, "AMOUNT")))
		lines = [(ledger, amount) for ledger, amount in lines if ledger not in self.drop_ledgers]
		return lines, items

	def _voucher_batches(self, voucher) -> dict[int, str]:
		"""Export XML of each stock line's batches, as Tally stores them: no name means Primary Batch."""
		stored, position = {}, 0
		for child in voucher:
			if _localname(child).upper() not in {"ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"}:
				continue
			stored[position] = "".join(
				"<BATCHALLOCATIONS.LIST>"
				f"<GODOWNNAME>{_xml(_text_direct(el, 'GODOWNNAME'))}</GODOWNNAME>"
				f"<BATCHNAME>{_xml(_text_direct(el, 'BATCHNAME') or 'Primary Batch')}</BATCHNAME>"
				f"<AMOUNT>{_xml(_text_direct(el, 'AMOUNT'))}</AMOUNT>"
				"</BATCHALLOCATIONS.LIST>"
				for el in child
				if _localname(el).upper() == "BATCHALLOCATIONS.LIST"
			)
			position += 1
		return stored

	def _export_voucher_by_masterid(self, root) -> FakeResponse:
		"""Shape of the live TallyPrime 7.1 export (POC Test Company, Purchase voucher 68, 2026-11-01)."""
		if self.voucher_export_override is not None:
			return FakeResponse(200, self.voucher_export_override)
		formula = " ".join(el.text or "" for el in _find(root, "SYSTEM"))
		wanted = formula.split("=")[-1].strip() if "=" in formula else ""
		found = next((rec for rec in self.vouchers.values() if rec["id"] == wanted), None)
		rows = ""
		if found is not None:
			guid = f"FAKE-COMPANY-GUID-{int(found['id']):08x}"
			cancelled = found["cancelled"]
			ledger_xml = ""
			if not cancelled:
				for ledger, amount in found.get("ledger_lines", []):
					ledger_xml += (
						"<ALLLEDGERENTRIES.LIST>"
						f"<LEDGERNAME>{_xml(ledger)}</LEDGERNAME><AMOUNT>{_xml(amount)}</AMOUNT>"
						"</ALLLEDGERENTRIES.LIST>"
					)
			stock_xml = "".join(
				f"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>{_xml(item)}</STOCKITEMNAME>"
				f"{found.get('batches', {}).get(position, '')}</ALLINVENTORYENTRIES.LIST>"
				for position, item in enumerate([] if cancelled else found.get("stock_items", []))
			) or "<ALLINVENTORYENTRIES.LIST> </ALLINVENTORYENTRIES.LIST>"  # live: empty placeholder when no stock
			rows = (
				f'<VOUCHER REMOTEID="{guid}" VCHTYPE="Purchase">'
				f"<GUID>{guid}</GUID>"
				f"<PARTYLEDGERNAME>{'' if cancelled else _xml(found['party'])}</PARTYLEDGERNAME>"
				f"<VOUCHERNUMBER>{found['id']}</VOUCHERNUMBER>"
				f"<ISCANCELLED>{'Yes' if cancelled else 'No'}</ISCANCELLED>"
				f"<ALTERID TYPE=\"Number\"> {found['alter_id']}</ALTERID>"
				f"<MASTERID TYPE=\"Number\"> {found['id']}</MASTERID>"
				f"{stock_xml}{ledger_xml}"
				"</VOUCHER>"
			)
		return FakeResponse(
			200,
			"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY>"
			f"<DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>",
		)

	# ---------------------------------------------------------------- masters

	def _import_ledger(self, ledger) -> FakeResponse:
		new_name = _text(ledger, "NAME")
		if not new_name:
			return _import_result(errors=1, line_errors=["Ledger NAME is required"])

		# Tally finds a ledger by the NAME *attribute* (current name). A child OLDNAME
		# is ignored. Alter of a name that does not exist creates a new ledger.
		lookup = (_attr(ledger, "NAME") or "").strip() or new_name
		parent = _text(ledger, "PARENT")
		gstin = _text(ledger, "PARTYGSTIN") or _text(ledger, "GSTIN")

		if lookup in self.ledgers:
			rec = self.ledgers[lookup]
			if parent:
				rec["parent"] = parent
			if gstin:
				rec["gstin"] = gstin
			if new_name != lookup:
				del self.ledgers[lookup]
				self.ledgers[new_name] = rec
			return _import_result(altered=1, last_master_id=rec["id"])

		if new_name in self.ledgers:
			# Repeat Create/Alter of the current name: Tally alters in place (reparent).
			if parent:
				self.ledgers[new_name]["parent"] = parent
			return _import_result(altered=1, last_master_id=self.ledgers[new_name]["id"])

		self.ledgers[new_name] = {
			"id": self._new_id(),
			"parent": parent,
			"gstin": gstin,
			"is_billwise": (_text(ledger, "ISBILLWISEON") or "").lower() in {"yes", "true", "1"},
			"aliases": [],
			"opening_balance": 0,
		}
		if parent and parent not in self.groups:
			self.seed_group(parent)
		return _import_result(created=1, last_master_id=self.ledgers[new_name]["id"])


# ------------------------------------------------------------------ XML utils


def _parse(raw: str):
	if not raw or not raw.strip():
		return None
	parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
	try:
		return etree.fromstring(raw.encode("utf-8", errors="replace"), parser=parser)
	except etree.XMLSyntaxError:
		return None


def _localname(element) -> str:
	tag = element.tag
	if not isinstance(tag, str):
		return ""
	return tag.rsplit("}", 1)[-1]


def _find(root, tag: str) -> list:
	if root is None:
		return []
	want = tag.upper()
	return [el for el in root.iter() if _localname(el).upper() == want]


def _text(root, tag: str) -> str:
	found = _find(root, tag)
	if not found:
		return ""
	return "".join(found[0].itertext()).strip()


def _text_direct(element, tag: str) -> str:
	for child in element:
		if _localname(child).upper() == tag.upper():
			return "".join(child.itertext()).strip()
	return ""


def _attr(element, name: str) -> str:
	for key, value in element.attrib.items():
		if key.rsplit("}", 1)[-1].upper() == name.upper():
			return value
	return ""


def _xml(value) -> str:
	return (
		str(value or "")
		.replace("&", "&amp;")
		.replace("<", "&lt;")
		.replace(">", "&gt;")
		.replace('"', "&quot;")
	)


def _import_result(
	*,
	created: int = 0,
	altered: int = 0,
	errors: int = 0,
	exceptions: int = 0,
	line_errors: list[str] | None = None,
	last_vch_id: str = "",
	last_master_id: str = "",
) -> FakeResponse:
	parts = [
		f"<CREATED>{created}</CREATED>",
		f"<ALTERED>{altered}</ALTERED>",
		f"<ERRORS>{errors}</ERRORS>",
		f"<EXCEPTIONS>{exceptions}</EXCEPTIONS>",
	]
	if last_vch_id:
		parts.append(f"<LASTVCHID>{last_vch_id}</LASTVCHID>")
	if last_master_id:
		parts.append(f"<LASTMASTERID>{last_master_id}</LASTMASTERID>")
	for message in line_errors or []:
		parts.append(f"<LINEERROR>{message}</LINEERROR>")

	body = "".join(parts)
	return FakeResponse(
		200,
		f"<ENVELOPE><BODY><DATA><IMPORTRESULT>{body}</IMPORTRESULT></DATA></BODY></ENVELOPE>",
	)
