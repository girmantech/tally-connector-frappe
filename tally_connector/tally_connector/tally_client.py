# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Thin Tally XML HTTP client. Owns the transport; xml_builder owns the envelopes."""

from __future__ import annotations

import base64
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests
from lxml import etree

from tally_connector.tally_connector.xml_builder import build_current_company_xml
from tally_connector.tally_connector.xml_reader import strip_illegal_char_refs

# Preference order, not document order: LASTVCHID is the voucher id for a single-voucher
# import and LASTMASTERID the equivalent for a master.
GUID_TAGS = ("LASTVCHID", "LASTVOUCHERID", "LASTMASTERID", "MASTERID", "GUID")

# Error kinds for Sync Log classification
ERROR_TRANSIENT = "transient"
ERROR_AUTH = "auth"
ERROR_PERMANENT = "permanent"

# Tally answers on one thread shared with its screen, so a busy moment or an open dialog looks
# like an outage. One short pause and one more try separates that from a real outage.
TEST_RETRY_PAUSE_SEC = 1.5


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


def _get_password_field(settings, fieldname: str) -> str:
	"""Read a Password field off a settings doc, saved or not-yet-saved. Never log values."""
	try:
		value = settings.get_password(fieldname, raise_exception=False) or ""
	except Exception:
		value = ""
	if not value:
		# Fresh unsaved Password on same request
		value = settings.get(fieldname) or ""
	return value if value != "*****" else ""


def build_auth_headers_from_settings(settings) -> dict[str, str]:
	"""Build extra request headers from Tally Settings. Never log values."""
	headers: dict[str, str] = {}
	if not settings:
		return headers

	if (settings.get("auth_type") or "Custom Header") == "Basic Auth":
		username = (settings.get("basic_auth_username") or "").strip()
		password = _get_password_field(settings, "basic_auth_password")
		if username and password:
			token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
			headers["Authorization"] = f"Basic {token}"
		return headers

	name = (settings.get("tunnel_auth_header_name") or "").strip()
	value = _get_password_field(settings, "tunnel_auth_header_value") if name else ""
	if name and value:
		headers[name] = value
	return headers


# The gateway reads a UTF-8 body as single-byte text, so every non-ASCII character is stored broken
# ("₹" became "â‚¹", "–" became "â€“") and every export answers "?" for it (₹, €, the currency
# symbols themselves). In UTF-16 both ways the text survives. Verified live, TallyPrime 7.1, 2026-11-26.
REQUEST_CONTENT_TYPE = "text/xml;charset=UTF-16"


def encode_request(xml: str) -> bytes:
	"""UTF-16 with a byte-order mark, as the gateway accepted it live."""
	return (xml or "").encode("utf-16")


