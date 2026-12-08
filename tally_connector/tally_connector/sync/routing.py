# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Which Tally company a piece of work belongs to.

With one enabled company in Tally Settings nothing here does anything: no override is set and
every module keeps reading settings.tally_company as it always has. Only with two or more does
the work run inside ``using(connection)``, which makes ``outbox.get_settings()`` answer for that
company and makes the Sync Log lookups look only at that company's rows.

Who decides the company:
* a voucher: its own ERPNext company (``for_document``). A company with no row stays
  un-routed, so assert_company_mapped refuses it as before.
* a master (Customer, Supplier, UOM, Item Group, Item) belongs to no company in ERPNext, so it
  goes to every enabled company (``per_connection``).
* a queued Sync Log: the company stamped on it (``for_log``).
* discovery and the payment pull: each company in turn (``for_each``).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps

import frappe


@dataclass(frozen=True)
class Connection:
	tally_company: str
	erpnext_company: str = ""


def connections() -> list[Connection]:
	"""The enabled rows of the Companies table, in table order."""
	rows = frappe.get_all(
		"Tally Company Map",
		filters={"parent": "Tally Settings", "parenttype": "Tally Settings", "enabled": 1},
		fields=["tally_company", "erpnext_company"],
		order_by="idx asc",
	)
	return [
		Connection(row.tally_company.strip(), (row.erpnext_company or "").strip())
		for row in rows
		if (row.tally_company or "").strip()
	]


def routed_connections() -> list[Connection]:
	"""The connections to route between; empty when there is nothing to route."""
	found = connections()
	return found if len(found) > 1 else []


def active() -> Connection | None:
	return getattr(frappe.local, "tally_connection", None)


@contextmanager
def using(connection: Connection | None):
	"""Run the block for this company. None leaves things as they are."""
	if connection is None:
		yield
		return
	before = active()
	frappe.local.tally_connection = connection
	try:
		yield
	finally:
		frappe.local.tally_connection = before


def for_erp_company(erp_company: str):
	match = next((c for c in routed_connections() if c.erpnext_company == erp_company), None)
	return using(match)


@contextmanager
def for_document(doctype: str, name: str):
	"""A voucher document: the company it belongs to."""
	routed = routed_connections()
	if not routed:
		yield
		return
	erp_company = frappe.db.get_value(doctype, name, "company")
	with using(next((c for c in routed if c.erpnext_company == erp_company), None)):
		yield


@contextmanager
def for_log(log_name: str):
	"""A queued Sync Log: the company it was queued for."""
	routed = routed_connections()
	if not routed:
		yield
		return
	company = frappe.db.get_value("Tally Sync Log", log_name, "tally_company")
	with using(next((c for c in routed if c.tally_company == company), None)):
		yield


def for_each(fn):
	"""Call fn once per company. With nothing to route, or already inside a company: once, as is."""
	routed = routed_connections()
	if active() or not routed:
		return fn()
	results = []
	for connection in routed:
		with using(connection):
			results.append((connection, fn()))
	return _merged(results)


def per_connection(fn):
	"""A sync of a master: to every company. Inside a company (a voucher's dependency): to that one."""

	@wraps(fn)
	def wrapper(*args, **kwargs):
		return for_each(lambda: fn(*args, **kwargs))

	return wrapper


def routed_by_log(fn):
	"""The first argument is a Sync Log name."""

	@wraps(fn)
	def wrapper(log_name, *args, **kwargs):
		with for_log(log_name):
			return fn(log_name, *args, **kwargs)

	return wrapper


def log_filter() -> dict:
	"""
	Added to a Sync Log lookup: only the rows of the company the work is for.

	With one company there is no active connection, but the rows must still be that company's:
	a master Synced to a test company is not in the live one, and switching Tally Settings to the
	live company must not count it as there. The fallback is the same field that
	TallySyncLog.before_insert stamps on new rows.
	"""
	connection = active()
	if connection:
		return {"tally_company": connection.tally_company}
	company = (frappe.db.get_single_value("Tally Settings", "tally_company") or "").strip()
	return {"tally_company": company} if company else {}


def _merged(results: list[tuple[Connection, object]]):
	"""One answer for callers that expect one: the first failure, else the last, counts added up."""
	dicts = [(c, r) for c, r in results if isinstance(r, dict)]
	if not dicts:
		return results[-1][1]
	merged = dict(next((r for _c, r in dicts if r.get("ok") is False), dicts[-1][1]))
	for key, value in merged.items():
		if isinstance(value, int) and not isinstance(value, bool):
			merged[key] = sum(r.get(key) or 0 for _c, r in dicts)
	messages = [f"{c.tally_company}: {r['message']}" for c, r in dicts if r.get("message")]
	if messages:
		merged["message"] = " | ".join(messages)
	merged["by_company"] = {c.tally_company: r for c, r in dicts}
	return merged
