// Shared by the forms of the app. Frappe loads it with each of them, so it defines things once.

frappe.provide("forgez");

if (!forgez.ready) {
	forgez.ready = true;

	const text = (value) => frappe.utils.escape_html(String(value ?? ""));
	const LEVELS = ["read", "work", "approve"];

	/** Whether the person's ForgeZ sign-in allows this. Without one, buttons first ask for it. */
	forgez.can = (frm, access) => {
		const who = frm.doc.__onload?.signed_in;
		return !who || LEVELS.indexOf(who.access) >= LEVELS.indexOf(access);
	};

	forgez.sign_in = (project, then) => {
		const dialog = new frappe.ui.Dialog({
			title: __("Sign in to ForgeZ: {0}", [text(project)]),
			fields: [
				{
					fieldname: "token",
					fieldtype: "Password",
					label: __("Your ForgeZ token"),
					reqd: 1,
					no_strength_check: 1,
					description: __(
						"The one you use for the ForgeZ dashboard. This site does not keep it, only a session that ends after 14 days."
					),
				},
			],
			primary_action_label: __("Sign in"),
			async primary_action({ token }) {
				const { message } = await frappe.call({
					method: "software_factory.access.sign_in",
					args: { project, token },
					freeze: true,
				});
				dialog.hide();
				frappe.show_alert({
					message: __("Signed in as {0}", [text(message.operator)]),
					indicator: "green",
				});
				then(message);
			},
		});
		dialog.show();
	};

	/** Run a command as the person, after a sign-in if they need one. */
	forgez.as_person = (frm, project, run) => {
		if (frm.doc.__onload?.signed_in) return run();
		forgez.sign_in(project, (who) => {
			frm.doc.__onload = { ...frm.doc.__onload, signed_in: who };
			frm.refresh();
			run();
		});
	};

	/** The site follows a moment after the controller, so look again until it has. */
	forgez.follow = (frm) => {
		for (const seconds of [2, 5, 10]) {
			setTimeout(() => {
				if (cur_frm === frm && !frm.is_dirty()) frm.reload_doc();
			}, seconds * 1000);
		}
	};

	forgez.criteria_table = (rows, columns) => {
		const head = columns.map((c) => `<th>${text(c)}</th>`).join("");
		const body = rows
			.map((cells) => `<tr>${cells.map((c) => `<td>${c}</td>`).join("")}</tr>`)
			.join("");
		return `<div class="table-responsive"><table class="table table-bordered">
			<thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
	};

	forgez.state = (state) =>
		__(
			frappe
				.unscrub(String(state).toLowerCase())
				.replace(/\b(Ci|Pr)\b/, (short) => short.toUpperCase())
		);

	// Project

	frappe.ui.form.on("Factory Project", {
		after_save: (frm) => forgez.follow(frm),
		refresh(frm) {
			if (frm.is_new()) return;
			const who = frm.doc.__onload?.signed_in;
			const act = (action) =>
				forgez.as_person(frm, frm.doc.name, async () => {
					await frappe.call({
						method: "software_factory.actions.act_on_project",
						args: { name: frm.doc.name, action },
						freeze: true,
					});
					forgez.follow(frm);
				});
			frm.set_intro(
				who
					? __("You act in ForgeZ as {0}, with {1} access.", [
							text(who.operator),
							text(who.access),
					  ])
					: __("You have not signed in to ForgeZ for this project, so you can only read."),
				who ? "blue" : "yellow"
			);
			if (who) {
				frm.add_custom_button(__("Sign out of ForgeZ"), async () => {
					await frappe.call({
						method: "software_factory.access.sign_out",
						args: { project: frm.doc.name },
					});
					frm.reload_doc();
				});
			} else {
				frm.add_custom_button(__("Sign in to ForgeZ"), () =>
					forgez.sign_in(frm.doc.name, () => frm.reload_doc())
				);
			}
			if (!frm.doc.following) return;
			frm.add_custom_button(__("Update now"), async () => {
				await frappe.call({
					method: "software_factory.actions.sync_now",
					args: { project: frm.doc.name },
				});
				forgez.follow(frm);
			});
			const group = __("ForgeZ");
			if (frm.doc.state === "Running") {
				if (forgez.can(frm, "work")) {
					frm.add_custom_button(__("Pause: start no more agents"), () => act("pause"), group);
				}
			} else if (forgez.can(frm, "approve")) {
				frm.add_custom_button(__("Resume"), () => act("resume"), group);
			}
			if (frm.doc.state !== "Stopped" && forgez.can(frm, "work")) {
				frm.add_custom_button(
					__("Stop every agent now"),
					() =>
						frappe.confirm(
							__(
								"This ends every run now. Each task then waits until a person retries it."
							),
							() => act("halt")
						),
					group
				);
			}
		},
	});

	// Requirement

	frappe.ui.form.on("Factory Requirement", {
		refresh(frm) {
			if (frm.is_new()) {
				frm.get_field("coverage").$wrapper.empty();
				return;
			}
			const coverage = frm.doc.__onload?.coverage || [];
			const rows = (frm.doc.criteria || []).map((row, i) => {
				const order = coverage[i];
				return [
					row.idx,
					text(row.criterion),
					order
						? frappe.utils.get_form_link("Factory Work Order", order.name, true)
						: __("Not sent yet"),
					order ? forgez.state(order.state) : "",
				];
			});
			frm.get_field("coverage").$wrapper.html(
				forgez.criteria_table(rows, ["#", __("Criterion"), __("Work order"), __("State")])
			);
			if (!frm.doc.dropped && frm.perm[0]?.write && forgez.can(frm, "work")) {
				frm.add_custom_button(__("Create work order"), () => {
					if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
					forgez.as_person(frm, frm.doc.project, () => create(frm, coverage));
				}).addClass("btn-primary");
			}
		},
	});

	function create(frm, coverage) {
		const dialog = new frappe.ui.Dialog({
			title: __("Create work order"),
			fields: [
				{
					fieldname: "title",
					fieldtype: "Data",
					label: __("Title"),
					reqd: 1,
					length: 200,
					default: frm.doc.title,
				},
				{
					fieldname: "criteria",
					fieldtype: "MultiCheck",
					sort_options: false,
					label: __("Criteria it must meet"),
					options: frm.doc.criteria.map((row, i) => ({
						label: text(row.criterion),
						value: String(i),
						checked: !coverage[i],
					})),
				},
				{
					fieldtype: "HTML",
					options: `<p class="text-muted">${__(
						"This makes a draft. No agent starts until someone approves it."
					)}</p>`,
				},
			],
			primary_action_label: __("Create draft"),
			async primary_action({ title, criteria }) {
				if (!criteria?.length) {
					return frappe.msgprint(__("Choose at least one criterion."));
				}
				const { message: name } = await frappe.call({
					method: "software_factory.actions.create_work_order",
					args: {
						requirement: frm.doc.name,
						title,
						criteria: JSON.stringify(
							criteria.map((i) => frm.doc.criteria[Number(i)].criterion)
						),
					},
					freeze: true,
				});
				dialog.hide();
				frappe.show_alert(__("Created {0}. Opening it…", [text(name)]));
				for (let i = 0; i < 20; i++) {
					if (await frappe.db.exists("Factory Work Order", name)) {
						return frappe.set_route("Form", "Factory Work Order", name);
					}
					await new Promise((done) => setTimeout(done, 1000));
				}
				frappe.msgprint(
					__("ForgeZ has {0}, but it is not on this site yet. Look at the project's last problem.", [
						text(name),
					])
				);
			},
		});
		dialog.show();
	}

	// Work order

	const WAITING = {
		DRAFT: __("Read the description and the criteria, then approve or cancel."),
		REVIEW_PENDING: __("Tests and QA passed. Review and merge the pull request in Gitea."),
	};

	frappe.ui.form.on("Factory Work Order", {
		refresh(frm) {
			const doc = frm.doc;
			frm.disable_save();
			const found = Object.fromEntries(
				JSON.parse(doc.qa_findings || "[]").map((f) => [f.criterion, f])
			);
			const rows = JSON.parse(doc.acceptance || "[]").map((criterion, i) => [
				i + 1,
				text(criterion),
				text(found[i + 1]?.result || __("Not checked")),
				text(found[i + 1]?.evidence),
			]);
			frm.get_field("evidence").$wrapper.html(
				forgez.criteria_table(rows, ["#", __("Criterion"), __("QA"), __("Evidence")])
			);
			if (doc.__onload?.stale) {
				frm.set_intro(
					__("This site has not heard from ForgeZ for some minutes, so this may be old."),
					"red"
				);
			} else if (WAITING[doc.state]) {
				frm.set_intro(WAITING[doc.state], "yellow");
			} else if (["BLOCKED", "ESCALATED"].includes(doc.state)) {
				frm.set_intro(text(doc.reason), "red");
			}

			const act = (action, args = {}) =>
				forgez.as_person(frm, doc.project, async () => {
					await frappe.call({
						method: "software_factory.actions.act_on_work_order",
						args: { name: doc.name, action, ...args },
						freeze: true,
					});
					frappe.show_alert({ message: __("Done in ForgeZ"), indicator: "green" });
					forgez.follow(frm);
				});
			const button = (access, label, run, group) =>
				forgez.can(frm, access) && frm.add_custom_button(label, run, group);
			const more = __("More");
			const stopped = ["BLOCKED", "ESCALATED"].includes(doc.state);

			if (doc.state === "DRAFT") {
				button("approve", __("Approve"), () => act("approve", { revision: doc.revision }));
			}
			if (stopped) button("approve", __("Retry"), () => retry(act));
			if (doc.state === "BLOCKED" && doc.pr_number) {
				button("work", __("Read CI again"), () => act("recheck"), more);
			}
			if (doc.state === "REVIEW_PENDING") {
				button("work", __("Ask the reviewers"), () => act("request-review"), more);
			}
			if (!["MERGED", "CANCELLED"].includes(doc.state)) {
				if (doc.paused) button("work", __("Resume"), () => act("resume"), more);
				else button("work", __("Pause"), () => act("pause"), more);
				button(
					"work",
					__("Cancel work order"),
					() =>
						frappe.confirm(
							__("Cancel {0}? This stops its agent and cannot be undone.", [
								text(doc.name),
							]),
							() => act("cancel")
						),
					more
				);
			}
		},
	});

	function retry(act) {
		frappe.prompt(
			[
				{
					fieldname: "note",
					fieldtype: "Small Text",
					label: __("Note for the agents"),
					description: __("Answer the question, or say what to do differently."),
				},
				{ fieldname: "add_budget_usd", fieldtype: "Float", label: __("Add to the limit (USD)") },
				{ fieldname: "rewrite_tests", fieldtype: "Check", label: __("Write the tests again") },
			],
			(values) => act("retry", values),
			__("Retry"),
			__("Retry")
		);
	}
}
