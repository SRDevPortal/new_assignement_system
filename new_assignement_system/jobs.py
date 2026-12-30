from __future__ import annotations

import time

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from new_assignement_system.engine.queue import capacity_delay, due_queue_names, enqueue_queue_item, mark_retry, try_lock
from new_assignement_system.engine.contention import AssignmentBusy
from new_assignement_system.engine.context import get_lead_context
from new_assignement_system.engine.lead_state import set_assignment_state
from new_assignement_system.engine.service import auto_assign_lead, auto_unassign_lead
from new_assignement_system.integrations.dedupe import evaluate_assignment_readiness
from new_assignement_system.number_privacy import sanitize_for_storage
from new_assignement_system.settings import (
	FRESH_SLOT_REFILL_TRIGGER_SCHEDULER,
	FRESH_SLOT_REFILL_TRIGGER_STATUS_CHANGE,
	get_settings,
	should_run_fresh_slot_auto_refill,
)

FRESH_REFILL_SCAN_MULTIPLIER = 5


def enqueue_scheduler_maintenance() -> None:
	"""Keep recurring scans out of the shared pool when isolation is provisioned."""
	from frappe.utils.background_jobs import get_queues_timeout
	settings = get_settings()
	if not settings.enabled:
		return
	known = get_queues_timeout()
	queue = settings.get("scheduler_queue")
	if queue not in known:
		queue = settings.default_queue if settings.default_queue in known else "short"
	for method in ("release_assignment_waiting_leads", "sync_agent_login_status", "enqueue_unassigned_fresh_leads"):
		frappe.enqueue("new_assignement_system.jobs." + method, queue=queue,
			timeout=300, enqueue_after_commit=True,
			job_id="nas-maintenance-" + method, deduplicate=True)


def process_assignment_queue_item(queue_name: str) -> dict | None:
	try:
		row = try_lock(queue_name)
	except frappe.QueryTimeoutError:
		# NOWAIT contention: the owning job or the due-work scanner handles it.
		frappe.db.rollback()
		return None
	if not row:
		frappe.db.rollback()
		return None
	# Manual changes lock the lead first. Never wait on it while holding
	# the queue claim. Rollback leaves this job eligible for the due scan.
	try:
		leads = frappe.db.sql(
			"select lead_owner from `tabCRM Lead` where name=%s for update nowait", (row.lead,)
		)
	except frappe.QueryTimeoutError:
		frappe.db.rollback()
		return None
	if not leads:
		frappe.db.set_value(
			"New Assignement System Queue",
			queue_name,
			{"status": "Cancelled", "error": "CRM Lead no longer exists", "locked_by": None, "locked_at": None},
			update_modified=True,
		)
		frappe.db.commit()
		return {"status": "cancelled", "reason": "lead_missing"}

	try:
		if row.event_type in ("Insert", "Fresh FIFO") and leads[0][0]:
			frappe.db.set_value("New Assignement System Queue", queue_name, {
				"status": "Cancelled", "next_retry_at": None, "error": None,
				"locked_by": None, "locked_at": None,
			})
			frappe.db.commit()
			return {"status": "cancelled", "reason": "already_owned"}
		if row.event_type == "Bulk" and frappe.parse_json(
			frappe.db.get_value("New Assignement System Queue", queue_name, "metadata_snapshot") or "{}"
		).get("international_preview"):
			from new_assignement_system.engine import international
			lead = international.get_lead_context(row.lead, for_update=True)
			if not international.enabled() or not international.ready(lead):
				frappe.db.set_value("New Assignement System Queue", queue_name, {
					"status": "Skipped", "locked_by": None, "locked_at": None,
				})
				frappe.db.commit()
				return {"status": "skipped"}
		set_assignment_state(row.lead, "Processing", reason=f"Processing {row.event_type}", increment_attempts=True)
		if row.event_type == "Unassign":
			result = auto_unassign_lead(row.lead, event_type=row.event_type, queue=queue_name)
			status = "Cancelled" if result.get("status") == "ok" else "Skipped"
		else:
			result = auto_assign_lead(row.lead, event_type=row.event_type, queue=queue_name)
			status = "Assigned" if result.get("status") == "ok" else "Skipped"
		# Capacity/rotation services may commit before returning. A manual
		# action can have cancelled this claim while the locks were released.
		if not frappe.db.sql(
			"""select name from `tabNew Assignement System Queue`
			where name=%s and status='Processing' and locked_by=%s for update nowait""",
			(queue_name, row.locked_by),
		):
			frappe.db.rollback()
			return {"status": "cancelled", "reason": "superseded"}
		values = {
			"status": status,
			"error": None,
			"locked_by": None,
			"locked_at": None,
		}
		if cint(get_settings().enable_fresh_slot_auto_refill) and _should_retry_capacity_skip(result):
			waits = int(row.get("capacity_waits") or 0) + 1
			delay = capacity_delay(queue_name, waits)
			values.update(
				{
					"status": "Retry",
					"next_retry_at": add_to_date(now_datetime(), seconds=delay),
					"attempts": max(0, row.attempts - 1),
					"error": sanitize_for_storage(str(result.get("reason") or ""))[:1000],
				}
			)
			if frappe.db.has_column("New Assignement System Queue", "capacity_waits"):
				values["capacity_waits"] = waits
			# Keep the independent waiting-lead scanner on the same due time.
			set_assignment_state(row.lead, "Capacity Hold", reason=result.get("reason"), retry_seconds=delay)
		frappe.db.set_value(
			"New Assignement System Queue",
			queue_name,
			values,
			update_modified=True,
		)
		frappe.db.commit()
		return result
	except Exception as exc:
		busy = isinstance(exc, AssignmentBusy)
		error = str(exc) if busy else frappe.get_traceback()
		frappe.db.rollback()
		try:
			mark_retry(queue_name, error, row.attempts, claim=row, busy=busy)
		except frappe.QueryTimeoutError:
			# A competing claim owns the row. The due scan recovers rolled-back work.
			frappe.db.rollback()
			return None
		frappe.db.commit()
		return None


