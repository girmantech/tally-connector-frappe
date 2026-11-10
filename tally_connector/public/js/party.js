// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

for (const doctype of ["Customer", "Supplier"]) {
	frappe.ui.form.on(doctype, {
		refresh(frm) {
			tally_connector_form.setup_form(frm, {
				method: "tally_connector.tally_connector.api.sync_party",
				args: { doctype: frm.doctype, name: frm.doc.name },
				freeze_message: __("Queueing Tally ledger sync..."),
			});
		},
	});
}
