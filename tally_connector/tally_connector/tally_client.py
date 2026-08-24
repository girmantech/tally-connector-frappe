# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Thin Tally XML HTTP client. Owns the transport; xml_builder owns the envelopes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

from tally_connector.tally_connector.xml_builder import build_current_company_xml

GUID_TAGS = ("LASTVCHID", "LASTVOUCHERID", "LASTMASTERID", "GUID", "MASTERID")

# Error kinds for Sync Log classification
ERROR_TRANSIENT = "transient"
ERROR_AUTH = "auth"
ERROR_PERMANENT = "permanent"


@dataclass
class TallyResponse:
	ok: bool
	raw: str
	error: str = ""
	guid: str = ""
	created: int = 0
	altered: int = 0
	errors: int = 0
	company: str = ""
	http_status: int | None = None
	error_kind: str = ""
	extras: dict = field(default_factory=dict)


def normalize_base_url(base_url: str) -> str:
	"""Return a full http(s) base URL with no trailing slash. Does not append a port."""
	url = (base_url or "").strip().rstrip("/")
	if not url:
		return ""
	if not (url.startswith("http://") or url.startswith("https://")):
		url = f"http://{url}"
	return url.rstrip("/")


def is_ngrok_offline_body(body: str) -> bool:
	"""True when ngrok (or similar) returns an offline / agent-down HTML page."""
	raw = (body or "").lower()
	if not raw:
		return False
	markers = (
		"err_ngrok_3200",
		"err_ngrok_",
		"is offline",
		"endpoint is offline",
		"tunnel not found",
		"ngrok.com/static/js/error.js",
		'meta name="author" content="ngrok"',
	)
	return any(m in raw for m in markers)


def classify_gateway_html(body: str, http_status: int | None = None) -> TallyResponse | None:
	"""
	If response is gateway HTML (not Tally XML), return a classified failure.
	Ngrok offline → transient. Browser interstitial → permanent.
	"""
	raw = body or ""
	raw_l = raw.lower()
	if "<html" not in raw_l:
		return None
	if "<envelope" in raw_l or "<created>" in raw_l or "<importresult>" in raw_l:
		return None

	if is_ngrok_offline_body(raw):
		return TallyResponse(
			ok=False,
			raw=raw,
			error=(
				f"Tunnel endpoint is offline (HTTP {http_status or '?'}). "
				"Start ngrok / cloudflared and keep it running; sync will retry."
			),
			http_status=http_status,
			error_kind=ERROR_TRANSIENT,
		)

	return TallyResponse(
		ok=False,
		raw=raw,
		error=(
			"Gateway returned HTML instead of Tally XML "
			"(browser warning interstitial?). "
			"Set ngrok-skip-browser-warning or use a paid reserved domain."
		),
		http_status=http_status,
		error_kind=ERROR_PERMANENT,
	)


def build_auth_headers_from_settings(settings) -> dict[str, str]:
	"""Build extra request headers from Tally Settings. Never log values."""
	headers: dict[str, str] = {}
	if not settings:
		return headers

	pairs = (
		("tunnel_auth_header_name", "tunnel_auth_header_value"),
		("tunnel_auth_header_name_2", "tunnel_auth_header_value_2"),
	)
	for name_field, value_field in pairs:
		name = (settings.get(name_field) or "").strip()
		if not name:
			continue
		try:
			value = settings.get_password(value_field, raise_exception=False) or ""
		except Exception:
			value = ""
		if not value:
			# Fresh unsaved Password on same request
			value = settings.get(value_field) or ""
		if value and value != "*****":
			headers[name] = value
	return headers


