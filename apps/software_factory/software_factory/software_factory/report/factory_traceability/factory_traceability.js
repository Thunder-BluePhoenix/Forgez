frappe.query_reports["Factory Traceability"] = {
	filters: [
		{ fieldname: "project", label: __("Project"), fieldtype: "Link", options: "Factory Project" },
		{
			fieldname: "requirement",
			label: __("Requirement"),
			fieldtype: "Link",
			options: "Factory Requirement",
		},
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: "\nOpen\nNeeds a person\nIn progress\nPartly done\nDone\nDropped",
		},
	],
	// Criteria are people's own words, so show them as text and not as HTML.
	formatter(value, row, column, data, original) {
		if (column.fieldtype === "Data") return frappe.utils.escape_html(String(value ?? ""));
		return original(value, row, column, data);
	},
};
