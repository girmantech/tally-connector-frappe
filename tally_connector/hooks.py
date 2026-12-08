app_name = "tally_connector"
app_title = "Tally Connector"
app_publisher = "GirmanTech"
app_description = "Two-way sync between ERPNext and TallyPrime"
app_email = "sanjay.malik@girmantech.com"
app_license = "mit"

# Apps
# ------------------

required_apps = ["erpnext"]

add_to_apps_screen = [
	{
		"name": "tally_connector",
		"logo": "/assets/tally_connector/images/tally-connector.svg",
		"title": "Tally Connector",
		"route": "/desk/tally-connector",
	}
]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "tally_connector",
# 		"logo": "/assets/tally_connector/logo.png",
# 		"title": "Tally Connector",
# 		"route": "/tally_connector",
# 		"has_permission": "tally_connector.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/tally_connector/css/tally_connector.css"
# app_include_js = "/assets/tally_connector/js/tally_connector.js"

# include js, css files in header of web template
# web_include_css = "/assets/tally_connector/css/tally_connector.css"
# web_include_js = "/assets/tally_connector/js/tally_connector.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "tally_connector/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Payment Entry": ["public/js/tally_form.js", "public/js/payment_entry.js"],
	"Customer": ["public/js/tally_form.js", "public/js/party.js"],
	"Supplier": ["public/js/tally_form.js", "public/js/party.js"],
	"UOM": ["public/js/tally_form.js", "public/js/uom.js"],
	"Item Group": ["public/js/tally_form.js", "public/js/item_group.js"],
	"Item": ["public/js/tally_form.js", "public/js/item.js"],
	"Purchase Invoice": ["public/js/tally_form.js", "public/js/purchase_invoice.js"],
	"Sales Invoice": ["public/js/tally_form.js", "public/js/tally_sales_invoice.js"],
}
doctype_list_js = {
	"Tally Ledger Map": "public/js/tally_ledger_map_list.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "tally_connector/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "tally_connector.utils.jinja_methods",
# 	"filters": "tally_connector.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "tally_connector.install.before_install"
after_install = "tally_connector.install.after_install"
after_migrate = "tally_connector.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "tally_connector.uninstall.before_uninstall"
# after_uninstall = "tally_connector.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "tally_connector.utils.before_app_install"
# after_app_install = "tally_connector.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "tally_connector.utils.before_app_uninstall"
# after_app_uninstall = "tally_connector.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "tally_connector.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "tally_connector.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	"Purchase Invoice": {
		"after_insert": "tally_connector.tally_connector.sync.purchase_invoice.on_insert",
		"on_submit": "tally_connector.tally_connector.sync.purchase_invoice.on_submit",
		"on_cancel": "tally_connector.tally_connector.sync.purchase_invoice.on_cancel",
	},
	"Sales Invoice": {
		"after_insert": "tally_connector.tally_connector.sync.sales_invoice.on_insert",
		"on_submit": "tally_connector.tally_connector.sync.sales_invoice.on_submit",
		"on_cancel": "tally_connector.tally_connector.sync.sales_invoice.on_cancel",
	},
	"Payment Entry": {
		"after_insert": "tally_connector.tally_connector.sync.payment_entry.on_insert",
		"on_submit": "tally_connector.tally_connector.sync.payment_entry.on_submit",
		"on_cancel": "tally_connector.tally_connector.sync.payment_entry.on_cancel",
	},
	"Customer": {
		"after_insert": "tally_connector.tally_connector.sync.masters.on_insert",
		"on_update": "tally_connector.tally_connector.sync.masters.on_update",
		"on_trash": "tally_connector.tally_connector.sync.masters.on_trash",
	},
	"Supplier": {
		"after_insert": "tally_connector.tally_connector.sync.masters.on_insert",
		"on_update": "tally_connector.tally_connector.sync.masters.on_update",
		"on_trash": "tally_connector.tally_connector.sync.masters.on_trash",
	},
	"UOM": {
		"after_insert": "tally_connector.tally_connector.sync.stock_masters.on_insert",
		"on_update": "tally_connector.tally_connector.sync.stock_masters.on_update",
	},
	"Item Group": {
		"after_insert": "tally_connector.tally_connector.sync.stock_masters.on_insert",
		"on_update": "tally_connector.tally_connector.sync.stock_masters.on_update",
	},
	"Item": {
		"after_insert": "tally_connector.tally_connector.sync.stock_masters.on_insert",
		"on_update": "tally_connector.tally_connector.sync.stock_masters.on_update",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		# Every 5 minutes — retry due Pending Sync Logs
		"*/5 * * * *": [
			"tally_connector.tally_connector.tasks.retry_due_sync_logs",
		],
		"*/10 * * * *": [
			"tally_connector.tally_connector.sync.payment_inbound.poll_tally_payments",
		],
	},
	"hourly": [
		"tally_connector.tally_connector.tasks.check_tunnel_health",
	],
	"daily": [
		"tally_connector.tally_connector.tasks.purge_synced_xml",
		"tally_connector.tally_connector.tasks.discover_tally_masters",
	],
}

# Testing
# -------

# before_tests = "tally_connector.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "tally_connector.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "tally_connector.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "tally_connector.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["tally_connector.utils.before_request"]
# after_request = ["tally_connector.utils.after_request"]

# Job Events
# ----------
# before_job = ["tally_connector.utils.before_job"]
# after_job = ["tally_connector.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"tally_connector.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

