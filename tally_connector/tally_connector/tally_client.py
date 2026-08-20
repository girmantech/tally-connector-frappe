# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Thin Tally XML HTTP client. Owns the transport; xml_builder owns the envelopes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import requests

from tally_connector.tally_connector.xml_builder import build_current_company_xml

GUID_TAGS = ("LASTVCHID", "LASTVOUCHERID", "LASTMASTERID", "GUID", "MASTERID")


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
	extras: dict = field(default_factory=dict)


class TallyClient:
	def __init__(self, host: str, port: int = 9000, timeout: int = 30):
		host = (host or "").strip()
		if host.startswith("http://") or host.startswith("https://"):
			base = host.rstrip("/")
		else:
			base = f"http://{host}"
		self.endpoint = f"{base}:{int(port)}"
		self.timeout = timeout
		self.last_request_xml = ""
		self.last_response_xml = ""

	@classmethod
	def from_settings(cls, settings) -> TallyClient:
		return cls(host=settings.host, port=settings.port)

	def post_xml(self, xml: str, timeout: int | None = None) -> TallyResponse:
		self.last_request_xml = xml or ""
		try:
			response = requests.post(
				self.endpoint,
				data=self.last_request_xml.encode("utf-8"),
				headers={"Content-Type": "text/xml; charset=utf-8"},
				timeout=timeout if timeout is not None else self.timeout,
			)
			self.last_response_xml = response.text or ""
			if response.status_code != 200:
				return TallyResponse(
					ok=False,
					raw=self.last_response_xml,
					error=f"HTTP {response.status_code} from Tally at {self.endpoint}",
				)
			return parse_tally_response(self.last_response_xml)
		except requests.RequestException as exc:
			self.last_response_xml = ""
			return TallyResponse(ok=False, raw="", error=f"Could not reach Tally at {self.endpoint}: {exc}")

	def test_connection(self, expected_company: str = "") -> TallyResponse:
		result = self.post_xml(build_current_company_xml(), timeout=15)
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
			return result

		if result.raw and ("<ENVELOPE" in result.raw.upper() or "Tally" in result.raw):
			result.ok = True
			result.error = ""
			return result

		if not result.ok:
			return result

		result.ok = bool(result.raw)
		if not result.ok:
			result.error = result.error or "Empty response from Tally"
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
		return TallyResponse(ok=False, raw=raw, error="Empty response from Tally")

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
		)

	# Export / test-connection style response
	if "<ENVELOPE" in raw.upper() or "TALLY" in raw.upper():
		return TallyResponse(
			ok=True,
			raw=raw,
			guid=guid,
			company=extract_tag(raw, "CURRENTCOMPANY"),
		)

	return TallyResponse(ok=False, raw=raw, error=raw[:500] or "Unrecognised Tally response")