def _should_retry_capacity_skip(result: dict | None) -> bool:
	if not result or result.get("status") != "skipped":
		return False
	return "fresh lead limit" in str(result.get("reason") or "").lower()


def process_due_short_queue(limit: int | None = None) -> None:
	from new_assignement_system.engine.queue import recover_abandoned_claims
	settings = get_settings()
	if not settings.enabled or not cint(settings.queue_enabled):
		return
	recover_abandoned_claims()
	for queue_name in due_queue_names(limit):
		enqueue_queue_item(queue_name, queue=settings.default_queue)


def _can_release_primaries(settings) -> bool:
	return all(cint(settings.get(key)) for key in (
		"enabled", "auto_assign_on_insert", "queue_enabled", "enable_dedupe_readiness_check",
	))


def enqueue_completed_primaries(names: list[str]) -> None:
	"""Called after dedupe commits. Avoid running assignment inside the merge worker."""
	settings = get_settings()
	if names and _can_release_primaries(settings):
		frappe.enqueue(
			"new_assignement_system.jobs.release_completed_primaries",
			queue=settings.default_queue, timeout=300, names=list(dict.fromkeys(names)),
		)


def release_completed_primaries(names: list[str]) -> int:
	settings = get_settings()
	if not _can_release_primaries(settings):
		return 0
	return _release_waiting(names, settings, completed_only=True)


def release_assignment_waiting_leads(limit: int | None = None) -> int:
	"""Independently release leads whose configured readiness fields now allow assignment."""
	settings = get_settings()
	if not settings.enabled or not frappe.db.has_column("CRM Lead", "sr_assignment_stage"):
		return 0

	limit = int(limit or settings.queue_batch_size or 100)
	_reconcile_assigned_duplicates(limit)
	_reconcile_owned_primary_states(limit)
	rows = frappe.db.sql(
		"""
		select name
		from `tabCRM Lead`
		where ifnull(lead_owner, '') = ''
		  and sr_assignment_stage in ('Waiting for Dedupe', 'Waiting for Agent', 'Capacity Hold')
		  and (sr_assignment_next_attempt_at is null or sr_assignment_next_attempt_at <= %(now)s)
		order by coalesce(sr_assignment_next_attempt_at, creation) asc
		limit %(limit)s
		""",
		{"now": now_datetime(), "limit": limit},
		as_dict=True,
	)
	return _release_waiting([item.name for item in rows], settings)


