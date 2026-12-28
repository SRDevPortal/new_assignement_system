# New Assignement System

Session-based CRM Lead assignment system for Frappe CRM.

The app keeps `CRM Lead.lead_owner` as the source of truth and syncs helper
records such as ToDo and DocShare through a central assignment service.

Assignment rules contain their own user pool. A user is eligible only when the
user account is enabled and an active, non-expired Frappe session exists.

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
