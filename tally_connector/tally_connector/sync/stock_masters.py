# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Sync ERPNext UOM / Item Group / Item as Tally Unit / Stock Group / Stock Item. Still one company."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint

from tally_connector.tally_connector.sync import routing
from tally_connector.tally_connector.sync.master_links import linked_name, still_linked
from tally_connector.tally_connector.sync.outbox import (
	DIRECTION_ERP_TO_TALLY,
	MappingError,
	enqueue_process_sync_log,
	find_log,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	is_rule_enabled,
	mark_failed,
	not_needed_yet,
	queue_dependency,
	set_source_fields,
)
from tally_connector.tally_connector.xml_builder import (
	build_stock_group_alter_xml,
	build_stock_group_create_xml,
	build_stock_item_alter_xml,
	build_stock_item_create_xml,
	build_unit_alter_xml,
	build_unit_create_xml,
	make_stock_group_remote_id,
	make_stock_item_remote_id,
	make_unit_remote_id,
	tally_stock_group_parent,
	tally_unit_symbol,
)


def on_insert(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if not is_rule_enabled(doc.doctype, DIRECTION_ERP_TO_TALLY):
		# Opt-in (A5). A transaction that needs this master still pushes it, through
		# queue_dependency; only the push-on-every-save is off without a rule.
		return
	try:
		if doc.doctype == "UOM":
			sync_uom(doc.name, trigger="insert")
		elif doc.doctype == "Item Group":
			sync_item_group(doc.name, trigger="insert")
		elif doc.doctype == "Item":
			sync_item(doc.name, trigger="insert")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} insert sync failed")


def on_update(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if not is_rule_enabled(doc.doctype, DIRECTION_ERP_TO_TALLY):
		# Opt-in (A5). A transaction that needs this master still pushes it, through
		# queue_dependency; only the push-on-every-save is off without a rule.
		return
	try:
		if doc.doctype == "UOM":
			sync_uom(doc.name, trigger="update")
		elif doc.doctype == "Item Group":
			sync_item_group(doc.name, trigger="update")
		elif doc.doctype == "Item":
			sync_item(doc.name, trigger="update")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} update sync failed")


