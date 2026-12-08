# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

INBOUND_DOCUMENTS = ("Payment Entry (Pay)", "Payment Entry (Receive)")
VOUCHER_DOCUMENTS = ("Purchase Invoice", "Debit Note", "Sales Invoice", "Credit Note")
# Each document moves one way only: masters and invoices are ERPNext's, payments are Tally's. A
# direction is offered as a choice only once both ways are built and proven for a document.
FIXED_DIRECTIONS = {
	**dict.fromkeys(
		("Supplier", "Customer", "Item Group", "UOM", "Item", *VOUCHER_DOCUMENTS), "ERPNext to Tally"
	),
	**dict.fromkeys(INBOUND_DOCUMENTS, "Tally to ERPNext"),
}
# Documents whose Sync Rule can choose the voucher number and Reference No., with Tally's own
# type for each and whether the connector sends a number when the rule leaves it blank.
NUMBERED_DOCUMENTS = {
	"Purchase Invoice": ("Purchase", False),
	"Debit Note": ("Debit Note", True),
	"Sales Invoice": ("Sales", True),
	"Credit Note": ("Credit Note", True),
}
SUPPLIER_BILL_DOCUMENTS = ("Purchase Invoice", "Debit Note")
NUMBER_BY_TALLY = "Tally numbers it"
FROM_SUPPLIER_BILL = "Supplier bill number"

PRIVATE_HOST_PREFIXES = (
	"localhost",
	"127.",
	"10.",
	"192.168.",
	"::1",
)


def _is_private_hostname(hostname: str) -> bool:
	host = (hostname or "").strip().lower().rstrip(".")
	if not host:
		return False
	if host in {"localhost", "127.0.0.1", "::1"}:
		return True
	if host.startswith(PRIVATE_HOST_PREFIXES):
		return True
	# 172.16.0.0 – 172.31.255.255
	if host.startswith("172."):
		parts = host.split(".")
		if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
			return True
	return False


def _is_frappe_cloud() -> bool:
	conf = frappe.conf or {}
	if conf.get("fc_communication_secret") or conf.get("frappe_cloud"):
		return True
	host_name = str(conf.get("host_name") or "").lower()
	return "frappe.cloud" in host_name


