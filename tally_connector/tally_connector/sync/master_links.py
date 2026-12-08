# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Link-or-create for masters.

Before the connector creates a Supplier, Customer, Item, UOM or Item Group in Tally, it looks the
name up in that Tally company. Most businesses come to the connector with years of masters
already in Tally, often imported into ERPNext from there, and creating them again would make
duplicates (or, for a name Tally already holds, alter the accountant's master).

* Found, and of the right kind: the Sync Log is marked Synced as **Linked**. Nothing is written
  to Tally, and the connector never alters a linked master afterwards; it belongs to Tally.
* Found, but unusable (a party name that is an expense ledger, an item counted in another unit,
  an item without batches for a batch item): Failed, with what to change.
* Not found: a party whose GSTIN Tally holds under another name is refused as a likely
  duplicate. Otherwise Tally Settings > Create Missing Masters decides: always, never, or only
  for masters created in ERPNext on or after a date (older ones came from Tally, so a miss means
  the name differs there).
* No usable answer: the row waits. "Could not tell" is never read as "absent", because an
  unknown or unloaded company answers exactly like a missing master (verified live).

Runs in the worker, under the per-company push lock, so two documents needing the same new
master look it up one after the other and only the first can create it.
"""

from __future__ import annotations

from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import cint, getdate

from tally_connector.tally_connector.tally_client import ERROR_TRANSIENT
from tally_connector.tally_connector.xml_builder import build_ledgers_by_gstin_xml, build_master_lookup_xml
from tally_connector.tally_connector.xml_reader import (
	MasterRecord,
	is_not_found_reply,
	parse_ledgers,
	parse_master_object,
)

ALWAYS = "Always"
CREATE_FROM_DATE = "Only masters created on or after a date"
NEVER = "Never"

LINKED = "Linked"

PARTY_GROUPS = ("Sundry Creditors", "Sundry Debtors")
MAX_GROUP_DEPTH = 20

# ERPNext master → (Tally master type, payload key holding the name it has in Tally)
MASTER_TYPES = {
	"Supplier": ("Ledger", "ledger_name"),
	"Customer": ("Ledger", "ledger_name"),
	"Item": ("StockItem", "item_name"),
	"UOM": ("Unit", "unit_name"),
	"Item Group": ("StockGroup", "group_name"),
}

# Outcomes of resolve()
LINK = "link"
CREATE = "create"
WAIT = "wait"
HOLD = "hold"
REFUSE = "refuse"


@dataclass
class Outcome:
	state: str
	message: str = ""
	record: MasterRecord | None = None
	transient: bool = False
	depends_on: tuple[str, ...] = ()


def same_name(a: str, b: str) -> bool:
	"""Tally's own name match: case and runs of spaces do not count (verified live)."""
	return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


def still_linked(existing_log, intended_name: str) -> bool | None:
	"""
	For a payload builder. None: not a linked master, carry on as before. True: linked under this same
	name, nothing to push (a linked master is never altered). False: the name ERPNext wants changed,
	so it is looked up again like a new master.
	"""
	link = link_of(existing_log)
	if not link:
		return None
	if existing_log.status != "Synced":
		return False
	return same_name(link.get("looked_up_as") or link.get("tally_name"), intended_name)


def link_of(log) -> dict:
	"""The link block a Linked Sync Log carries, else {}."""
	if not log:
		return {}
	try:
		payload = frappe.parse_json(log.payload) or {}
	except Exception:
		return {}
	link = payload.get("link") if isinstance(payload, dict) else None
	return link if isinstance(link, dict) and link.get("origin") == LINKED else {}


def linked_name(doctype: str, name: str) -> str:
	"""Tally's own name for a master linked in the current company, else ""."""
	from tally_connector.tally_connector.sync import routing
	from tally_connector.tally_connector.sync.outbox import DIRECTION_ERP_TO_TALLY

	row = frappe.db.get_value(
		"Tally Sync Log",
		{
			"reference_doctype": doctype,
			"reference_name": name,
			"direction": DIRECTION_ERP_TO_TALLY,
			"status": "Synced",
			**routing.log_filter(),
		},
		["name", "payload"],
		as_dict=True,
	)
	return (link_of(row).get("tally_name") or "") if row else ""


def resolve(client, settings, log, payload: dict) -> Outcome:
	doctype = log.reference_doctype
	tally_type, name_key = MASTER_TYPES[doctype]
	company = (settings.tally_company or "").strip()
	wanted = (payload.get(name_key) or "").strip()

	found = _lookup(client, company, tally_type, wanted)
	if found.state != LINK:
		if found.state != CREATE:
			return found
		return _when_absent(client, settings, log, payload, company, tally_type, wanted)

	record = found.record
	problem = _unusable(client, company, doctype, log.reference_name, payload, record)
	if problem:
		return problem
	return found


def _lookup(client, company: str, tally_type: str, name: str) -> Outcome:
	"""LINK with the record, CREATE when absent (company not yet confirmed), HOLD or REFUSE."""
	result = client.post_xml(build_master_lookup_xml(company, tally_type, name))
	raw = result.raw or ""
	if result.ok:
		record = parse_master_object(raw, tally_type)
		return Outcome(LINK, record=record) if record else Outcome(CREATE)
	if is_not_found_reply(raw):
		return Outcome(CREATE)
	return _no_answer(result, _("Could not look up {0} '{1}' in Tally").format(tally_type, name))


def _no_answer(result, what: str) -> Outcome:
	from tally_connector.tally_connector.sync.errors import classify_failure, consumes_attempt_budget

	kind = classify_failure(result)
	message = f"{what}: {result.error or _('no usable answer')}"
	if not consumes_attempt_budget(kind):
		return Outcome(HOLD, message=message, transient=True)
	return Outcome(REFUSE, message=message)


def _when_absent(client, settings, log, payload: dict, company: str, tally_type: str, wanted: str) -> Outcome:
	loaded = client._check_company_loaded(company)
	if not loaded.ok:
		# The empty answer may only mean the company is not open in Tally.
		return Outcome(
			HOLD,
			message=_("Not creating {0} '{1}' yet: {2}").format(tally_type, wanted, loaded.error),
			# Only an unreachable gateway opens the circuit; a company not open in Tally holds this row alone.
			transient=loaded.error_kind == ERROR_TRANSIENT,
		)

	doctype = log.reference_doctype
	if tally_type == "Ledger":
		duplicate = _ledger_with_gstin(client, company, (payload.get("gstin") or "").strip())
		if duplicate is not None and duplicate.state != CREATE:
			return duplicate

	allowed, why = may_create(settings, doctype, log.reference_name)
	if not allowed:
		return Outcome(REFUSE, message=why.format(tally_type=tally_type, name=wanted, company=company))

	waiting = _queue_requirements(payload)
	if waiting:
		return Outcome(WAIT, depends_on=tuple(waiting))
	return Outcome(CREATE)


def _ledger_with_gstin(client, company: str, gstin: str) -> Outcome | None:
	if not gstin:
		return None
	result = client.post_xml(build_ledgers_by_gstin_xml(company, gstin))
	if not result.ok:
		return _no_answer(result, _("Could not check GSTIN {0} in Tally").format(gstin))
	try:
		holders = [rec.name for rec in parse_ledgers(result.raw or "")]
	except ValueError as exc:
		return Outcome(
			REFUSE, message=_("Could not read Tally's ledgers for GSTIN {0}: {1}").format(gstin, str(exc))
		)
	if not holders:
		return Outcome(CREATE)
	return Outcome(
		REFUSE,
		message=_(
			"Not created in Tally: GSTIN {0} is already on Tally ledger {1}. If that is this party, "
			"set its Tally Ledger Name to that ledger and retry."
		).format(gstin, ", ".join(f"'{name}'" for name in holders)),
	)


def may_create(settings, doctype: str, name: str) -> tuple[bool, str]:
	policy = (settings.get("create_missing_masters") or ALWAYS).strip()
	if policy == NEVER:
		return False, _(
			"{tally_type} '{name}' is not in Tally company '{company}', and Tally Settings does not let "
			"the connector create masters. Create it in Tally, or set the Tally name on the ERPNext record, "
			"then retry."
		)
	if policy == CREATE_FROM_DATE:
		cutoff = settings.get("create_masters_from")
		created = frappe.db.get_value(doctype, name, "creation")
		if not cutoff or not created or getdate(created) < getdate(cutoff):
			return False, _(
				"{tally_type} '{name}' is not in Tally company '{company}'. It was in ERPNext before {cutoff}, "
				"so it most likely came from Tally under another name and is not created again. Set its "
				"name in Tally on the ERPNext record, then retry."
			).replace("{cutoff}", str(cutoff or "?"))
	return True, ""


def _queue_requirements(payload: dict) -> list[str]:
	"""Masters a new master needs in Tally first (an Item's unit and group). Linked or Synced ones need nothing."""
	from tally_connector.tally_connector.sync.outbox import queue_dependency
	from tally_connector.tally_connector.sync.stock_masters import sync_item_group, sync_uom

	sync_fns = {"UOM": sync_uom, "Item Group": sync_item_group}
	waiting = []
	for doctype, name in payload.get("requires") or []:
		log_name = queue_dependency(doctype, name, sync_fns[doctype])
		if log_name:
			waiting.append(log_name)
	return waiting


def _unusable(
	client, company: str, doctype: str, name: str, payload: dict, record: MasterRecord
) -> Outcome | None:
	if doctype in ("Supplier", "Customer"):
		chain = _group_chain(client, company, record.parent)
		if isinstance(chain, Outcome):
			return chain
		if not any(group.casefold() == party.casefold() for group in chain for party in PARTY_GROUPS):
			return Outcome(
				REFUSE,
				message=_(
					"Tally ledger '{0}' is under {1}, not under Sundry Creditors or Sundry Debtors, so it cannot "
					"be {2} {3}'s ledger. Set a different Tally Ledger Name on the {2}."
				).format(record.name, " > ".join(chain) or _("Primary"), doctype, name),
			)
	if doctype == "Item":
		unit = (payload.get("base_unit") or "").strip()
		if unit and record.base_unit and not same_name(unit, record.base_unit):
			return Outcome(
				REFUSE,
				message=_(
					"Tally stock item '{0}' is counted in '{1}', but Item {2} is in '{3}'. Set the UOM's Tally "
					"Unit Name, or correct the Item, then retry."
				).format(record.name, record.base_unit, name, unit),
			)
		if cint(payload.get("has_batch_no")) and not record.is_batchwise:
			return Outcome(
				REFUSE,
				message=_(
					"Item {0} has batches in ERPNext, but Tally stock item '{1}' does not maintain batches. "
					"Turn on Maintain in Batches for it in Tally, then retry."
				).format(name, record.name),
			)
	return None


def _group_chain(client, company: str, parent: str) -> list[str] | Outcome:
	"""The ledger's groups, nearest first, read from Tally (Sundry Creditors itself sits under Current Liabilities)."""
	chain: list[str] = []
	group = (parent or "").strip()
	while group and len(chain) < MAX_GROUP_DEPTH:
		chain.append(group)
		if any(group.casefold() == party.casefold() for party in PARTY_GROUPS):
			return chain
		result = client.post_xml(build_master_lookup_xml(company, "Group", group))
		if not result.ok:
			return _no_answer(result, _("Could not read Tally group '{0}'").format(group))
		record = parse_master_object(result.raw or "", "Group")
		group = record.parent if record else ""
	return chain


def link_block(record: MasterRecord, looked_up_as: str) -> dict:
	return {
		"origin": LINKED,
		"looked_up_as": looked_up_as,
		"tally_name": record.name,
		"tally_parent": record.parent,
		"tally_guid": record.guid,
		"tally_masterid": record.masterid,
		"tally_base_unit": record.base_unit,
		"tally_is_batchwise": int(record.is_batchwise),
	}
