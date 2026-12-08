# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Look up a Tally master GUID by Export when Import returns no LASTMASTERID."""

from __future__ import annotations

from tally_connector.tally_connector.xml_builder import build_collection_xml, build_ledgers_collection_xml
from tally_connector.tally_connector.xml_reader import (
	parse_ledgers,
	parse_stock_groups,
	parse_stock_items,
	parse_units,
)


def lookup_unit_guid(client, company: str, unit_name: str) -> str:
	want = (unit_name or "").strip()
	if not want:
		return ""
	result = client.post_xml(
		build_collection_xml(
			company=company,
			collection_id="List of Units",
			tally_type="Unit",
			fetch_fields=("Name", "GUID"),
		)
	)
	if not result.ok:
		return ""
	for rec in parse_units(result.raw or ""):
		if rec.name == want:
			return rec.guid
	return ""


def lookup_stock_group_guid(client, company: str, group_name: str) -> str:
	want = (group_name or "").strip()
	if not want:
		return ""
	result = client.post_xml(
		build_collection_xml(
			company=company,
			collection_id="List of Stock Groups",
			tally_type="StockGroup",
			fetch_fields=("Name", "Parent", "GUID"),
		)
	)
	if not result.ok:
		return ""
	for rec in parse_stock_groups(result.raw or ""):
		if rec.name == want:
			return rec.guid
	return ""


def lookup_stock_item_guid(client, company: str, item_name: str) -> str:
	want = (item_name or "").strip()
	if not want:
		return ""
	result = client.post_xml(
		build_collection_xml(
			company=company,
			collection_id="List of Stock Items",
			tally_type="StockItem",
			fetch_fields=("Name", "Parent", "BaseUnits", "GUID"),
		)
	)
	if not result.ok:
		return ""
	for rec in parse_stock_items(result.raw or ""):
		if rec.name == want:
			return rec.guid
	return ""


def lookup_ledger_guid(client, company: str, ledger_name: str) -> str:
	"""Ledger Import can return CREATED/ALTERED=1 with LASTMID 0; read the GUID back by name."""
	want = (ledger_name or "").strip()
	if not want:
		return ""
	result = client.post_xml(build_ledgers_collection_xml(company))
	if not result.ok:
		return ""
	for rec in parse_ledgers(result.raw or ""):
		if rec.name == want:
			return rec.guid
	return ""
