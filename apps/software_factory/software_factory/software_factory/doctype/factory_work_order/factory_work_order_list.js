frappe.listview_settings["Factory Work Order"] = {
	hide_name_column: false,
	get_indicator(doc) {
		const colour =
			{
				DRAFT: "yellow",
				REVIEW_PENDING: "yellow",
				BLOCKED: "red",
				ESCALATED: "red",
				MERGED: "green",
				CANCELLED: "gray",
			}[doc.state] || "blue";
		return [__(frappe.unscrub(doc.state.toLowerCase())), colour, `state,=,${doc.state}`];
	},
};
