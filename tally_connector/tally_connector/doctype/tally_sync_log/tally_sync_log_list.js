// Copyright (c) 2026, GirmanTech and contributors
// For license information, please see license.txt

// Skipped rows are Tally vouchers or masters that are not this connector's business. They are
// kept so they are not fetched again, and hidden by default so real failures stand out; clear the filter to see them.
frappe.listview_settings["Tally Sync Log"] = {
	filters: [["status", "!=", "Skipped"]],
	get_indicator(doc) {
		const colors = {
			Synced: "green",
			Failed: "red",
			Pending: "orange",
			"In Progress": "blue",
			Skipped: "gray",
		};
		return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
	},
};