def response_text(response) -> str:
	"""
	The reply as text. Tally answers a UTF-16 request in UTF-16 little-endian with no byte-order mark
	(live) and says so in Content-Type; a tunnel or proxy error page comes in its own charset.
	"""
	content = getattr(response, "content", None)
	if isinstance(content, (bytes, bytearray)) and content:
		if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
			return bytes(content).decode("utf-16", errors="replace")
		headers = getattr(response, "headers", None) or {}
		content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
		if "utf-16" in content_type:
			return bytes(content).decode("utf-16-le", errors="replace")
	return getattr(response, "text", "") or ""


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
		timeout = int(getattr(settings, "request_timeout_sec", None) or 45)
		return cls(
			base_url=base_url,
			timeout=timeout,
			extra_headers=build_auth_headers_from_settings(settings),
		)

	def _request_headers(self) -> dict[str, str]:
		headers = {"Content-Type": REQUEST_CONTENT_TYPE}
		headers.update(self.extra_headers)
		return headers

	def post_xml(self, xml: str, timeout: int | None = None) -> TallyResponse:
		self.last_request_xml = xml or ""
		try:
			validate_gateway_url(self.endpoint)
		except ValueError as exc:
			return TallyResponse(ok=False, raw="", error=str(exc), error_kind=ERROR_PERMANENT)
		try:
			response = requests.post(
				self.endpoint,
				data=encode_request(self.last_request_xml),
				headers=self._request_headers(),
				timeout=timeout if timeout is not None else self.timeout,
				# Never follow redirects: requests strips Authorization across hosts but
				# not custom headers, so a redirect would leak tunnel auth secrets.
				allow_redirects=False,
			)
			self.last_response_xml = response_text(response)
			status = response.status_code
			if 300 <= status < 400:
				return TallyResponse(
					ok=False,
					raw=self.last_response_xml,
					error=(
						f"Gateway at {self.endpoint} redirected (HTTP {status}). "
						"Point Tally Base URL at the final URL; redirects are refused "
						"so auth headers cannot leak to another host."
					),
					http_status=status,
					error_kind=ERROR_PERMANENT,
				)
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

	def test_connection(self, expected_company: str = "", retries: int = 1) -> TallyResponse:
		"""
		Probe the gateway. A transient failure (timeout, refused, 5xx, tunnel offline) is tried
		once more after a short pause (``retries``); auth and configuration failures are not,
		because a second try cannot change them. A failure that survives the retry says
		"busy or unreachable" and what to check, instead of a bare socket error.
		"""
		result = self._probe(expected_company)
		attempts = 1
		while not result.ok and result.error_kind == ERROR_TRANSIENT and retries > 0:
			retries -= 1
			time.sleep(TEST_RETRY_PAUSE_SEC)
			result = self._probe(expected_company)
			attempts += 1
		if not result.ok and result.error_kind == ERROR_TRANSIENT:
			result.error = (
				f"Tally is busy or not reachable (tried {attempts} time{'s' if attempts != 1 else ''}). "
				"Check that TallyPrime is open, that no dialog is waiting for an answer, and that "
				f"the tunnel is running. Detail: {result.error}"
			)
		return result

	def _probe(self, expected_company: str = "") -> TallyResponse:
		"""
		With expected_company: check it's actually in Tally's own loaded-company list
		(ListOfCompanies -- the same proven call "Fetch Companies from Tally" already uses),
		not UI focus. A company can be loaded without being the UI-focused tab, and every
		real push works against any loaded company regardless of focus, so that's the
		correct bar -- not whether it happens to be the one someone has open on screen.

		Earlier attempt (reverted): scoping SVCURRENTCOMPANY on the request and reading it
		straight back via a `##SVCURRENTCOMPANY` formula. That's circular -- it echoes the
		variable this same request just set, so it "succeeds" for any name regardless of
		whether Tally has it loaded at all. Caught live: Tally showed the company closed,
		ERPNext still reported it loaded and reachable.

		Without expected_company (nothing configured yet, nothing to check against):
		unscoped probe, genuinely reports whichever company Tally's UI currently has open.
		"""
		if expected_company:
			return self._check_company_loaded(expected_company)

		result = self.post_xml(build_current_company_xml(), timeout=min(self.timeout, 30))
		# Not `and not result.raw`: a failed post can carry a body (ngrok's HTML page when Tally
		# is closed) and must not be reported as connected (A7).
		if not result.ok:
			return result

		result.company = (result.company or extract_tag(result.raw, "CURRENTCOMPANY") or "").strip()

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

	def _check_company_loaded(self, expected_company: str) -> TallyResponse:
		from tally_connector.tally_connector.xml_builder import build_companies_collection_xml
		from tally_connector.tally_connector.xml_reader import parse_companies

		result = self.post_xml(build_companies_collection_xml(), timeout=min(self.timeout, 30))
		# A failed post can still carry a body (ngrok's 502 page when Tally is closed). Parsing
		# that as a company list reported "Connected, but no companies are loaded" with Tally
		# down . A real export is always ok=True.
		if not result.ok:
			return result

		loaded = [rec.name for rec in parse_companies(result.raw or "")]
		if expected_company not in loaded:
			result.ok = False
			result.company = ""
			if loaded:
				result.error = (
					f"Connected, but '{expected_company}' is not loaded in Tally. "
					f"Loaded companies: {', '.join(loaded)}."
				)
			else:
				result.error = (
					f"Connected, but no companies are loaded in Tally (expected '{expected_company}')."
				)
			result.error_kind = ERROR_PERMANENT
			return result

		result.ok = True
		result.error = ""
		result.error_kind = ""
		result.company = expected_company
		return result


def _parse_xml(raw: str):
	"""
	Parse a Tally response into an lxml tree, or None.

	Tally emits technically-invalid XML often enough (stray control characters, unescaped
	ampersands in narrations) that the recovering parser is required rather than optional.
	"""
	if not raw or not raw.strip():
		return None
	parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=False)
	try:
		return etree.fromstring(strip_illegal_char_refs(raw).encode("utf-8", errors="replace"), parser=parser)
	except etree.XMLSyntaxError:
		return None


def _localname(element) -> str:
	tag = element.tag
	if not isinstance(tag, str):
		# Comments and processing instructions carry a callable tag.
		return ""
	return tag.rsplit("}", 1)[-1]


def _find_all(root, tag: str) -> list:
	if root is None:
		return []
	want = tag.strip().upper()
	return [el for el in root.iter() if _localname(el).upper() == want]


