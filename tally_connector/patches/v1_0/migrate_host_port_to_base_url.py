# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from urllib.parse import urlparse

import frappe


def execute():
	"""Copy legacy host+port into tally_base_url when empty."""
	if not frappe.db.exists("DocType", "Tally Settings"):
		return

	def get_single(field: str):
		# Do not query tabSingles via get_value — it ORDER BYs creation, which Singles lacks.
		return frappe.db.get_single_value("Tally Settings", field)

	existing = (get_single("tally_base_url") or "").strip()
	if existing:
		frappe.db.set_single_value("Tally Settings", "connection_mode", "Direct Push", update_modified=False)
		return

	host = (get_single("host") or "").strip()
	port = str(get_single("port") or "9000").strip() or "9000"
	if not host:
		frappe.db.set_single_value("Tally Settings", "connection_mode", "Direct Push", update_modified=False)
		return

	if host.startswith("http://") or host.startswith("https://"):
		base = host.rstrip("/")
		parsed_port = urlparse(base).port
		url = base if parsed_port else f"{base}:{port}"
	else:
		url = f"http://{host}:{port}"

	frappe.db.set_single_value("Tally Settings", "tally_base_url", url, update_modified=False)
	frappe.db.set_single_value("Tally Settings", "connection_mode", "Direct Push", update_modified=False)
	if not get_single("request_timeout_sec"):
		frappe.db.set_single_value("Tally Settings", "request_timeout_sec", 45, update_modified=False)
	if not get_single("xml_retention_days"):
		frappe.db.set_single_value("Tally Settings", "xml_retention_days", 30, update_modified=False)
