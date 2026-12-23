import frappe
from frappe.model.document import Document


class InternationalRoutingRule(Document):
    def validate(self):
        self.active_pipeline = self.pipeline if self.enabled else None
        if self.target_type == "Single User":
            if not self.user or self.members:
                frappe.throw("Select one user and clear group members.")
        elif self.target_type == "Agent Group":
            users = [m.user for m in self.members]
            if self.user or not users or len(users) != len(set(users)):
                frappe.throw("Clear the single user and select distinct group members.")
        else:
            frappe.throw("Choose a target type.")
