// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Customer", {
	refresh(frm) {
		add_tally_sync_button(frm);
	},
});

frappe.ui.form.on("Supplier", {
	refresh(frm) {
		add_tally_sync_button(frm);
	},
});

function add_tally_sync_button(frm) {
	if (frm.is_new()) {
		return;
	}
	if (!frappe.model.can_write(frm.doctype)) {
		return;
	}

	const already_synced = frm.doc.tally_sync_status === "Synced" && frm.doc.tally_guid;
	frm.add_custom_button(
		already_synced ? __("Sync to Tally (already synced)") : __("Sync to Tally"),
		() => {
			frappe.call({
				method: "tally_connector.tally_connector.api.sync_party",
				args: { doctype: frm.doctype, name: frm.doc.name },
				freeze: true,
				freeze_message: __("Queueing Tally ledger sync..."),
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
}
