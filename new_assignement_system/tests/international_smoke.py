"""Rollback-only routing exercise with synthetic records and simulated agent availability."""
from unittest.mock import patch
from uuid import uuid4

import frappe
from new_assignement_system.engine import international as routing, service


def run():
    frappe.only_for("System Manager")
    assert not routing.enabled()
    token = "routing-" + uuid4().hex
    settings = frappe._dict(enabled=1, enable_fresh_lead_limit=0, sync_team_from_lead_owner=0)
    try:
        with patch.object(frappe.db, "commit"), patch.object(frappe,"publish_realtime"), patch.object(
                routing,"enabled",return_value=True), patch.object(service,"get_settings",return_value=settings), patch.object(
                service,"sync_assignment_helpers") as sync, patch.object(service,"increment_agent") as count, patch.object(
                routing,"_is_eligible",return_value=True) as eligible, patch.object(service,"match_rule",return_value=None) as fallback:
            frappe.get_doc(dict(doctype="CRM Lead",name=token,phone="+14155552671",sr_lead_pipeline=token)).db_insert()
            rule = frappe.get_doc(dict(doctype=routing.RULE,name=token,pipeline=token,enabled=1,
                                       target_type="Single User",user="Administrator"))
            rule.validate()
            rule.db_insert()
            lead = routing.get_lead_context(token,for_update=True)
            assert routing.foreign(lead)["country_code"] == "US"
            assert routing.select(lead)[1] == "Administrator"
            eligible.return_value = False
            assert service.auto_assign_lead(token)["status"] == "skipped"
            fallback.assert_called_once()
            assert not frappe.db.get_value(routing.RULE,rule.name,"last_assigned_user")
            eligible.return_value = True
            result = service.auto_assign_lead(token)
            assert result["status"] == "ok", result
            sync.assert_called_once()
            count.assert_called_once()
            assert frappe.db.get_value(routing.RULE,rule.name,"last_assigned_user") == "Administrator"
            assert frappe.db.get_value("CRM Lead",token,"lead_owner") == "Administrator"
            assert not routing.ready(routing.get_lead_context(token))
            for action, selection in (("Assigned", "assigned"), ("Skipped", "fallback")):
                entries = frappe.get_all("New Assignement System Log", filters={"lead":token, "action":action},
                    fields=["rule", "metadata_snapshot"])
                assert any(not entry.rule and (meta := frappe.parse_json(entry.metadata_snapshot or "{}")).get("international_rule") == rule.name
                    and meta.get("selection")==selection for entry in entries), action
            assert frappe.db.count("New Assignement System Log",{"lead":token,"action":"Assigned"}) == 1
    finally:
        frappe.db.rollback()
    assert not frappe.db.exists("CRM Lead",token)
    return "Routing, unavailable fallback, owner update and rollback passed"
