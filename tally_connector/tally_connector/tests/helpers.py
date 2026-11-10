# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Shared fixtures for Tally Connector sync tests. Not a test module itself."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import frappe

from tally_connector.tally_connector.tally_client import TallyResponse

TEST_TALLY_COMPANY = "Test Tally Co"
TEST_ERP_COMPANY = "_Test Company"

# Sync Rules are opt-in: without a row the hooks do nothing.
# Tests that need other rules pass configure_settings(sync_rules=[...]).
DEFAULT_TEST_SYNC_RULES = (
	"Supplier",
	"Customer",
	"Purchase Invoice",
	"Payment Entry (Pay)",
)


def configure_settings(**overrides) -> "frappe.Document":
	"""Enable the connector against a fake endpoint. No real HTTP call is ever made in
	these tests -- TallyClient.post_xml is always patched via mock_tally_responses."""
	settings = frappe.get_single("Tally Settings")
	settings.enabled = 1
	settings.tally_base_url = "http://192.168.1.50:9000"
	settings.tally_company = TEST_TALLY_COMPANY
	settings.erpnext_company = TEST_ERP_COMPANY
	settings.tally_supplier_parent = "Sundry Creditors"
	settings.tally_customer_parent = "Sundry Debtors"
	settings.set(
		"sync_rules",
		[{"document": doc, "direction": "ERPNext to Tally", "enabled": 1} for doc in DEFAULT_TEST_SYNC_RULES],
	)
	for key, value in overrides.items():
		settings.set(key, value)
	settings.save(ignore_permissions=True)
	frappe.db.commit()
	return settings


CONNECTOR_JOB_PREFIX = "tally_connector.tally_connector."


def isolate_from_workers(test) -> list:
	"""
	Keep connector background jobs out of the real RQ queue for this test.

	With `bench start` running, workers picked up jobs queued by sync_* during a test, raced
	the test's own process_sync_log calls, and made real HTTP calls to the fake Tally URL --
	opening the site-wide circuit breaker for later tests.
	Connector jobs are recorded instead of queued; other apps' jobs are untouched.
	Returns the list of recorded (method, kwargs).
	"""
	from tally_connector.tally_connector.sync import circuit

	recorded: list = []
	real_enqueue = frappe.enqueue

	def _enqueue(method, *args, **kwargs):
		name = method if isinstance(method, str) else f"{method.__module__}.{method.__qualname__}"
		if name.startswith(CONNECTOR_JOB_PREFIX):
			recorded.append((name, kwargs))
			return None
		return real_enqueue(method, *args, **kwargs)

	patcher = patch("frappe.enqueue", _enqueue)
	patcher.start()
	test.addCleanup(patcher.stop)
	circuit.close_circuit()
	test.addCleanup(circuit.close_circuit)
	return recorded


def disable_connector():
	frappe.db.set_single_value("Tally Settings", "enabled", 0)
	frappe.db.commit()


def map_account(
	account_name: str,
	tally_ledger_name: str,
	tally_company: str = TEST_TALLY_COMPANY,
	erp_company: str = TEST_ERP_COMPANY,
	status: str = "Mapped",
) -> "frappe.Document":
	"""Accounts stay on the manual-mapping path (out of auto-sync scope); tests set up
	a Mapped row directly rather than exercising Discovery/Auto-Match."""
	existing = frappe.db.get_value(
		"Tally Ledger Map",
		{"tally_company": tally_company, "erp_doctype": "Account", "erp_name": account_name},
		"name",
	)
	doc = frappe.get_doc("Tally Ledger Map", existing) if existing else frappe.new_doc("Tally Ledger Map")
	doc.tally_company = tally_company
	doc.erp_doctype = "Account"
	doc.erp_name = account_name
	doc.erp_company = erp_company
	doc.status = status
	doc.mapping_source = "Manual"
	doc.tally_ledger_name = tally_ledger_name if status == "Mapped" else ""
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return doc


@contextmanager
def mock_tally_responses(*responses: TallyResponse):
	"""
	Patch TallyClient.post_xml so no test ever makes a real HTTP call.

	Yields the list of request XML strings actually sent, in order -- tests assert on
	its length (e.g. zero) to prove a blocked/waiting row never touched Tally.
	"""
	calls: list[str] = []
	iterator = iter(responses)
	last = responses[-1] if responses else TallyResponse(ok=False, raw="", error="No mocked response configured")

	def _fake_post_xml(self, xml, timeout=None):
		calls.append(xml)
		return next(iterator, last)

	with patch("tally_connector.tally_connector.tally_client.TallyClient.post_xml", _fake_post_xml):
		yield calls


def ensure_fiscal_year_for_today(company: str = TEST_ERP_COMPANY) -> None:
	"""_Test Company's fixture Fiscal Years don't cover every calendar year (there is a
	deliberate gap), so make sure today's falls inside one before posting a voucher."""
	from frappe.utils import today

	from erpnext.accounts.utils import get_fiscal_year

	try:
		get_fiscal_year(today(), company=company)
	except Exception:
		year = frappe.utils.getdate(today()).year
		frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": f"Tally Connector Test FY {year}",
				"year_start_date": f"{year}-01-01",
				"year_end_date": f"{year}-12-31",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()


def ensure_test_bank_account(company: str = TEST_ERP_COMPANY, name: str = "_Test Bank") -> str:
	"""
	The standard Chart of Accounts gives every test company a "Bank Accounts" group
	but no leaf Bank account under it, so create one on demand instead of depending
	on a specific test site's fixture history.
	"""
	full_name = f"{name} - {frappe.get_cached_value('Company', company, 'abbr')}"
	if frappe.db.exists("Account", full_name):
		return full_name
	parent = frappe.db.get_value(
		"Account", {"company": company, "account_name": "Bank Accounts", "is_group": 1}, "name"
	)
	doc = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": name,
			"company": company,
			"parent_account": parent,
			"account_type": "Bank",
			"is_group": 0,
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name


def ok_response(guid: str) -> TallyResponse:
	return TallyResponse(
		ok=True,
		raw=f"<ENVELOPE><CREATED>1</CREATED><LASTMASTERID>{guid}</LASTMASTERID></ENVELOPE>",
		guid=guid,
		created=1,
	)


def failed_response(error: str, error_kind: str = "permanent") -> TallyResponse:
	return TallyResponse(ok=False, raw="", error=error, error_kind=error_kind)
