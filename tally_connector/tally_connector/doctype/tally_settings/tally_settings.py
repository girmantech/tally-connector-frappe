# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.model.document import Document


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
		# Product path is always Direct Push (tunnel or LAN).
		self.connection_mode = "Direct Push"

		if not self.enabled:
			return

		if not self.tally_company:
			frappe.throw(_("Tally Company Name is required when the connector is enabled"))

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
			has_auth = bool(
				(self.tunnel_auth_header_name and self._has_password("tunnel_auth_header_value"))
				or (self.tunnel_auth_header_name_2 and self._has_password("tunnel_auth_header_value_2"))
			)
			if not has_auth:
				frappe.throw(
					_(
						"Tunnel edge auth is required for public HTTPS URLs. "
						"Set Auth Header Name + Value (e.g. Authorization, or Cloudflare Access headers)."
					)
				)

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
