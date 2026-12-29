frappe.listview_settings["Factory Work Order"] = {
	add_fields: ["state"],
	get_indicator(doc) {
		if (!doc.state) return;
		const colour =
			{
				DRAFT: "yellow",
				REVIEW_PENDING: "yellow",
				BLOCKED: "red",
				ESCALATED: "red",
				MERGED: "green",
				CANCELLED: "gray",
			}[doc.state] || "blue";
		const label = frappe
			.unscrub(doc.state.toLowerCase())
			.replace(/\b(Ci|Pr)\b/, (short) => short.toUpperCase());
		return [__(label), colour, `state,=,${doc.state}`];
	},
};
