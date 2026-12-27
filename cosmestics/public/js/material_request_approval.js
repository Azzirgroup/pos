// Approve moves a whole transfer request in one step, Reject stops it. Offered
// only while nothing has moved against it: stock is also moved with an ordinary
// Stock Entry, and then there is nothing left to decide. The server decides who
// may — see `cosmestics.api.stock`.
frappe.ui.form.on("Material Request", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1 || frm.doc.cosmestics_approval !== "Pending") return;
		if (flt(frm.doc.per_ordered) > 0 || flt(frm.doc.per_received) > 0 || frm.doc.status === "Stopped") return;

		frm.add_custom_button(__("Approve & move stock"), () => {
			frappe.confirm(__("Approve {0} and move the stock now?", [frm.doc.name]), () =>
				frappe
					.call({
						method: "cosmestics.api.stock.approve_transfer",
						args: { name: frm.doc.name },
						freeze: true,
					})
					.then((r) => {
						frappe.show_alert({ message: r.message.message, indicator: "green" });
						frm.reload_doc();
					})
			);
		}, __("Approval"));

		frm.add_custom_button(__("Reject"), () => {
			frappe.prompt(
				{ fieldname: "reason", fieldtype: "Small Text", label: __("Why (optional)") },
				(values) =>
					frappe
						.call({
							method: "cosmestics.api.stock.reject_transfer",
							args: { name: frm.doc.name, reason: values.reason },
							freeze: true,
						})
						.then((r) => {
							frappe.show_alert({ message: r.message.message, indicator: "red" });
							frm.reload_doc();
						}),
				__("Reject {0}", [frm.doc.name]),
				__("Reject")
			);
		}, __("Approval"));
	},
});
