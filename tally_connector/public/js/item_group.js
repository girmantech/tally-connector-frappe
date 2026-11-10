// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Item Group", {
	refresh(frm) {
		tally_connector_form.setup_form(frm, {
			method: "tally_connector.tally_connector.api.sync_item_group",
			freeze_message: __("Queueing Tally Stock Group sync..."),
		});
	},
});
