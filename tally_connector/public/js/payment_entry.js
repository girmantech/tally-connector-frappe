// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Payment Entry", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1) {
			return;
		}
		if (!frappe.model.can_write("Payment Entry")) {
			return;
		}

		const already_synced = frm.doc.tally_sync_status === "Synced" && frm.doc.tally_guid;
		frm.add_custom_button(
			already_synced ? __("Sync to Tally (already synced)") : __("Sync to Tally"),
			() => {
				frappe.call({
					method: "tally_connector.tally_connector.api.sync_payment_entry",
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
			},
			__("Tally")
		);
	},
});