def _release_waiting(names, settings, *, completed_only=False) -> int:
	from new_assignement_system.engine.queue import enqueue_lead

	released = 0
	for name in names:
		# A periodic scan and the completion job can see the same lead.
		# Lock before checking its current stage, even with an old SQL snapshot.
		try:
			row = get_lead_context(name, for_update=True)
		except (frappe.QueryTimeoutError, frappe.DoesNotExistError):
			continue
		if row.get("lead_owner"):
			continue
		stage = row.get("sr_assignment_stage")
		if completed_only:
			if (
				stage != "Waiting for Dedupe"
				or row.get("sr_dedupe_stage") != "Completed"
				or row.get("sr_dedupe_result") != "Primary"
			):
				continue
		elif stage not in ("Waiting for Dedupe", "Waiting for Agent", "Capacity Hold"):
			continue
		allowed, terminal, reason = evaluate_assignment_readiness(row, settings)
		if not allowed:
			set_assignment_state(
				name,
				"Skipped Duplicate" if terminal else "Waiting for Dedupe",
				reason=reason,
				retry_seconds=None if terminal else int(settings.assignment_readiness_retry_seconds or 60),
			)
			continue

		if completed_only and len(names) == 1:
			# Already on the configured assignment worker. Commit the pending item
			# before claiming it so the due scan can recover an interrupted job.
			# Never take over older work, including a capacity retry.
			item = enqueue_lead(name, event_type="Insert", process_now=False, new_only=True)
			if not item:
				return 0
			frappe.db.commit()
			process_assignment_queue_item(item)
			return 1

		set_assignment_state(name, "Ready", reason="Assignment prerequisites are ready")
		if cint(settings.queue_enabled):
			if enqueue_lead(name, event_type="Insert", process_now=True):
				released += 1
		else:
			auto_assign_lead(name, event_type="Insert")
			released += 1
	return released


def _reconcile_assigned_duplicates(limit: int) -> int:
	if not frappe.db.has_column("CRM Lead", "sr_dedupe_result"):
		return 0
	rows = frappe.db.sql(
		"""
		select name
		from `tabCRM Lead`
		where ifnull(lead_owner, '') != ''
		  and (
			ifnull(sr_dedupe_result, '') = 'Duplicate'
			or ifnull(sr_is_duplicate, 0) = 1
			or ifnull(sr_is_archived, 0) = 1
		  )
		  and ifnull(sr_assignment_stage, '') != 'Review Required'
		order by modified asc
		limit %(limit)s
		""",
		{"limit": limit},
		as_dict=True,
	)
	for row in rows:
		set_assignment_state(
			row.name,
			"Review Required",
			reason="Assigned lead was later classified as a duplicate; ownership was preserved",
		)
	return len(rows)


def _reconcile_owned_primary_states(limit: int) -> int:
	if not frappe.db.has_column("CRM Lead", "sr_dedupe_result"):
		return 0
	rows = frappe.db.sql(
		"""
		select name
		from `tabCRM Lead`
		where ifnull(lead_owner, '') != ''
		  and sr_dedupe_stage = 'Completed'
		  and sr_dedupe_result = 'Primary'
		  and sr_assignment_stage in ('Waiting for Dedupe', 'Ready', 'Queued', 'Failed')
		order by modified asc
		limit %(limit)s
		""",
		{"limit": limit},
		as_dict=True,
	)
	for row in rows:
		set_assignment_state(row.name, "Assigned", reason="Existing owner retained after dedupe")
	return len(rows)


def retry_failed_queue() -> None:
	frappe.db.sql(
		"""
		update `tabNew Assignement System Queue`
		set status = 'Retry',
			next_retry_at = %s
		where status = 'Failed'
		  and attempts < 5
		""",
		now_datetime(),
	)


def enqueue_unassigned_fresh_leads(limit: int | None = None) -> int:
	from new_assignement_system.engine.eligibility import get_fresh_lead_status
	from new_assignement_system.engine.queue import enqueue_lead
	from new_assignement_system.engine.service import can_auto_assign_lead

	settings = get_settings()
	if (
		not settings.enabled
		or not cint(settings.enable_fresh_lead_limit)
		or not should_run_fresh_slot_auto_refill(FRESH_SLOT_REFILL_TRIGGER_SCHEDULER, settings)
	):
		return 0

	fresh_status = get_fresh_lead_status(settings)
	if not fresh_status:
		return 0

	conditions = [
		"(lead_owner is null or lead_owner = '')",
		"status = %(fresh_status)s",
	]
	if frappe.db.has_column("CRM Lead", "converted"):
		conditions.append("ifnull(converted, 0) = 0")
	if frappe.db.has_column("CRM Lead", "sr_is_archived"):
		conditions.append("ifnull(sr_is_archived, 0) = 0")

	rows = frappe.db.sql(
		f"""
		select name
		from `tabCRM Lead`
		where {" and ".join(conditions)}
		order by creation asc
		limit %(limit)s
		""",
		{
			"fresh_status": fresh_status,
			"limit": int(limit or settings.queue_batch_size or 100),
		},
		as_dict=True,
	)

	queued = 0
	for row in rows:
		if not can_auto_assign_lead(row.name, event_type="Fresh FIFO"):
			continue
		if enqueue_lead(row.name, event_type="Fresh FIFO", priority=20, process_now=False):
			queued += 1
	return queued


