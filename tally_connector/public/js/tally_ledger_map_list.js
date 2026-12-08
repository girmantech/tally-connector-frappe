// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.listview_settings["Tally Ledger Map"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Download CSV"), () => {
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
		});
		listview.page.add_inner_button(__("Import CSV"), () => {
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
							listview.refresh();
							if (r.message) {
								frappe.show_alert(
									{
										message: __(
											"Import: {0} mapped, {1} conflict, {2} skipped",
											[
												r.message.mapped || 0,
												r.message.conflict || 0,
												r.message.skipped || 0,
											]
										),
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
		});
		listview.page.add_inner_button(__("Auto-Match"), () => {
			frappe.call({
				method: "tally_connector.tally_connector.api.auto_match_ledgers",
				freeze: true,
				callback(r) {
					listview.refresh();
					if (r.message) {
						frappe.show_alert({
							message: __("Auto-match: {0} mapped, {1} unmapped, {2} ambiguous", [
								r.message.mapped || 0,
								r.message.unmapped || 0,
								r.message.ambiguous || 0,
							]),
							indicator: "blue",
						});
					}
				},
			});
		});
	},
};