class TallyClient:
	def __init__(
		self,
		base_url: str,
		timeout: int = 45,
		extra_headers: dict | None = None,
	):
		self.endpoint = normalize_base_url(base_url)
		self.timeout = int(timeout) if timeout else 45
		self.extra_headers = dict(extra_headers or {})
		self.last_request_xml = ""
		self.last_response_xml = ""

	@classmethod
	def from_settings(cls, settings) -> TallyClient:
		base_url = (settings.tally_base_url or "").strip()
		if not base_url and getattr(settings, "host", None):
			# Legacy fallback before migrate patch
			host = (settings.host or "").strip()
			port = int(settings.port or 9000)
			if host.startswith("http://") or host.startswith("https://"):
				base_url = f"{host.rstrip('/')}:{port}"
			else:
				base_url = f"http://{host}:{port}"
		timeout = int(getattr(settings, "request_timeout_sec", None) or 45)
		return cls(
			base_url=base_url,
			timeout=timeout,
			extra_headers=build_auth_headers_from_settings(settings),
		)

	def _request_headers(self) -> dict[str, str]:
		headers = {"Content-Type": "text/xml; charset=utf-8"}
		headers.update(self.extra_headers)
		return headers

	def post_xml(self, xml: str, timeout: int | None = None) -> TallyResponse:
		self.last_request_xml = xml or ""
		if not self.endpoint:
			return TallyResponse(
				ok=False,
				raw="",
				error="Tally Base URL is not configured",
				error_kind=ERROR_PERMANENT,
			)
		try:
			response = requests.post(
				self.endpoint,
				data=self.last_request_xml.encode("utf-8"),
				headers=self._request_headers(),
				timeout=timeout if timeout is not None else self.timeout,
				allow_redirects=True,
			)
			self.last_response_xml = response.text or ""
			status = response.status_code
			if status in (401, 403):
				return TallyResponse(
					ok=False,
					raw=self.last_response_xml,
					error=(
						f"HTTP {status} from tunnel/gateway at {self.endpoint}. "
						"Check tunnel auth headers / URL."
					),
					http_status=status,
					error_kind=ERROR_AUTH,
				)
			if status in (502, 503, 504) or status >= 500:
				return TallyResponse(
					ok=False,
					raw=self.last_response_xml,
					error=f"HTTP {status} from gateway at {self.endpoint} (transient)",
					http_status=status,
					error_kind=ERROR_TRANSIENT,
				)

			# Tunnel offline / gateway HTML (e.g. ngrok ERR_NGROK_3200 returns HTTP 404)
			gateway = classify_gateway_html(self.last_response_xml, status)
			if gateway:
				return gateway

			if status != 200:
				# Other 4xx → treat as config / permanent
				return TallyResponse(
					ok=False,
					raw=self.last_response_xml,
					error=f"HTTP {status} from Tally at {self.endpoint}",
					http_status=status,
					error_kind=ERROR_PERMANENT,
				)

			result = parse_tally_response(self.last_response_xml)
			result.http_status = status
			if not result.ok and not result.error_kind:
				result.error_kind = ERROR_PERMANENT
			return result
		except requests.Timeout as exc:
			self.last_response_xml = ""
			return TallyResponse(
				ok=False,
				raw="",
				error=f"Timeout reaching Tally at {self.endpoint}: {exc}",
				error_kind=ERROR_TRANSIENT,
			)
		except requests.ConnectionError as exc:
			self.last_response_xml = ""
			return TallyResponse(
				ok=False,
				raw="",
				error=f"Could not reach Tally at {self.endpoint}: {exc}",
				error_kind=ERROR_TRANSIENT,
			)
		except requests.RequestException as exc:
			self.last_response_xml = ""
			return TallyResponse(
				ok=False,
				raw="",
				error=f"Could not reach Tally at {self.endpoint}: {exc}",
				error_kind=ERROR_TRANSIENT,
			)

	def test_connection(self, expected_company: str = "") -> TallyResponse:
		result = self.post_xml(build_current_company_xml(), timeout=min(self.timeout, 30))
		if not result.ok and not result.raw:
			return result

		company = result.company or extract_tag(result.raw, "CURRENTCOMPANY") or ""
		result.company = company.strip()

		if expected_company and result.company and result.company != expected_company:
			result.ok = False
			result.error = (
				f"Connected, but open company is '{result.company}', "
				f"not '{expected_company}'. Open the correct company in Tally."
			)
			result.error_kind = ERROR_PERMANENT
			return result

		if result.raw and ("<ENVELOPE" in result.raw.upper() or "Tally" in result.raw):
			result.ok = True
			result.error = ""
			result.error_kind = ""
			return result

		if not result.ok:
			return result

		result.ok = bool(result.raw)
		if not result.ok:
			result.error = result.error or "Empty response from Tally"
			result.error_kind = ERROR_PERMANENT
		return result


def extract_tag(xml: str, tag: str) -> str:
	if not xml:
		return ""
	match = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", xml, flags=re.IGNORECASE | re.DOTALL)
	if not match:
		return ""
	return re.sub(r"<[^>]+>", "", match.group(1)).strip()


def _as_int(value: str) -> int:
	digits = re.sub(r"[^\d-]", "", value or "")
	if digits in {"", "-"}:
		return 0
	try:
		return int(digits)
	except ValueError:
		return 0


def parse_tally_response(xml: str) -> TallyResponse:
	raw = xml or ""
	if not raw.strip():
		return TallyResponse(ok=False, raw=raw, error="Empty response from Tally", error_kind=ERROR_PERMANENT)

	lineerror = extract_tag(raw, "LINEERROR")
	created = _as_int(extract_tag(raw, "CREATED"))
	altered = _as_int(extract_tag(raw, "ALTERED"))
	errors = _as_int(extract_tag(raw, "ERRORS"))
	exceptions = _as_int(extract_tag(raw, "EXCEPTIONS"))

	guid = ""
	for tag in GUID_TAGS:
		guid = extract_tag(raw, tag)
		if guid:
			break

	error_parts = []
	if lineerror:
		error_parts.append(lineerror)
	if errors:
		error_parts.append(f"ERRORS={errors}")
	if exceptions:
		error_parts.append(f"EXCEPTIONS={exceptions}")

	is_import = "<CREATED>" in raw.upper() or "<IMPORTRESULT>" in raw.upper()
	if is_import:
		ok = (created > 0 or altered > 0) and errors == 0 and exceptions == 0 and not lineerror
		error = "; ".join(error_parts)
		if not ok and not error:
			error = "Tally did not create the voucher (CREATED=0)"
		return TallyResponse(
			ok=ok,
			raw=raw,
			error=error,
			guid=guid,
			created=created,
			altered=altered,
			errors=errors,
			company=extract_tag(raw, "CURRENTCOMPANY"),
			error_kind="" if ok else ERROR_PERMANENT,
		)

	# Export / test-connection style response
	if "<ENVELOPE" in raw.upper() or "TALLY" in raw.upper():
		return TallyResponse(
			ok=True,
			raw=raw,
			guid=guid,
			company=extract_tag(raw, "CURRENTCOMPANY"),
		)

	return TallyResponse(
		ok=False,
		raw=raw,
		error=raw[:500] or "Unrecognised Tally response",
		error_kind=ERROR_PERMANENT,
	)


def is_private_hostname(hostname: str) -> bool:
	host = (hostname or "").strip().lower().rstrip(".")
	if not host:
		return False
	if host in {"localhost", "127.0.0.1", "::1"}:
		return True
	if host.startswith(("localhost", "127.", "10.", "192.168.", "::1")):
		return True
	if host.startswith("172."):
		parts = host.split(".")
		if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
			return True
	return False


def is_public_https_url(base_url: str) -> bool:
	parsed = urlparse(normalize_base_url(base_url))
	if (parsed.scheme or "").lower() != "https":
		return False
	return not is_private_hostname(parsed.hostname or "")
