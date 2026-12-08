// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

// The Tally part of every synced form, in one place: status indicator, "Sync to Tally",
// "View Sync Log". Loaded before each form's own script (hooks.py, doctype_js as a list).

frappe.provide("tally_connector_form");

tally_connector_form.STATUS_COLORS = { Pending: "orange", Synced: "green", Failed: "red" };

// options: method (whitelisted sync call), freeze_message, submitted_only (a submittable
// document can sync only once submitted), args (the call's args; default { name }),
// push (false: the document comes from Tally, so no "Sync to Tally" button;).
tally_connector_form.setup_form = function (frm, options) {
	if (frm.is_new()) {
		return;
	}
	const status = frm.doc.tally_sync_status;

	if (status) {
		frm.dashboard.add_indicator(
			__("Tally: {0}", [__(status)]),
			tally_connector_form.STATUS_COLORS[status] || "gray"
		);
		if (frappe.model.can_read("Tally Sync Log")) {
			frm.add_custom_button(
				__("View Sync Log"),
				() => {
					frappe.set_route("List", "Tally Sync Log", {
						reference_doctype: frm.doctype,
						reference_name: frm.doc.name,
					});
				},
				__("Tally")
			);
		}
	}

	if (options.push === false || (options.submitted_only && frm.doc.docstatus !== 1)) {
		return;
	}
	if (!frappe.model.can_write(frm.doctype)) {
		return;
	}
	const already_synced = status === "Synced" && frm.doc.tally_guid;
	frm.add_custom_button(
		already_synced ? __("Sync to Tally (already synced)") : __("Sync to Tally"),
		() => {
			frappe.call({
				method: options.method,
				args: options.args || { name: frm.doc.name },
				freeze: true,
				freeze_message: options.freeze_message,
				callback(r) {
					frm.reload_doc();
					if (r.message && r.message.message) {
						frappe.show_alert(
							{
								message: r.message.message,
								indicator: r.message.ok ? "blue" : "red",
							},
							6
						);
					}
				},
			});
		},
		__("Tally")
	);
};
