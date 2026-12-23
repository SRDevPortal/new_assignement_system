frappe.ui.form.on("International Routing Settings", {
    refresh(frm) {
        const api = "new_assignement_system.engine.international.";
        frm.add_custom_button(__("Manage Routing Rules"), () => frappe.set_route("List","International Routing Rule"));
        async function preview(after="") {
            const data = await frappe.xcall(api+"preview",{after});
            const dialog = new frappe.ui.Dialog({
                title: __("Unowned international leads · proposed assignment"),
                fields: [{fieldname:"items",fieldtype:"HTML"}],
                primary_action_label: __("Queue selected leads"),
                async primary_action() {
                    const selected = dialog.$wrapper.find("input:checked").map((i,el) => el.value).get();
                    if (!selected.length) return;
                    const count = await frappe.xcall(api+"process",{selected,token:data.token});
                    dialog.hide();
                    frappe.msgprint(__("{0} leads submitted", [count]));
                }
            });
            const body = dialog.fields_dict.items.$wrapper;
            if (!data.rows.length) body.text(__("No eligible international leads in this batch."));
            for (const row of data.rows) {
                const label = $("<label class='d-block'>").text(" "+[row.name,row.pipeline,row.country,row.phone,row.target].join(" · ")).appendTo(body);
                $("<input type='checkbox'>").val(row.name).prependTo(label);
            }
            if (data.after) dialog.set_secondary_action(() => { dialog.hide(); preview(data.after); });
            if (data.after) dialog.set_secondary_action_label(__("Next batch"));
            dialog.show();
        }
        frm.add_custom_button(__("Preview unassigned leads"), () => preview());
    }
});
