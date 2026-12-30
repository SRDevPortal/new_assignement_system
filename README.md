# New Assignement System

Session-based CRM Lead assignment system for Frappe CRM.

The app keeps `CRM Lead.lead_owner` as the source of truth and syncs helper
records such as ToDo and DocShare through a central assignment service.

Assignment rules contain their own user pool. A user is eligible only when the
user account is enabled and an active, non-expired Frappe session exists.

## Assignment after deduplication

When both updated apps are installed, the dedupe scheduler sends the names of
waiting primary leads after the merge transaction commits. The assignment worker
uses the configured default queue. It rechecks ownership, assignment stage and
dedupe readiness before creating an Insert item. A single new item runs in the
same worker after the queue record commits. The periodic scan still recovers
missed notifications and pending work. The dedupe delay and capacity backoff
remain in effect.

Deploy both apps, refresh the Frappe hook cache and restart workers and the
scheduler. Verify a new matching lead reaches Completed / Primary, has one
successful Insert assignment and has one open ToDo for its owner. Compare
dedupe completion time with assignment queue creation time. Repeat with a
duplicate and check the configured primary policy. Drain pending
release_completed_primaries jobs before rolling assignment workers back.

## Manual bulk assignments

The existing inline limit and permission checks still apply. Requests above the
limit use the configured bulk queue when registered with Frappe, falling back
to long for a missing queue or short. Verify that a worker consumes the chosen
queue before rollout. Deploy workers with bulk_assign_batch before switching
web processes. Previously queued bulk_assign jobs still use the old entry point.

Each job processes up to 20 leads in order and enqueues one successor if needed.
Individual commits and contention retries remain in bulk_assign. If a worker
or enqueue fails, check the failed job and current owners before resuming
unfinished leads. Earlier changes can already be committed. Drain new jobs
before rolling workers back. Monitor queue age and assignment completion time.

## Customer number privacy

When Customer Number Privacy is enabled, the assignment system keeps original
CRM Lead values available only for internal rule matching. Browser responses are
projected for restricted users. Queue errors, audit text, CRM Lead assignment
status text, and exception traces are sanitized before storage. Assignment
metadata snapshots deliberately exclude mobile_no while preserving operational
IDs and timestamps.