def enqueue_fresh_refill_for_agent(agent: str | None, *, max_slots: int | None = None) -> None:
	settings = get_settings()
	if not agent or not settings.enabled or not cint(settings.enable_fresh_lead_limit):
		return
	if not should_run_fresh_slot_auto_refill(FRESH_SLOT_REFILL_TRIGGER_STATUS_CHANGE, settings):
		return

	cache_key = f"new_assignement_system:fresh_refill_agent:{agent}"
	if frappe.cache().get_value(cache_key):
		return
	frappe.cache().set_value(cache_key, 1, expires_in_sec=5)

	frappe.enqueue(
		"new_assignement_system.jobs.refill_fresh_slots_for_agent",
		queue=settings.default_queue,
		timeout=300,
		agent=agent,
		max_slots=max_slots,
	)


def refill_fresh_slots_for_agent(agent: str, max_slots: int | None = None) -> dict:
	from new_assignement_system.engine.context import get_lead_context
	from new_assignement_system.engine.eligibility import (
		agent_has_fresh_lead_capacity,
		get_agent_fresh_lead_count,
		get_candidate_agents,
		get_fresh_lead_status,
	)
	from new_assignement_system.engine.rules import match_rule
	from new_assignement_system.engine.service import assign_lead

	settings = get_settings()
	if not agent or not settings.enabled or not cint(settings.enable_fresh_lead_limit):
		return {"status": "skipped", "reason": "disabled", "assigned": 0}
	if not should_run_fresh_slot_auto_refill(FRESH_SLOT_REFILL_TRIGGER_STATUS_CHANGE, settings):
		return {"status": "skipped", "reason": "mode_disabled", "assigned": 0}

	fresh_status = get_fresh_lead_status(settings)
	if not fresh_status:
		return {"status": "skipped", "reason": "missing_fresh_status", "assigned": 0}

	limit = int(settings.fresh_lead_limit_per_agent or 0)
	if limit <= 0:
		return {"status": "skipped", "reason": "missing_limit", "assigned": 0}

	current_count = get_agent_fresh_lead_count(agent, fresh_status)
	available_slots = max(0, limit - current_count)
	if max_slots is not None:
		available_slots = min(available_slots, int(max_slots or 0))
	if available_slots <= 0:
		return {"status": "skipped", "reason": "no_capacity", "assigned": 0}

	candidates = _unassigned_fresh_lead_names(
		fresh_status,
		limit=max(int(settings.queue_batch_size or 100), available_slots * FRESH_REFILL_SCAN_MULTIPLIER),
	)

	assigned = []
	checked = 0
	for lead in candidates:
		if len(assigned) >= available_slots:
			break
		checked += 1
		row = get_lead_context(lead)
		rule = match_rule(row, event_type="Fresh FIFO")
		if not rule:
			continue
		rule_candidates = get_candidate_agents(rule, row)
		if not any(candidate.get("agent") == agent for candidate in rule_candidates):
			continue
		if not agent_has_fresh_lead_capacity(agent, row, settings=settings):
			break

		result = assign_lead(
			lead,
			agent,
			reason=f"Fresh slot refill by rule {rule.name}",
			rule=rule.name,
			strategy=rule.get("strategy"),
			triggered_by="Fresh FIFO",
			ignore_permissions=True,
		)
		frappe.db.commit()
		if result.get("status") == "ok":
			assigned.append(lead)

	return {"status": "ok", "agent": agent, "assigned": len(assigned), "leads": assigned, "checked": checked}


def _unassigned_fresh_lead_names(fresh_status: str, *, limit: int) -> list[str]:
	conditions = [
		"(lead_owner is null or lead_owner = '')",
		"status = %(fresh_status)s",
	]
	if frappe.db.has_column("CRM Lead", "converted"):
		conditions.append("ifnull(converted, 0) = 0")
	if frappe.db.has_column("CRM Lead", "sr_is_archived"):
		conditions.append("ifnull(sr_is_archived, 0) = 0")

	rows = frappe.db.sql(
		f"""
		select name
		from `tabCRM Lead`
		where {" and ".join(conditions)}
		order by creation asc
		limit %(limit)s
		""",
		{"fresh_status": fresh_status, "limit": int(limit)},
		as_dict=True,
	)
	return [row.name for row in rows]


