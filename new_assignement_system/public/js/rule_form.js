frappe.ui.form.on("New Assignement System Rule", {
	setup(frm) {
		// Cover asynchronous validation before Frappe starts the save request.
		const save = frm.save.bind(frm);
		const pending = new WeakMap();
		frm.save = function (...args) {
			const doc = frm.doc;
			const prior = pending.get(doc);
			// Frappe may leave the promise unsettled when validation stops
			// before AJAX. Cover the click burst and any active network save.
			const started = Date.now();
			if (prior && (started - prior.started < 1500 || frappe.ui.form.is_saving)) {
				return prior.request;
			}
			const request = Promise.resolve().then(() => save(...args)).finally(() => {
				if (pending.get(doc)?.request === request) pending.delete(doc);
			});
			pending.set(doc, {started, request});
			return request;
		};
		set_assign_user_query(frm);
	},

	refresh(frm) {
		load_team_members(frm);
		set_assign_user_query(frm);
	},

	team(frm) {
		load_team_members(frm);
		set_assign_user_query(frm);
	},
});

function load_team_members(frm) {
	const team = frm.doc.team;
	frm._nas_team_members = [];
	if (!team) {
		return;
	}

	frappe.call({
		method: "new_assignement_system.api.rules.get_team_members",
		args: {
			team: frm.doc.team,
		},
		callback(r) {
			if (frm.doc.team !== team) return;
			frm._nas_team_members = r.message || [];
			refresh_assign_user_query(frm);
		},
	});
}

function set_assign_user_query(frm) {
	const grid = frm.fields_dict.assign_to_users && frm.fields_dict.assign_to_users.grid;
	if (!grid) return;

	grid.get_field("user").get_query = () => {
		if (!frm.doc.team) {
			return {
				filters: {
					enabled: 1,
				},
			};
		}

		const members = frm._nas_team_members || [];
		return {
			filters: {
				name: ["in", members.length ? members : [""]],
				enabled: 1,
			},
		};
	};
}

function refresh_assign_user_query(frm) {
	const grid = frm.fields_dict.assign_to_users && frm.fields_dict.assign_to_users.grid;
	if (grid) {
		grid.refresh();
	}
}
