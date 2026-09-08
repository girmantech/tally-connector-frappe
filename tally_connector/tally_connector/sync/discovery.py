# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Read-only pull of Tally groups and ledgers into the mirror DocTypes."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync.mapping import make_unique_key
from tally_connector.tally_connector.sync.outbox import get_settings, is_connector_enabled
from tally_connector.tally_connector.tally_client import TallyClient
from tally_connector.tally_connector.xml_builder import (
	build_groups_collection_xml,
	build_ledgers_collection_xml,
)
from tally_connector.tally_connector.xml_reader import (
	GroupRecord,
	LedgerRecord,
	parse_groups,
	parse_ledgers,
)


def run_discovery(settings=None) -> dict:
	"""Export Tally groups then ledgers and upsert the mirror. Does not write to Tally."""
	settings = settings or get_settings()
	if not settings or not is_connector_enabled(settings):
		frappe.throw(_("Enable Tally Connector in Tally Settings first."))

	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		frappe.throw(_("Set Tally Company Name in Tally Settings."))

	client = TallyClient.from_settings(settings)
	seen_on = now_datetime()

	groups_resp = client.post_xml(build_groups_collection_xml(tally_company))
	if not groups_resp.ok:
		_record_status(settings, seen_on, f"Error: {groups_resp.error}")
		frappe.throw(_("Tally group discovery failed: {0}").format(groups_resp.error or "unknown error"))

	raw_groups = groups_resp.raw or ""
	if "GROUP" in raw_groups.upper():
		groups = parse_groups(raw_groups)
		if not groups:
			frappe.throw(_("Tally response contains GROUP tags but none could be parsed."))
	else:
		groups = parse_groups(raw_groups)

	ledgers_resp = client.post_xml(build_ledgers_collection_xml(tally_company))
	if not ledgers_resp.ok:
		_record_status(settings, seen_on, f"Error: {ledgers_resp.error}")
		frappe.throw(_("Tally ledger discovery failed: {0}").format(ledgers_resp.error or "unknown error"))

	try:
		ledgers = parse_ledgers(ledgers_resp.raw or "")
	except ValueError as exc:
		_record_status(settings, seen_on, f"Error: {exc}")
		frappe.throw(str(exc))

	group_stats = _upsert_groups(tally_company, groups, seen_on)
	ledger_stats = _upsert_ledgers(tally_company, ledgers, seen_on)

	status = (
		f"Groups {group_stats['created']}+{group_stats['updated']} "
		f"(absent {group_stats['absent']}); "
		f"Ledgers {ledger_stats['created']}+{ledger_stats['updated']} "
		f"(absent {ledger_stats['absent']})"
	)
	_record_status(settings, seen_on, status)
	return {
		"ok": True,
		"tally_company": tally_company,
		"groups": group_stats,
		"ledgers": ledger_stats,
		"last_discovery_on": str(seen_on),
		"message": status,
	}


def _record_status(settings, seen_on, status: str) -> None:
	if not settings:
		return
	if settings.meta.has_field("last_discovery_on"):
		frappe.db.set_single_value("Tally Settings", "last_discovery_on", seen_on, update_modified=False)
	if settings.meta.has_field("last_discovery_status"):
		frappe.db.set_single_value("Tally Settings", "last_discovery_status", status[:140], update_modified=False)


def _upsert_groups(tally_company: str, records: list[GroupRecord], seen_on) -> dict:
	seen_keys = set()
	created = updated = 0
	for rec in records:
		if not rec.name:
			continue
		key = make_unique_key(tally_company, rec.name)
		seen_keys.add(key)
		existing = frappe.db.get_value("Tally Group", {"unique_key": key}, "name")
		if existing:
			doc = frappe.get_doc("Tally Group", existing)
			updated += 1
		else:
			doc = frappe.new_doc("Tally Group")
			doc.unique_key = key
			created += 1
		doc.tally_company = tally_company
		doc.group_name = rec.name
		doc.parent_group = rec.parent
		doc.tally_masterid = rec.masterid
		doc.tally_guid = rec.guid
		doc.is_present = 1
		doc.last_seen_on = seen_on
		doc.save(ignore_permissions=True)

	absent = _mark_absent("Tally Group", tally_company, seen_keys)
	return {"created": created, "updated": updated, "absent": absent, "count": len(seen_keys)}


def _upsert_ledgers(tally_company: str, records: list[LedgerRecord], seen_on) -> dict:
	seen_keys = set()
	created = updated = 0
	for rec in records:
		if not rec.name:
			continue
		key = make_unique_key(tally_company, rec.name)
		seen_keys.add(key)
		existing = frappe.db.get_value("Tally Ledger", {"unique_key": key}, "name")
		if existing:
			doc = frappe.get_doc("Tally Ledger", existing)
			updated += 1
		else:
			doc = frappe.new_doc("Tally Ledger")
			doc.unique_key = key
			created += 1
		doc.tally_company = tally_company
		doc.ledger_name = rec.name
		doc.parent_group = rec.parent
		doc.tally_masterid = rec.masterid
		doc.tally_guid = rec.guid
		doc.is_billwise = 1 if rec.is_billwise else 0
		doc.gstin = rec.gstin
		doc.opening_balance = rec.opening_balance
		doc.aliases = "\n".join(rec.aliases)
		doc.is_present = 1
		doc.last_seen_on = seen_on
		doc.save(ignore_permissions=True)

	absent = _mark_absent("Tally Ledger", tally_company, seen_keys)
	return {"created": created, "updated": updated, "absent": absent, "count": len(seen_keys)}


def _mark_absent(doctype: str, tally_company: str, seen_keys: set[str]) -> int:
	stale = frappe.get_all(
		doctype,
		filters={"tally_company": tally_company, "is_present": 1},
		fields=["name", "unique_key"],
		limit=20000,
	)
	count = 0
	for row in stale:
		if row.unique_key in seen_keys:
			continue
		frappe.db.set_value(doctype, row.name, "is_present", 0, update_modified=False)
		count += 1
	return count
