from uuid import uuid4

import frappe
from frappe.utils import cint, now_datetime
from new_assignement_system.engine.context import get_lead_context, get_pipeline
from new_assignement_system.engine.eligibility import _is_eligible
from new_assignement_system.engine.audit import log_assignment
from new_assignement_system.integrations.dedupe import evaluate_assignment_readiness
from new_assignement_system.settings import get_settings
from .international_numbers import classify

RULE = "International Routing Rule"


def enabled():
    return bool(cint(frappe.db.get_single_value("International Routing Settings","enabled")))


def foreign(row):
    data = classify(str(row.get("mobile_no") or "").strip() or row.get("phone"))
    return data if data and data["classification"] == "international" else None


def rotation(rule):
    if rule.target_type == "Single User":
        return [rule.user]
    users = [m.user for m in rule.members if m.enabled]
    if rule.last_assigned_user in users:
        start = users.index(rule.last_assigned_user) + 1
        return users[start:] + users[:start]
    return users


def select(row, lock=False):
    pipeline = get_pipeline(row)
    key = pipeline and frappe.db.get_value(RULE, {"active_pipeline":pipeline}, "name", for_update=lock)
    if not key:
        return None, None, "No international pipeline rule"
    rule = frappe.get_doc(RULE, key, for_update=lock)
    for user in rotation(rule):
        state = frappe.db.get_value("New Assignement System Agent State", {"agent":user},
                                    "*", as_dict=True, for_update=lock)
        if state and not cint(state.active):
            continue
        if _is_eligible(state or frappe._dict(agent=user), None, row):
            return rule, user, ""
    return rule, None, "No eligible international agent"


def advance_rotation(key, user):
    # Called inside the assignment transaction, before the fresh-capacity path commits.
    frappe.db.set_value(RULE, key, dict(last_assigned_user=user, last_assigned_at=now_datetime()))


def route(row, event_type, queue, assign):
    if row.get("lead_owner") or not enabled() or not foreign(row):
        return
    rule, user, reason = select(row, lock=True)
    key = rule.name if rule else None
    if user:
        result = assign(row.name, user, reason=f"International routing rule {key}",
                        strategy="Round Robin" if rule.target_type == "Agent Group" else "Single User",
                        triggered_by=event_type, queue=queue, ignore_permissions=True, international_rule=key)
        if result["status"] == "ok":
            return result
        if result.get("reason") != "fresh_lead_limit_reached":
            return result
        reason = "International target reached capacity"
    log_assignment(lead=row.name, action="Skipped", reason=f"{key or 'International routing'} - {reason}. Using default assignment",
                   triggered_by=event_type, queue=queue,
                   metadata_snapshot=frappe.as_json(dict(international_rule=key, selection="fallback", fallback=reason)))


def ready(row):
    return not row.lead_owner and foreign(row) and evaluate_assignment_readiness(row,get_settings())[0]


@frappe.whitelist()
def preview(after=""):
    frappe.only_for("System Manager")
    names = frappe.get_all("CRM Lead",filters=[["lead_owner","is","not set"],["name",">",after]],
                           order_by="name",pluck="name",limit_page_length=100)
    rows = []
    for name in names:
        row = get_lead_context(name)
        if not ready(row):
            continue
        _, user, reason = select(row)
        data = foreign(row)
        rows.append(dict(name=name,pipeline=get_pipeline(row),country=data["country"],
                         phone="********"+data["e164"][-4:],target=user or reason))
    token = uuid4().hex
    frappe.cache().set_value("nas:intl:"+token,(frappe.session.user,[r["name"] for r in rows]),expires_in_sec=600)
    return dict(rows=rows,token=token,after=names[-1] if len(names)==100 else "")


@frappe.whitelist(methods=["POST"])
def process(token, selected):
    from .queue import enqueue_lead
    frappe.only_for("System Manager")
    preview = frappe.cache().get_value("nas:intl:"+token)
    if not get_settings().queue_enabled:
        frappe.throw("Enable the existing assignment queue before processing previews")
    if not preview or preview[0] != frappe.session.user or not enabled() or not get_settings().enabled:
        frappe.throw("Enable routing and refresh preview")
    names = set(frappe.parse_json(selected))
    if not names.issubset(preview[1]):
        raise frappe.PermissionError
    count = 0
    for name in sorted(names):
        row = get_lead_context(name, for_update=True)
        if ready(row):
            enqueue_lead(name, event_type="Bulk", international_preview=True)
            count += 1
    frappe.cache().delete_value("nas:intl:"+token)
    return count
