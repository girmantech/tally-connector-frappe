// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tally Sync Log", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		const already_synced =
			frm.doc.status === "Synced" && (frm.doc.tally_masterid || frm.doc.tally_guid);
		frm.add_custom_button(__("Retry / Sync to Tally"), () => {
			frappe.call({
				method: "tally_connector.tally_connector.api.retry_sync_log",
				args: { name: frm.doc.name },
				freeze: true,
				freeze_message: __("Queueing Tally sync..."),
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
		}).toggleClass("btn-primary", !already_synced);
	},
});
