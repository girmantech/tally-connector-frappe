// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Payment Entry", {
	refresh(frm) {
		tally_connector_form.setup_form(frm, {
			method: "tally_connector.tally_connector.api.sync_payment_entry",
			freeze_message: __("Queueing Tally sync..."),
			submitted_only: true,
			// Payments come from Tally: status and log only.
			push: false,
		});
	},
});
