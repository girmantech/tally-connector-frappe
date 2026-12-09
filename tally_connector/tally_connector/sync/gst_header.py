# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
The party side of a voucher's GST header.

Tally fills the company side of the header itself on import (registration, company GSTIN and state),
but not the party side, even when the party ledger holds it (live, POC, 2026-11-26). A voucher entered
by hand gets it from the ledger, so the connector does the same: the party ledger as Tally holds it
(Tally Ledger mirror, filled by Discover Ledgers) comes first, in Tally's own words and state names.
Only what the mirror lacks comes from ERPNext, with the state spelled as Tally spells it.

A party outside India gets only its country, as Tally spells it on the party ledger: a client's own export
vouchers carry Country of Residence and nothing else of the header (no state, place of supply or GSTIN; the
registration type is Tally's unset "Unknown"), read live 2026-12-09. Only the ledger's spelling is sent,
since ERPNext names countries differently ("Congo, The Democratic Republic of the").
"""

from __future__ import annotations

import re

import frappe

INDIA = "india"
# India Compliance's place-of-supply code for a supply outside India.
OUTSIDE_INDIA_CODES = {"96"}


def _key(name: str) -> str:
	"""ERPNext writes "and" where Tally writes "&" ("Dadra & Nagar Haveli and Daman & Diu")."""
	return re.sub(r"[^a-z0-9]", "", (name or "").casefold().replace("&", "and"))


def tally_state(name: str, tally_company: str) -> str:
	"""ERPNext's state name as Tally spells it, from the states on the mirrored ledgers; unchanged when none matches."""
	name = (name or "").strip()
	if not name:
		return ""
	wanted = _key(name)
	known = frappe.get_all(
		"Tally Ledger",
		filters={"tally_company": tally_company, "party_state": ["is", "set"]},
		pluck="party_state",
		distinct=True,
	)
	return next((state for state in known if _key(state) == wanted), name)


def state_of_place_of_supply(place_of_supply: str) -> str:
	"""ERPNext's "27-Maharashtra" -> "Maharashtra"; a supply outside India has no state."""
	match = re.match(r"^\s*(\d{2})\s*-\s*(.+)$", place_of_supply or "")
	if not match:
		return (place_of_supply or "").strip()
	if match.group(1) in OUTSIDE_INDIA_CODES:
		return ""
	return match.group(2).strip()


def party_gst_header(
	doc, *, party_ledger: str, tally_company: str, gstin_field: str, address_field: str
) -> dict:
	"""
	The header for ``doc``'s party, as a dict for the payload ({} when there is nothing to send).
	Place of supply is the document's own (India Compliance sets it: the company's state on a
	purchase, the customer's on a sale), spelled as Tally spells the state.
	"""
	ledger = (
		frappe.db.get_value(
			"Tally Ledger",
			{"tally_company": tally_company, "ledger_name": party_ledger, "is_present": 1},
			["gstin", "party_state", "gst_registration_type", "country_of_residence"],
			as_dict=True,
		)
		or {}
	)
	address_name = doc.get(address_field)
	# gst_state comes from India Compliance; without it the Address has only its country.
	fields = ["country"] + (["gst_state"] if frappe.get_meta("Address").has_field("gst_state") else [])
	address = (
		frappe.db.get_value("Address", address_name, fields, as_dict=True) if address_name else None
	) or {}

	country = (ledger.get("country_of_residence") or address.get("country") or "").strip()
	if country and country.casefold() != INDIA:
		tally_country = (ledger.get("country_of_residence") or "").strip()
		return {"country": tally_country} if tally_country else {}

	gstin = (ledger.get("gstin") or doc.get(gstin_field) or "").strip().upper()
	registration_type = (ledger.get("gst_registration_type") or "").strip()
	if not registration_type and gstin and doc.get("gst_category") == "Registered Regular":
		registration_type = "Regular"
	if registration_type.casefold() == "unknown":
		registration_type = ""

	header = {
		"registration_type": registration_type,
		"state": (ledger.get("party_state") or "").strip()
		or tally_state(address.get("gst_state"), tally_company),
		"country": country or ("India" if (ledger or address) else ""),
		"party_gstin": gstin,
		"place_of_supply": tally_state(state_of_place_of_supply(doc.get("place_of_supply")), tally_company),
	}
	return {field: value for field, value in header.items() if value}