@routing.per_connection
def sync_uom(name: str, trigger: str = "manual") -> dict:
	waiting = not_needed_yet("UOM", name, trigger)
	if waiting:
		return waiting
	doc = frappe.get_doc("UOM", name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	existing_log_name = find_log("UOM", name)
	existing_log = frappe.get_doc("Tally Sync Log", existing_log_name) if existing_log_name else None

	try:
		payload = build_uom_payload(doc, settings, existing_log=existing_log)
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype="UOM",
			reference_name=name,
			payload={"error": error, "uom": name},
			request_xml="",
		)
		mark_failed(log_name, error, notify=trigger == "manual")
		if trigger == "manual":
			frappe.throw(error)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	if payload is None:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": existing_log.tally_guid if existing_log else "",
			"log_name": existing_log_name,
			"message": _("Already up to date in Tally. No changes to push."),
		}

	if payload["operation"] == "alter":
		request_xml = build_unit_alter_xml(
			company=payload["company"],
			unit_name=payload["unit_name"],
			remote_id=payload["remote_id"],
			old_name=payload.get("old_name") or "",
			decimal_places=payload["decimal_places"],
		)
	else:
		request_xml = build_unit_create_xml(
			company=payload["company"],
			unit_name=payload["unit_name"],
			remote_id=payload["remote_id"],
			decimal_places=payload["decimal_places"],
		)

	log_name = get_or_create_log(
		reference_doctype="UOM",
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields("UOM", name, "Pending")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	enqueue_process_sync_log(log_name, force=trigger == "manual")
	msg = _("Queued UOM for Tally Unit sync. Sync Log {0} is Pending.").format(log_name)
	if trigger in {"manual", "insert"}:
		frappe.msgprint(msg, indicator="blue", alert=True)

	return {
		"ok": True,
		"status": "Pending",
		"log_name": log_name,
		"message": msg,
		"queued": True,
	}


@routing.per_connection
def sync_item_group(name: str, trigger: str = "manual") -> dict:
	waiting = not_needed_yet("Item Group", name, trigger)
	if waiting:
		return waiting
	doc = frappe.get_doc("Item Group", name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	if not (doc.parent_item_group or "").strip():
		msg = _("Root Item Group is not synced to Tally. Child groups become top-level Stock Groups.")
		if trigger == "manual":
			frappe.msgprint(msg, indicator="blue", alert=True)
		return {"ok": True, "skipped": True, "message": msg}

	existing_log_name = find_log("Item Group", name)
	existing_log = frappe.get_doc("Tally Sync Log", existing_log_name) if existing_log_name else None

	try:
		payload = build_item_group_payload(doc, settings, existing_log=existing_log)
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype="Item Group",
			reference_name=name,
			payload={"error": error, "item_group": name},
			request_xml="",
		)
		mark_failed(log_name, error, notify=trigger == "manual")
		if trigger == "manual":
			frappe.throw(error)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	if payload is None:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": existing_log.tally_guid if existing_log else "",
			"log_name": existing_log_name,
			"message": _("Already up to date in Tally. No changes to push."),
		}

	if payload["operation"] == "alter":
		request_xml = build_stock_group_alter_xml(
			company=payload["company"],
			group_name=payload["group_name"],
			parent=payload["parent"],
			remote_id=payload["remote_id"],
			old_name=payload.get("old_name") or "",
		)
	else:
		request_xml = build_stock_group_create_xml(
			company=payload["company"],
			group_name=payload["group_name"],
			parent=payload["parent"],
			remote_id=payload["remote_id"],
		)

	log_name = get_or_create_log(
		reference_doctype="Item Group",
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields("Item Group", name, "Pending")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	enqueue_process_sync_log(log_name, force=trigger == "manual")
	msg = _("Queued Item Group for Tally Stock Group sync. Sync Log {0} is Pending.").format(log_name)
	if trigger in {"manual", "insert"}:
		frappe.msgprint(msg, indicator="blue", alert=True)

	return {
		"ok": True,
		"status": "Pending",
		"log_name": log_name,
		"message": msg,
		"queued": True,
	}


@routing.per_connection
def sync_item(name: str, trigger: str = "manual") -> dict:
	waiting = not_needed_yet("Item", name, trigger)
	if waiting:
		return waiting
	doc = frappe.get_doc("Item", name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	if not cint(doc.get("is_stock_item")):
		msg = _("Non-stock items are not synced to Tally as Stock Items.")
		if trigger == "manual":
			frappe.msgprint(msg, indicator="blue", alert=True)
		return {"ok": True, "skipped": True, "message": msg}

	if cint(doc.get("has_variants")):
		msg = _("Item templates with variants are not synced to Tally. Sync the variant items instead.")
		if trigger == "manual":
			frappe.msgprint(msg, indicator="blue", alert=True)
		return {"ok": True, "skipped": True, "message": msg}

	existing_log_name = find_log("Item", name)
	existing_log = frappe.get_doc("Tally Sync Log", existing_log_name) if existing_log_name else None

	try:
		payload = build_item_payload(doc, settings, existing_log=existing_log)
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype="Item",
			reference_name=name,
			payload={"error": error, "item": name},
			request_xml="",
		)
		mark_failed(log_name, error, notify=trigger == "manual")
		if trigger == "manual":
			frappe.throw(error)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	if payload is None:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": existing_log.tally_guid if existing_log else "",
			"log_name": existing_log_name,
			"message": _("Already up to date in Tally. No changes to push."),
		}

	if payload["operation"] == "alter":
		request_xml = build_stock_item_alter_xml(
			company=payload["company"],
			item_name=payload["item_name"],
			parent=payload["parent"],
			base_unit=payload["base_unit"],
			remote_id=payload["remote_id"],
			old_name=payload.get("old_name") or "",
			gst_hsn_code=payload.get("gst_hsn_code") or "",
			gst_applicable_from=payload.get("gst_applicable_from") or "",
			has_batch_no=payload.get("has_batch_no"),
			has_expiry_date=payload.get("has_expiry_date"),
		)
	else:
		request_xml = build_stock_item_create_xml(
			company=payload["company"],
			item_name=payload["item_name"],
			parent=payload["parent"],
			base_unit=payload["base_unit"],
			remote_id=payload["remote_id"],
			gst_hsn_code=payload.get("gst_hsn_code") or "",
			gst_applicable_from=payload.get("gst_applicable_from") or "",
			has_batch_no=payload.get("has_batch_no"),
			has_expiry_date=payload.get("has_expiry_date"),
		)

	log_name = get_or_create_log(
		reference_doctype="Item",
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields("Item", name, "Pending")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	enqueue_process_sync_log(log_name, force=trigger == "manual")
	msg = _("Queued Item for Tally Stock Item sync. Sync Log {0} is Pending.").format(log_name)
	if trigger in {"manual", "insert"}:
		frappe.msgprint(msg, indicator="blue", alert=True)

	return {
		"ok": True,
		"status": "Pending",
		"log_name": log_name,
		"message": msg,
		"queued": True,
	}


def _stored_payload(log) -> dict:
	if not log:
		return {}
	try:
		data = frappe.parse_json(log.payload) or {}
	except Exception:
		return {}
	return data if isinstance(data, dict) else {}


def _decimal_places(doc) -> int:
	return 0 if cint(doc.get("must_be_whole_number")) else 3


def build_uom_payload(doc, settings, *, existing_log=None) -> dict | None:
	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	unit_name = tally_unit_symbol(doc.name, doc.get("tally_unit_name") or "")
	if not unit_name:
		raise MappingError(_("Unit name is required to sync UOM {0} to Tally.").format(doc.name))

	decimals = _decimal_places(doc)
	remote_id = make_unit_remote_id(tally_company, doc.name)

	linked = still_linked(existing_log, unit_name)
	if linked:
		return None
	if linked is False:
		existing_log = None

	is_update = bool(existing_log and existing_log.tally_guid)
	if is_update:
		prev = _stored_payload(existing_log)
		prev_unit = (prev.get("unit_name") or "").strip()
		prev_decimals = int(prev.get("decimal_places") or 0)
		if (
			existing_log.status == "Synced"
			and prev_unit == unit_name
			and prev_decimals == decimals
		):
			return None
		if prev.get("operation") == "alter":
			old_name = (prev.get("old_name") or "").strip() or prev_unit
		else:
			old_name = prev_unit or unit_name
		return {
			"company": tally_company,
			"doctype": "UOM",
			"name": doc.name,
			"unit_name": unit_name,
			"decimal_places": decimals,
			"remote_id": remote_id,
			"operation": "alter",
			"old_name": old_name,
		}

	return {
		"company": tally_company,
		"doctype": "UOM",
		"name": doc.name,
		"unit_name": unit_name,
		"decimal_places": decimals,
		"remote_id": remote_id,
		"operation": "create",
	}


def _parent_is_root(parent_item_group: str) -> bool:
	parent = (parent_item_group or "").strip()
	if not parent:
		return True
	parent_of_parent = frappe.db.get_value("Item Group", parent, "parent_item_group")
	return not (parent_of_parent or "").strip()


def _parent_tally_name(parent_item_group: str) -> str:
	parent = (parent_item_group or "").strip()
	if not parent:
		return ""
	if _parent_is_root(parent):
		return ""
	override = ""
	if frappe.get_meta("Item Group").has_field("tally_stock_group_name"):
		override = (frappe.db.get_value("Item Group", parent, "tally_stock_group_name") or "").strip()
	return override or parent


def build_item_group_payload(doc, settings, *, existing_log=None) -> dict | None:
	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	group_name = (doc.get("tally_stock_group_name") or doc.name or "").strip()
	if not group_name:
		raise MappingError(_("Stock Group name is required to sync Item Group {0} to Tally.").format(doc.name))

	parent = tally_stock_group_parent(
		_parent_tally_name(doc.parent_item_group),
		parent_is_root=False,
	)
	remote_id = make_stock_group_remote_id(tally_company, doc.name)

	linked = still_linked(existing_log, group_name)
	if linked:
		return None
	if linked is False:
		existing_log = None

	is_update = bool(existing_log and existing_log.tally_guid)
	if is_update:
		# parent is only truthy when parent_item_group is set and is not itself root (see
		# _parent_tally_name), so that alone tells us whether the parent group needs to exist
		# in Tally as its own Stock Group before this one can reference it.
		depends_on_logs = (
			[d for d in [queue_dependency("Item Group", doc.parent_item_group, sync_item_group)] if d] if parent else []
		)
		prev = _stored_payload(existing_log)
		prev_group = (prev.get("group_name") or "").strip()
		prev_parent = (prev.get("parent") or "").strip()
		if (
			existing_log.status == "Synced"
			and prev_group == group_name
			and prev_parent == parent
		):
			return None
		if prev.get("operation") == "alter":
			old_name = (prev.get("old_name") or "").strip() or prev_group
		else:
			old_name = prev_group or group_name
		return {
			"company": tally_company,
			"doctype": "Item Group",
			"name": doc.name,
			"group_name": group_name,
			"parent": parent,
			"remote_id": remote_id,
			"operation": "alter",
			"old_name": old_name,
			"depends_on_logs": depends_on_logs,
		}

	return {
		"company": tally_company,
		"doctype": "Item Group",
		"name": doc.name,
		"group_name": group_name,
		"parent": parent,
		"remote_id": remote_id,
		"operation": "create",
		# Queued only if Tally does not hold this group already (sync/master_links.py).
		"requires": [["Item Group", doc.parent_item_group]] if parent else [],
	}


def _stock_group_tally_name(item_group: str) -> str:
	"""Tally Stock Group for this Item. Empty = Tally primary (I1). Root Item Group → empty."""
	group = (item_group or "").strip()
	if not group:
		return ""
	parent = frappe.db.get_value("Item Group", group, "parent_item_group")
	if not (parent or "").strip():
		return ""
	override = ""
	if frappe.get_meta("Item Group").has_field("tally_stock_group_name"):
		override = (frappe.db.get_value("Item Group", group, "tally_stock_group_name") or "").strip()
	return override or group


def _item_base_unit(stock_uom: str) -> str:
	uom = (stock_uom or "").strip()
	if not uom:
		return ""
	override = ""
	if frappe.get_meta("UOM").has_field("tally_unit_name"):
		override = (frappe.db.get_value("UOM", uom, "tally_unit_name") or "").strip()
	return tally_unit_symbol(uom, override)


def resolve_stock_item(item_code: str) -> tuple[str, str]:
	"""(Tally Stock Item name, Tally base unit) ERPNext intends for this Item -- same rules as the master push."""
	doc = frappe.get_cached_doc("Item", item_code)
	# An item linked to a stock item Tally already held goes by Tally's own name.
	item_name = linked_name("Item", item_code) or (doc.get("tally_stock_item_name") or doc.item_name or doc.name or "").strip()
	return item_name, _item_base_unit(doc.stock_uom)


def build_item_payload(doc, settings, *, existing_log=None) -> dict | None:
	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	item_name = (doc.get("tally_stock_item_name") or doc.item_name or doc.name or "").strip()
	if not item_name:
		raise MappingError(_("Item name is required to sync Item {0} to Tally.").format(doc.name))

	base_unit = _item_base_unit(doc.stock_uom)
	if not base_unit:
		raise MappingError(_("Set Stock UOM on Item {0} before syncing to Tally.").format(doc.name))

	parent = _stock_group_tally_name(doc.item_group)
	remote_id = make_stock_item_remote_id(tally_company, doc.name)
	gst_hsn_code = (doc.get("gst_hsn_code") or "").strip()
	gst_applicable_from = str(settings.get("gst_applicable_from") or "")
	has_batch_no = cint(doc.get("has_batch_no"))
	has_expiry_date = cint(has_batch_no and doc.get("has_expiry_date"))

	linked = still_linked(existing_log, item_name)
	if linked:
		return None
	if linked is False:
		existing_log = None

	is_update = bool(existing_log and existing_log.tally_guid)
	if is_update:
		depends_on_logs = _queue_item_dependencies(doc.stock_uom, doc.item_group if parent else "")
		prev = _stored_payload(existing_log)
		prev_batch = cint(prev.get("has_batch_no"))
		prev_expiry = cint(prev.get("has_expiry_date"))
		prev_name = (prev.get("item_name") or "").strip()
		prev_parent = (prev.get("parent") or "").strip()
		prev_unit = (prev.get("base_unit") or "").strip()
		prev_hsn = (prev.get("gst_hsn_code") or "").strip()
		if (
			existing_log.status == "Synced"
			and prev_name == item_name
			and prev_parent == parent
			and prev_unit == base_unit
			and prev_hsn == gst_hsn_code
			and prev_batch == has_batch_no
			and prev_expiry == has_expiry_date
		):
			return None
		if prev.get("operation") == "alter":
			old_name = (prev.get("old_name") or "").strip() or prev_name
		else:
			old_name = prev_name or item_name
		return {
			"company": tally_company,
			"doctype": "Item",
			"name": doc.name,
			"item_name": item_name,
			"parent": parent,
			"base_unit": base_unit,
			"remote_id": remote_id,
			"operation": "alter",
			"old_name": old_name,
			"gst_hsn_code": gst_hsn_code,
			"gst_applicable_from": gst_applicable_from,
			"depends_on_logs": depends_on_logs,
			# An item that had batches and lost them still needs the "No" sent.
			**_batch_flags(has_batch_no, has_expiry_date, had_batches=bool(prev_batch)),
		}

	return {
		"company": tally_company,
		"doctype": "Item",
		"name": doc.name,
		"item_name": item_name,
		"parent": parent,
		"base_unit": base_unit,
		"remote_id": remote_id,
		"operation": "create",
		"gst_hsn_code": gst_hsn_code,
		"gst_applicable_from": gst_applicable_from,
		# Queued only if Tally does not hold this item already (sync/master_links.py).
		"requires": [["UOM", doc.stock_uom]] + ([["Item Group", doc.item_group]] if parent else []),
		**_batch_flags(has_batch_no, has_expiry_date),
	}


def _batch_flags(has_batch_no: int, has_expiry_date: int, had_batches: bool = False) -> dict:
	"""Payload keys for the batch flags. None for an item that never had batches: its XML stays as it was."""
	if not has_batch_no and not had_batches:
		return {}
	return {"has_batch_no": has_batch_no, "has_expiry_date": has_expiry_date}


def _queue_item_dependencies(stock_uom: str, item_group: str) -> list[str]:
	"""Queue UOM and (non-root) Item Group if not yet Synced; the Item's own push waits on these."""
	deps = []
	uom_log = queue_dependency("UOM", stock_uom, sync_uom)
	if uom_log:
		deps.append(uom_log)
	if item_group:
		group_log = queue_dependency("Item Group", item_group, sync_item_group)
		if group_log:
			deps.append(group_log)
	return deps
