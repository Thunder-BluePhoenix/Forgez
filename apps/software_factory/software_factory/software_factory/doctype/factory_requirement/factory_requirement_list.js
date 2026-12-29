frappe.listview_settings["Factory Requirement"] = {
	get_indicator(doc) {
		const colour = {
			Open: "gray",
			"Needs a person": "yellow",
			"In progress": "blue",
			"Partly done": "orange",
			Done: "green",
			Dropped: "gray",
		}[doc.status];
		return [__(doc.status), colour, `status,=,${doc.status}`];
	},
};
