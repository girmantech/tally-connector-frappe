# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from tally_connector.tally_connector.custom_fields import CUSTOM_FIELDS


def after_install():
	setup_custom_fields()
	ensure_tally_agent_role()


def after_migrate():
	setup_custom_fields()
	ensure_tally_agent_role()


def setup_custom_fields():
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True, update=True)
	frappe.clear_cache()


def ensure_tally_agent_role():
	if frappe.db.exists("Role", "Tally Agent"):
		return
	role = frappe.get_doc(
		{
			"doctype": "Role",
			"role_name": "Tally Agent",
			"desk_access": 0,
		}
	)
	role.insert(ignore_permissions=True)
