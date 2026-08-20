// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tally Settings", {
	test_connection(frm) {
		frappe.call({
			method: "tally_connector.tally_connector.api.test_connection",
			args: {
				host: frm.doc.host,
				port: frm.doc.port,
				tally_company: frm.doc.tally_company,
			},
			freeze: true,
			freeze_message: __("Testing connection to Tally..."),
			callback(r) {
				if (!r.message) {
					return;
				}
				if (r.message.success) {
					frm.set_value("connection_status", r.message.message);
					frappe.show_alert({ message: r.message.message, indicator: "green" }, 5);
				} else {
					frm.set_value("connection_status", __("Error: {0}", [r.message.message]));
					frappe.show_alert({ message: r.message.message, indicator: "red" }, 7);
				}
			},
		});
	},
});
