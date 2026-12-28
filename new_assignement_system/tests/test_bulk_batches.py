from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from new_assignement_system import jobs, settings
from new_assignement_system.api import manual
from new_assignement_system.engine import service


class BulkAssignmentTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.db = stack.enter_context(patch.object(frappe, "db", MagicMock()))
        self.enqueue = stack.enter_context(patch.object(frappe, "enqueue"))
        self.assign = stack.enter_context(patch.object(service, "assign_lead", return_value={"status": "ok"}))
        self.config = frappe._dict(bulk_queue="short", bulk_inline_limit=20)
        stack.enter_context(patch.object(jobs, "get_settings", return_value=self.config))
        stack.enter_context(patch.object(manual, "get_settings", return_value=self.config))
        stack.enter_context(patch("frappe.utils.background_jobs.get_queues_timeout",
                                  return_value={"long": 1500, "short": 300, "bulk": 1200}))
        for name in ("ensure_can_manage_assignment", "ensure_target_in_managed_team",
                     "ensure_can_manage_lead", "get_lead_context", "get_pipeline", "agent_allowed_for_pipeline"):
            setattr(self, name, stack.enter_context(patch.object(manual, name)))

    def test_dedicated_queue_and_fallback(self):
        for name, expected in (("bulk", "bulk"), ("short", "long"), ("missing", "long"), ("", "long")):
            self.assertEqual(settings.get_bulk_queue({"bulk_queue": name}), expected)

    def test_api_to_worker_in_order_with_skipped_rows(self):
        leads = [str(i) for i in range(43)]
        self.assign.side_effect = lambda lead, *a, **kw: {"status": "skipped" if lead == "20" else "ok"}
        result = manual.assign_crm_leads(leads, "agent")
        self.assertEqual(result, {"status": "queued", "count": 43})
        self.assertEqual(self.ensure_can_manage_lead.call_count, 43)
        self.assign.assert_not_called()
        for count in (20, 40, 43):
            self.enqueue.assert_called_once()
            call = self.enqueue.call_args
            self.assertEqual(call.args[0], "new_assignement_system.jobs.bulk_assign_batch")
            self.assertEqual(call.kwargs["queue"], "long")
            self.enqueue.reset_mock()
            result = jobs.bulk_assign_batch(**{k:v for k,v in call.kwargs.items() if k not in ("queue", "timeout")})
            self.assertEqual(self.db.commit.call_count, count)
        self.enqueue.assert_not_called()
        self.assertEqual(result, {"status": "ok", "updated": 42, "skipped": 1})
        self.assertEqual([c.args[0] for c in self.assign.call_args_list], leads)

    def test_denied_lead_prevents_entire_enqueue(self):
        self.ensure_can_manage_lead.side_effect = [None] * 20 + [frappe.PermissionError()]
        with self.assertRaises(frappe.PermissionError):
            manual.assign_crm_leads([str(i) for i in range(21)], "agent")
        self.enqueue.assert_not_called()

    def test_failed_lead_never_queues_tail(self):
        self.assign.side_effect = ValueError("invalid")
        with self.assertRaises(ValueError):
            jobs.bulk_assign_batch(list(range(21)), "agent")
        self.enqueue.assert_not_called()

    def test_failed_handoff_is_visible(self):
        self.enqueue.side_effect = RuntimeError("queue unavailable")
        with self.assertRaises(RuntimeError):
            jobs.bulk_assign_batch(list(range(21)), "agent")
        self.assertEqual(self.db.commit.call_count, 20)

    def test_manual_flag_for_inline_and_queued_changes(self):
        with (patch.object(frappe, "session", frappe._dict(user="manager")),
              patch.object(manual, "assign_lead", return_value={"status": "ok"}) as assign,
              patch.object(manual, "clear_lead_assignment") as clear,
              patch.object(service, "clear_lead_assignment") as bulk_clear):
            manual.assign_crm_leads(["L"], "mis")
            manual.clear_crm_leads(["L"])
            jobs.bulk_assign(["L"], "mis")
            jobs.bulk_clear(["L"])
            for action in (assign, clear, self.assign, bulk_clear):
                self.assertTrue(action.call_args.kwargs["manual"])


class OwnerChangeTests(TestCase):
    def test_form_owner_change_preserves_initial_job_and_duplicate_review(self):
        from new_assignement_system.events import crm_lead
        settings = frappe._dict(enabled=1, enable_fresh_lead_limit=0)
        doc = MagicMock(name="lead")
        doc.name = "L"
        doc.has_value_changed.return_value = True
        doc.as_dict.return_value = {}
        with (patch.object(crm_lead, "get_settings", return_value=settings),
              patch.object(crm_lead, "cancel_superseded_work") as cancel,
              patch.object(crm_lead, "set_assignment_state") as state,
              patch.object(crm_lead, "sync_assignment_helpers"),
              patch.object(crm_lead, "evaluate_assignment_readiness") as ready):
            doc.get_doc_before_save.return_value = None
            crm_lead.on_update(doc)
            cancel.assert_not_called()
            state.assert_not_called()
            doc.get_doc_before_save.return_value = {"name":"L"}
            for owner, allowed, stage in (("mis", True, "Assigned"), ("mis", False, "Review Required"),
                                          (None, True, "Cancelled")):
                doc.get.return_value = owner
                ready.return_value = (allowed, False, "")
                crm_lead.on_update(doc)
                cancel.assert_called_once_with("L")
                cancel.reset_mock()
                self.assertEqual(state.call_args.args, ("L", stage))

    def test_same_owner_cancels_retry_only_after_readiness_passes(self):
        with (patch.object(frappe, "db", MagicMock()),
              patch.object(service, "get_settings", return_value=frappe._dict(sync_team_from_lead_owner=0)),
              patch.object(service, "get_lead_context", return_value=frappe._dict(lead_owner="mis")),
              patch.object(service, "evaluate_assignment_readiness") as ready,
              patch.object(service, "cancel_superseded_work") as cancel,
              patch.object(service, "_skip"), patch.object(service, "snapshot_json"),
              patch.object(service, "log_assignment"), patch.object(service, "sync_assignment_helpers"),
              patch.object(service, "set_assignment_state") as state):
            ready.return_value = (False, False, "not ready")
            service.assign_lead("L", "mis", manual=True)
            cancel.assert_not_called()
            ready.return_value = (True, False, "")
            service.assign_lead("L", "mis", manual=True)
            cancel.assert_called_once_with("L")
            self.assertEqual(state.call_args.args, ("L", "Assigned"))
            self.assertEqual(state.call_args.kwargs["rule"], "")