class TallySettings(Document):
	def validate(self):
		self._validate_company_map_rows()
		self._sync_legacy_company_fields()
		self._validate_sync_rules()
		self._warn_manual_numbering()
		self._validate_parent_groups()
		self._validate_master_creation()

		if not self.enabled:
			return

		if not self.tally_company:
			frappe.throw(
				_("Fetch companies from Tally and enable at least one row when the connector is enabled.")
			)

		if not self.tally_base_url:
			frappe.throw(_("Tally Base URL is required when the connector is enabled"))

		url = self.tally_base_url.strip().rstrip("/")
		self.tally_base_url = url
		parsed = urlparse(url if "://" in url else f"http://{url}")
		scheme = (parsed.scheme or "").lower()
		hostname = parsed.hostname or ""

		if scheme not in {"http", "https"}:
			frappe.throw(_("Tally Base URL must start with http:// or https://"))

		require_https = (not _is_private_hostname(hostname)) or _is_frappe_cloud()
		if require_https and scheme != "https":
			frappe.throw(
				_("Public / Frappe Cloud gateways must use https:// for Tally Base URL (got {0})").format(
					scheme or "none"
				)
			)

		if not self.request_timeout_sec or self.request_timeout_sec < 5:
			self.request_timeout_sec = 45

		if not self.xml_retention_days or self.xml_retention_days < 1:
			self.xml_retention_days = 30

		if not (self.tally_supplier_parent or "").strip():
			self.tally_supplier_parent = "Sundry Creditors"
		if not (self.tally_customer_parent or "").strip():
			self.tally_customer_parent = "Sundry Debtors"

		# Edge auth required for non-private HTTPS targets.
		if scheme == "https" and not _is_private_hostname(hostname):
			if (self.auth_type or "Custom Header") == "Basic Auth":
				has_auth = bool(self.basic_auth_username and self._has_password("basic_auth_password"))
				if not has_auth:
					frappe.throw(
						_("Tunnel edge auth is required for public HTTPS URLs. Set a Username and Password.")
					)
			else:
				has_auth = bool(
					self.tunnel_auth_header_name and self._has_password("tunnel_auth_header_value")
				)
				if not has_auth:
					frappe.throw(
						_(
							"Tunnel edge auth is required for public HTTPS URLs. "
							"Set Auth Header Name + Value (e.g. Authorization)."
						)
					)

	def _validate_sync_rules(self):
		seen = set()
		for row in self.get("sync_rules") or []:
			if row.document in FIXED_DIRECTIONS:
				row.direction = FIXED_DIRECTIONS[row.document]
			if (row.get("tally_voucher_type") or "").strip() and (
				row.direction != "ERPNext to Tally" or row.document not in VOUCHER_DOCUMENTS
			):
				frappe.throw(
					_(
						"Sync Rules row {0}: Tally Voucher Type only applies to a document that becomes a "
						"voucher and goes from ERPNext to Tally ({1})."
					).format(row.idx, ", ".join(VOUCHER_DOCUMENTS))
				)
			for field, label in (("voucher_number", _("Voucher Number")), ("reference", _("Reference No."))):
				choice = (row.get(field) or "").strip()
				if not choice:
					continue
				if row.direction != "ERPNext to Tally" or row.document not in NUMBERED_DOCUMENTS:
					frappe.throw(
						_("Sync Rules row {0}: {1} only applies to {2} going from ERPNext to Tally.").format(
							row.idx, label, ", ".join(NUMBERED_DOCUMENTS)
						)
					)
				if choice == FROM_SUPPLIER_BILL and row.document not in SUPPLIER_BILL_DOCUMENTS:
					frappe.throw(
						_("Sync Rules row {0}: {1} cannot be the supplier bill number on a {2}.").format(
							row.idx, label, row.document
						)
					)
			if row.document in seen:
				frappe.throw(
					_("Sync Rules row {0}: {1} is listed more than once. Keep one row per document.").format(
						row.idx, row.document
					)
				)
			seen.add(row.document)

	def _warn_manual_numbering(self):
		"""
		A voucher type that numbers by hand in Tally (Manual) needs the number from the connector: a client's Tally
		refused a Debit Note sent without one. Warned, not refused, because POC accepted one:
		Tally's behaviour is not the same everywhere. Uses the voucher types Discover Ledgers read.
		"""
		companies = {(self.tally_company or "").strip()} | {
			(row.tally_company or "").strip()
			for row in self.get("tally_companies") or []
			if row.get("tally_company")
		}
		companies.discard("")
		if not companies or not frappe.db.exists("DocType", "Tally Voucher Type"):
			return
		for row in self.get("sync_rules") or []:
			if (
				not row.enabled
				or row.direction != "ERPNext to Tally"
				or row.document not in NUMBERED_DOCUMENTS
			):
				continue
			standard, sends_number = NUMBERED_DOCUMENTS[row.document]
			choice = (row.get("voucher_number") or "").strip()
			if (choice and choice != NUMBER_BY_TALLY) or (not choice and sends_number):
				continue
			voucher_type = (row.get("tally_voucher_type") or "").strip() or standard
			for company in sorted(companies):
				method = frappe.db.get_value(
					"Tally Voucher Type",
					{"tally_company": company, "voucher_type_name": voucher_type, "is_present": 1},
					"numbering_method",
				)
				if (method or "").strip().casefold() == "manual":
					frappe.msgprint(
						_(
							"Sync Rules row {0}: voucher type {1} numbers vouchers by hand (Manual) in {2}, but no "
							"voucher number is sent for {3}. Tally may refuse these vouchers. Choose a Voucher Number."
						).format(row.idx, voucher_type, company, row.document),
						title=_("Voucher numbering"),
						indicator="orange",
					)

	def _validate_parent_groups(self):
		"""A changed group name must be in the mirror, when the mirror has been filled at all."""
		company = (self.tally_company or "").strip()
		if not company or not frappe.db.exists("Tally Group", {"tally_company": company, "is_present": 1}):
			return
		for fieldname in ("tally_purchase_parent", "tally_sales_parent"):
			name = (self.get(fieldname) or "").strip()
			self.set(fieldname, name)
			if not name or not self.has_value_changed(fieldname):
				continue
			if not frappe.db.exists(
				"Tally Group", {"tally_company": company, "group_name": name, "is_present": 1}
			):
				frappe.throw(
					_(
						"Tally group '{0}' ({1}) is not in the mirror for {2}. Check the spelling, or run Discover Ledgers."
					).format(name, _(self.meta.get_label(fieldname)), company)
				)

	def _validate_master_creation(self):
		from tally_connector.tally_connector.sync.master_links import CREATE_FROM_DATE

		if (self.get("create_missing_masters") or "") == CREATE_FROM_DATE and not self.get(
			"create_masters_from"
		):
			frappe.throw(_("Set Create Masters Made From, or choose another Create Missing Masters option."))

	def _validate_company_map_rows(self):
		seen_tally = set()
		seen_erp = set()
		for row in self.get("tally_companies") or []:
			tally_name = (row.tally_company or "").strip()
			if tally_name:
				if tally_name in seen_tally:
					frappe.throw(_("Duplicate Tally company '{0}'.").format(tally_name))
				seen_tally.add(tally_name)
			erp_name = (row.erpnext_company or "").strip()
			if erp_name:
				if erp_name in seen_erp:
					frappe.throw(_("ERPNext company '{0}' is mapped more than once.").format(erp_name))
				seen_erp.add(erp_name)
		enabled = [
			row
			for row in self.get("tally_companies") or []
			if cint(row.enabled) and (row.tally_company or "").strip()
		]
		if len(enabled) > 1:
			for row in enabled:
				if not (row.erpnext_company or "").strip():
					frappe.throw(
						_(
							"With more than one enabled company, each needs an ERPNext Company: {0} has none."
						).format(row.tally_company)
					)

	def _sync_legacy_company_fields(self):
		"""Keep hidden tally_company / erpnext_company in sync for existing push/discover.

		Empty table: leave the hidden fields alone so a save before migrate does not wipe them.
		"""
		rows = list(self.get("tally_companies") or [])
		if not rows:
			return
		picked = self._pick_legacy_company_row()
		if not picked:
			self.tally_company = ""
			self.erpnext_company = None
			return
		self.tally_company = (picked.tally_company or "").strip()
		self.erpnext_company = (picked.erpnext_company or "").strip() or None

	def _pick_legacy_company_row(self):
		rows = list(self.get("tally_companies") or [])
		for row in rows:
			if (
				cint(row.enabled)
				and (row.tally_company or "").strip()
				and (row.erpnext_company or "").strip()
			):
				return row
		for row in rows:
			if cint(row.enabled) and (row.tally_company or "").strip():
				return row
		return None

	def _has_password(self, fieldname: str) -> bool:
		"""True if password is set on this doc or already stored."""
		# Unchanged Password fields arrive as empty string from UI; check DB.
		val = self.get(fieldname)
		if val and val != "*****":
			return True
		if self.is_new():
			return False
		try:
			stored = self.get_password(fieldname, raise_exception=False)
		except Exception:
			stored = None
		return bool(stored)
