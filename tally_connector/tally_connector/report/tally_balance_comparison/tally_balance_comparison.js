// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

frappe.query_reports["Tally Balance Comparison"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			reqd: 1,
			default: frappe.defaults.get_user_default("Company"),
		},
		{
			fieldname: "as_on",
			label: __("As On"),
			fieldtype: "Date",
			reqd: 1,
			default: frappe.datetime.get_today(),
		},
		{
			fieldname: "view",
			label: __("View"),
			fieldtype: "Select",
			options: "Party\nBill",
			default: "Party",
		},
		{
			fieldname: "party_type",
			label: __("Party Type"),
			fieldtype: "Select",
			options: "\nCustomer\nSupplier",
		},
		{
			fieldname: "tally_ledger",
			label: __("Tally Ledger"),
			fieldtype: "Data",
			description: __("Bill view: one party's bills only"),
		},
		{
			fieldname: "only_differences",
			label: __("Only Differences"),
			fieldtype: "Check",
			default: 1,
		},
		{
			fieldname: "tolerance",
			label: __("Tolerance"),
			fieldtype: "Float",
			default: 1,
			description: __("A difference up to this amount counts as a match"),
		},
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (column.fieldname === "status" && data) {
			const color = { Match: "green", Different: "red" }[data.status] || "orange";
			value = `<span class="indicator-pill ${color}">${value}</span>`;
		}
		return value;
	},
};
