from unittest import TestCase
from unittest.mock import patch

import frappe

from new_assignement_system import jobs
from new_assignement_system.engine import queue
from new_assignement_system.settings import DEFAULT_SETTINGS


class TestPrimaryReady(TestCase):
	def setUp(self):
		self.settings = frappe._dict(DEFAULT_SETTINGS.copy())
		self.settings.update(default_queue="dedicated", inline_assign_on_insert=0)
		self.enter_patch(patch.object(jobs, "get_settings", return_value=self.settings))

	def enter_patch(self, patcher):
		self.addCleanup(patcher.stop)
		return patcher.start()

	@patch.object(frappe, "enqueue")
	def test_notification_uses_configured_queue_once(self, dispatch):
		jobs.enqueue_completed_primaries(["A", "A", "B"])
		dispatch.assert_called_once_with(
			"new_assignement_system.jobs.release_completed_primaries",
			queue="dedicated", timeout=300, names=["A", "B"],
		)

	@patch.object(frappe, "enqueue")
	def test_disabled_settings_prevent_dispatch_and_processing(self, dispatch):
		for field in ("enabled", "queue_enabled", "enable_dedupe_readiness_check", "auto_assign_on_insert"):
			with self.subTest(field=field), patch.dict(self.settings, {field: 0}):
				jobs.enqueue_completed_primaries(["A"])
				self.assertEqual(jobs.release_completed_primaries(["A"]), 0)
		dispatch.assert_not_called()

	@patch("new_assignement_system.integrations.dedupe._has_field", return_value=True)
	@patch.object(jobs, "set_assignment_state")
	@patch.object(queue, "enqueue_lead", return_value="Q")
	@patch.object(jobs, "get_lead_context")
	def test_stale_notifications_and_duplicate_checks(self, context, enqueue, state, has_field):
		base = dict(sr_assignment_stage="Waiting for Dedupe", sr_dedupe_stage="Completed",
			sr_dedupe_result="Primary", sr_assignment_next_attempt_at="2099-01-01 00:00:00")
		for change in [
			{"lead_owner": "manual"}, {"sr_assignment_stage": "Cancelled"},
			{"sr_assignment_stage": "Capacity Hold"}, {"sr_assignment_stage": "Queued"},
			{"sr_dedupe_stage": "Pending"}, {"sr_dedupe_result": "Duplicate"},
			{"sr_is_duplicate": 1}, {"converted": 1}, {"sr_is_archived": 1},
		]:
			with self.subTest(change=change):
				context.return_value = frappe._dict({**base, **change})
				self.assertEqual(jobs.release_completed_primaries(["A"]), 0)
		enqueue.assert_not_called()
		context.return_value = frappe._dict(base)
		with patch.object(frappe.db, "commit") as commit, patch.object(jobs, "process_assignment_queue_item") as process:
			process.side_effect = lambda item: commit.assert_called_once_with()
			self.assertEqual(jobs.release_completed_primaries(["A"]), 1)
			process.assert_called_once_with("Q")
			context.assert_called_with("A", for_update=True)
			enqueue.assert_called_once_with("A", event_type="Insert", process_now=False, new_only=True)
			enqueue.return_value = None
			self.assertEqual(jobs.release_completed_primaries(["A"]), 0)
			process.assert_called_once_with("Q")

	def test_existing_queue_item_is_not_taken_over(self):
		with patch.object(frappe.db, "exists", return_value=True), patch.object(frappe.db, "get_value", return_value="Q"):
			self.assertIsNone(queue.enqueue_lead("A", process_now=False, new_only=True))
			self.assertEqual(queue.enqueue_lead("A"), "Q")
