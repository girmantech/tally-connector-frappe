# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from tally_connector.tally_connector.custom_fields import CUSTOM_FIELDS


def after_install():
	setup_custom_fields()
	add_sync_rules()


def after_migrate():
	setup_custom_fields()


def setup_custom_fields():
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True, update=True)
	frappe.clear_cache()


def add_sync_rules():
	"""
	One Sync Rule row per document, switched off, each in the only direction the connector moves it: a
	new site shows what can sync and the user switches on what they want. Rows already there are kept.
	"""
	from tally_connector.tally_connector.doctype.tally_settings.tally_settings import FIXED_DIRECTIONS

	settings = frappe.get_single("Tally Settings")
	if settings.get("sync_rules"):
		return
	documents = frappe.get_meta("Tally Sync Rule").get_field("document").options.split("\n")
	for document in [d for d in documents if d]:
		settings.append(
			"sync_rules", {"document": document, "enabled": 0, "direction": FIXED_DIRECTIONS[document]}
		)
	settings.save(ignore_permissions=True)


def before_uninstall():
	"""Frappe leaves an app's Scheduled Job Types behind; the scheduler would then call code that is gone."""
	for name in frappe.get_all(
		"Scheduled Job Type", filters={"method": ["like", "tally_connector.%"]}, pluck="name"
	):
		frappe.delete_doc("Scheduled Job Type", name, ignore_permissions=True, force=True)