def enqueue_stale_reassignment_candidates() -> None:
	from new_assignement_system.engine.queue import enqueue_lead
	from new_assignement_system.engine.service import can_auto_assign_lead

	settings = get_settings()
	if not settings.stale_reassignment_enabled:
		return

	cutoff = add_to_date(now_datetime(), minutes=-int(settings.stale_after_minutes or 120))
	filters = {
		"lead_owner": ["is", "set"],
		"modified": ["<=", cutoff],
	}
	if frappe.db.has_column("CRM Lead", "converted"):
		filters["converted"] = 0
	if frappe.db.has_column("CRM Lead", "sr_is_archived"):
		filters["sr_is_archived"] = 0

	leads = frappe.get_all(
		"CRM Lead",
		filters=filters,
		pluck="name",
		order_by="modified asc",
		limit_page_length=int(settings.queue_batch_size or 100),
	)
	for lead in leads:
		if not can_auto_assign_lead(lead, event_type="Stale"):
			continue
		enqueue_lead(lead, event_type="Stale", priority=50, process_now=False)


def repair_agent_state_sample() -> None:
	from new_assignement_system.engine.counters import sync_from_teams

	sync_from_teams()


def sync_agent_login_status() -> None:
	from new_assignement_system.engine.counters import sync_login_status

	sync_login_status()


def rebuild_agent_states() -> None:
	from new_assignement_system.engine.counters import rebuild_all

	rebuild_all()


def reset_daily_agent_counts() -> None:
	from new_assignement_system.engine.counters import reset_daily_counts

	reset_daily_counts()


def repair_assignment_helpers() -> None:
	from new_assignement_system.engine.sync import sync_assignment_helpers

	leads = frappe.get_all(
		"CRM Lead",
		filters={"lead_owner": ["is", "set"]},
		fields=["name", "lead_owner"],
		limit_page_length=int(get_settings().queue_batch_size or 100),
	)
	for lead in leads:
		sync_assignment_helpers(lead.name, lead.lead_owner)


BULK_ASSIGN_BATCH_SIZE = 20


def bulk_assign_batch(
	leads: list[str], new_owner: str, reason: str | None = None,
	updated: int = 0, skipped: int = 0,
) -> dict:
	"""Chain just one successor after the current batch commits, in input order."""
	from new_assignement_system.settings import get_bulk_queue

	result = bulk_assign(leads[:BULK_ASSIGN_BATCH_SIZE], new_owner, reason)
	updated += result["updated"]
	skipped += result["skipped"]
	remaining = leads[BULK_ASSIGN_BATCH_SIZE:]
	if remaining:
		# Let enqueue errors fail the job visibly. Never report a partial run as done.
		frappe.enqueue(
			"new_assignement_system.jobs.bulk_assign_batch",
			queue=get_bulk_queue(get_settings()),
			timeout=1800,
			leads=remaining,
			new_owner=new_owner,
			reason=reason,
			updated=updated,
			skipped=skipped,
		)
		return {"status": "queued", "updated": updated, "skipped": skipped, "remaining": len(remaining)}
	return {"status": "ok", "updated": updated, "skipped": skipped}


def bulk_assign(leads: list[str], new_owner: str, reason: str | None = None) -> dict:
	from new_assignement_system.engine.service import assign_lead

	# This background job owns the transaction. Release every lead's locks before
	# taking the next, and restart the whole attempt after a database rollback.
	updated = 0
	skipped = 0
	for lead in leads:
		for attempt in range(3):
			try:
				result = assign_lead(lead, new_owner, reason=reason or "Bulk assignment", triggered_by="Bulk", ignore_permissions=True, manual=True)
				frappe.db.commit()
				break
			except (AssignmentBusy, frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				frappe.db.rollback()
				if attempt == 2:
					raise
				time.sleep(0.2 * (attempt + 1))
		if result.get("status") == "skipped":
			skipped += 1
		else:
			updated += 1
	return {"status": "ok", "updated": updated, "skipped": skipped}


def bulk_clear(leads: list[str], reason: str | None = None) -> dict:
	from new_assignement_system.engine.service import clear_lead_assignment

	updated = 0
	for lead in leads:
		clear_lead_assignment(lead, reason=reason or "Bulk clear", triggered_by="Bulk", manual=True)
		updated += 1
	frappe.db.commit()
	return {"status": "ok", "updated": updated}
