// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tally Settings", {
	refresh(frm) {
		if (!frm.is_new()) {
			frm.add_custom_button(
				__("Download Mapping CSV"),
				() => open_mapping_csv(),
				__("Tally")
			);
			frm.add_custom_button(
				__("Import Mapping CSV"),
				() => prompt_mapping_csv_import(),
				__("Tally")
			);
			frm.add_custom_button(
				__("Pull Payments from Tally"),
				() => pull_tally_payments(),
				__("Tally")
			);
		}
	},
	fetch_tally_companies(frm) {
		frappe.call({
			method: "tally_connector.tally_connector.api.fetch_tally_companies",
			args: {
				existing_rows: frm.doc.tally_companies || [],
				tally_base_url: frm.doc.tally_base_url,
			},
			freeze: true,
			freeze_message: __("Listing companies loaded in Tally..."),
			callback(r) {
				frm.reload_doc();
				if (r.message && r.message.message) {
					frappe.show_alert({ message: r.message.message, indicator: "green" }, 7);
				}
			},
		});
	},
	test_connection(frm) {
		frappe.call({
			method: "tally_connector.tally_connector.api.test_connection",
			args: {
				tally_base_url: frm.doc.tally_base_url,
				tally_company: frm.doc.tally_company,
			},
			freeze: true,
			freeze_message: __("Testing connection to Tally..."),
			callback(r) {
				if (!r.message) {
					return;
				}
				// The server already persisted connection_status via set_single_value;
				// reload instead of frm.set_value so a read-only probe doesn't leave the
				// form "Not Saved" for a value the user never typed.
				frm.reload_doc();
				if (r.message.success) {
					frappe.show_alert({ message: r.message.message, indicator: "green" }, 5);
				} else {
					frappe.show_alert({ message: r.message.message, indicator: "red" }, 7);
				}
			},
		});
	},
	discover_ledgers(frm) {
		frappe.call({
			method: "tally_connector.tally_connector.api.discover_masters",
			freeze: true,
			freeze_message: __("Discovering Tally ledgers and groups..."),
			callback(r) {
				frm.reload_doc();
				if (r.message && r.message.message) {
					frappe.show_alert({ message: r.message.message, indicator: "green" }, 7);
				}
			},
		});
	},
	auto_match_ledgers() {
		frappe.call({
			method: "tally_connector.tally_connector.api.auto_match_ledgers",
			freeze: true,
			freeze_message: __("Auto-matching ERPNext records to Tally ledgers..."),
			callback(r) {
				if (r.message) {
					const s = r.message;
					frappe.show_alert(
						{
							message:
								__("Auto-match: {0} mapped, {1} unmapped, {2} ambiguous", [
									s.mapped || 0,
									s.unmapped || 0,
									s.ambiguous || 0,
								]) +
								(s.godowns && s.godowns.created
									? " · " + __("Godowns: {0} new", [s.godowns.created])
									: "") +
								(s.rate_ledgers
									? " · " +
									  __("GST rate ledgers: {0} new, {1} to choose by hand", [
											s.rate_ledgers.created || 0,
											s.rate_ledgers.ambiguous || 0,
									  ])
									: ""),
							indicator: "blue",
						},
						8
					);
					show_godown_result(s.godowns);
				}
			},
		});
	},
});

function pull_tally_payments() {
	frappe.prompt(
		[
			{
				fieldname: "from_date",
				fieldtype: "Date",
				label: __("From Date"),
				description: __("Leave empty to continue from the last pull."),
			},
		],
		(values) => {
			frappe.call({
				method: "tally_connector.tally_connector.api.pull_tally_payments",
				args: { from_date: values.from_date || null },
				freeze: true,
				freeze_message: __("Reading payments from Tally..."),
				callback(r) {
					if (r.message && r.message.message) {
						frappe.msgprint({
							title: __("Tally Payments"),
							message: r.message.message,
							indicator: r.message.ok ? "green" : "orange",
						});
					}
				},
			});
		},
		__("Pull Payments from Tally"),
		__("Pull")
	);
}

function open_mapping_csv() {
	frappe.call({
		method: "tally_connector.tally_connector.api.download_mapping_csv",
		callback(r) {
			if (!r.message) {
				return;
			}
			const blob = new Blob([r.message], { type: "text/csv;charset=utf-8" });
			const url = URL.createObjectURL(blob);
			const a = document.createElement("a");
			a.href = url;
			a.download = "tally-ledger-map.csv";
			a.click();
			URL.revokeObjectURL(url);
		},
	});
}

function prompt_mapping_csv_import() {
	const d = new frappe.ui.Dialog({
		title: __("Import Mapping CSV"),
		fields: [
			{
				fieldname: "csv",
				fieldtype: "Code",
				label: __("CSV"),
				reqd: 1,
				options: "CSV",
			},
		],
		primary_action_label: __("Import"),
		primary_action(values) {
			frappe.call({
				method: "tally_connector.tally_connector.api.import_mapping_csv",
				args: { content: values.csv },
				freeze: true,
				callback(r) {
					d.hide();
					if (r.message) {
						frappe.show_alert(
							{
								message: __("Import: {0} mapped, {1} conflict, {2} skipped", [
									r.message.mapped || 0,
									r.message.conflict || 0,
									r.message.skipped || 0,
								]),
								indicator: "blue",
							},
							8
						);
					}
				},
			});
		},
	});
	d.show();
}

function show_godown_result(godowns) {
	// Once any warehouse is mapped, a voucher from an unmapped one is refused: say which.
	if (!godowns || !godowns.unmatched || !godowns.unmatched.length) return;
	if (!(godowns.created || godowns.kept)) return;
	frappe.msgprint({
		title: __("Warehouses without a Tally godown"),
		indicator: "orange",
		message:
			__(
				"Vouchers from these warehouses will be refused until they are mapped in Tally Godown Map:"
			) +
			"<br><br>" +
			godowns.unmatched.map((w) => frappe.utils.escape_html(w)).join("<br>"),
	});
}

// Each document moves one way only; the row shows it as soon as the document is chosen.
const TALLY_RULE_DIRECTIONS = {
	"Payment Entry (Pay)": "Tally to ERPNext",
	"Payment Entry (Receive)": "Tally to ERPNext",
};
frappe.ui.form.on("Tally Sync Rule", {
	document(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.model.set_value(
			cdt,
			cdn,
			"direction",
			TALLY_RULE_DIRECTIONS[row.document] || "ERPNext to Tally"
		);
	},
});