def _text_of(element) -> str:
	if element is None:
		return ""
	return "".join(element.itertext()).strip()


def _tag_text(root, tag: str) -> str:
	found = _find_all(root, tag)
	return _text_of(found[0]) if found else ""


def extract_tag(xml: str, tag: str) -> str:
	"""First matching element's text content, namespace- and case-insensitive."""
	return _tag_text(_parse_xml(xml), tag)


def _as_int(value: str) -> int:
	digits = re.sub(r"[^\d-]", "", value or "")
	if digits in {"", "-"}:
		return 0
	try:
		return int(digits)
	except ValueError:
		return 0


def _usable_tally_id(value: str) -> bool:
	"""Tally Unit/Stock Import often returns LASTMASTERID=0; that is not an identity."""
	value = (value or "").strip()
	if not value:
		return False
	try:
		if float(value) == 0:
			return False
	except ValueError:
		pass
	return True


def _extract_guid(root) -> str:
	"""
	Tally's id for what we just imported.

	Scoped to IMPORTRESULT when present so an id belonging to some other part of the
	envelope cannot be recorded as this voucher's permanent identity, and ordered by
	preference rather than by position in the document.
	"""
	scopes = _find_all(root, "IMPORTRESULT") or ([root] if root is not None else [])
	for tag in GUID_TAGS:
		for scope in scopes:
			value = _tag_text(scope, tag)
			if _usable_tally_id(value):
				return value
	return ""


def parse_tally_response(xml: str) -> TallyResponse:
	raw = xml or ""
	if not raw.strip():
		return TallyResponse(ok=False, raw=raw, error="Empty response from Tally", error_kind=ERROR_PERMANENT)

	root = _parse_xml(raw)
	if root is None:
		return TallyResponse(
			ok=False,
			raw=raw,
			error=raw[:500] or "Unrecognised Tally response",
			error_kind=ERROR_PERMANENT,
		)

	# Every LINEERROR, not just the first: Tally reports one per rejected line and the
	# later ones are often the actionable ones.
	line_errors = [text for text in (_text_of(el) for el in _find_all(root, "LINEERROR")) if text]
	created = _as_int(_tag_text(root, "CREATED"))
	altered = _as_int(_tag_text(root, "ALTERED"))
	errors = _as_int(_tag_text(root, "ERRORS"))
	exceptions = _as_int(_tag_text(root, "EXCEPTIONS"))
	company = _tag_text(root, "CURRENTCOMPANY")
	guid = _extract_guid(root)

	error_parts = list(dict.fromkeys(line_errors))
	if errors:
		error_parts.append(f"ERRORS={errors}")
	if exceptions:
		error_parts.append(f"EXCEPTIONS={exceptions}")

	is_import = bool(_find_all(root, "IMPORTRESULT") or _find_all(root, "CREATED"))
	if is_import:
		ok = (created > 0 or altered > 0) and errors == 0 and exceptions == 0 and not line_errors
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
			company=company,
			error_kind="" if ok else ERROR_PERMANENT,
		)

	# Export / test-connection style response
	if _localname(root).upper() == "ENVELOPE" or "TALLY" in raw.upper():
		return TallyResponse(ok=True, raw=raw, guid=guid, company=company)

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


def is_link_local_hostname(hostname: str) -> bool:
	"""169.254.0.0/16 hosts cloud instance-metadata services — never a Tally gateway."""
	host = (hostname or "").strip().lower().rstrip(".")
	return host.startswith("169.254.") or host == "fe80::" or host.startswith("fe80:")


def validate_gateway_url(base_url: str) -> str:
	"""
	Return a normalized gateway URL, or raise ValueError.

	Guards the URL before any request carries the tunnel auth secrets to it.
	"""
	url = normalize_base_url(base_url)
	if not url:
		raise ValueError("Tally Base URL is required.")

	parsed = urlparse(url)
	if (parsed.scheme or "").lower() not in {"http", "https"}:
		raise ValueError("Tally Base URL must use http:// or https://.")

	host = parsed.hostname or ""
	if not host:
		raise ValueError("Tally Base URL has no host.")
	if is_link_local_hostname(host):
		raise ValueError("Link-local addresses (169.254.x.x) are not valid Tally gateways.")
	if not is_private_hostname(host) and (parsed.scheme or "").lower() != "https":
		raise ValueError("A public Tally gateway URL must use https://.")

	return url


def is_public_https_url(base_url: str) -> bool:
	parsed = urlparse(normalize_base_url(base_url))
	if (parsed.scheme or "").lower() != "https":
		return False
	return not is_private_hostname(parsed.hostname or "")
