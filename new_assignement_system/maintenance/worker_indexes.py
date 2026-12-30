"""Explicit, offline-operated index installation; never called by migrate/hooks.

Run in a dedicated bench execute process after resource/backup checks. Default
is a read-only plan. No arbitrary SQL/table/index identifiers are accepted.
"""
import frappe

TARGETS = {
    'lead_capacity': ('tabCRM Lead', 'idx_nas_owner_status_converted',
                      ('lead_owner', 'status', 'converted')),
    # mark_retry checks the latest committed action while holding the queue row.
    # Keep creation before action so the IN filter does not force a filesort.
    'queue_retry': ('tabNew Assignement System Log', 'idx_nas_queue_retry',
                    ('queue','lead','status','creation','action')),
    'assignment': ('tabNew Assignement System Log', 'idx_nas_rule_owner_status_action_created',
                   ('rule','new_owner','status','action','creation')),
    'chat_report': ('tabChat Message', 'idx_chat_sender_creation_delivery',
                    ('sender_type','creation','direction','delivery_status')),
}


def install(target='assignment', apply=False):
    if target not in TARGETS:
        raise ValueError('Unknown index target: ' + str(target))
    if not isinstance(apply, bool):
        raise ValueError('apply must be a JSON boolean')
    table, name, columns = TARGETS[target]
    rows = frappe.db.sql('''SELECT INDEX_NAME, COLUMN_NAME, SUB_PART FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY INDEX_NAME,SEQ_IN_INDEX''',
        (table,), as_dict=True)
    definitions = {}
    for row in rows:
        definitions.setdefault(row.INDEX_NAME, []).append((row.COLUMN_NAME, row.SUB_PART))
    expected = [(column, None) for column in columns]
    if name in definitions and definitions[name] != expected:
        raise ValueError('Existing index name has a different definition; DBA review required')
    if expected in definitions.values():
        return {'target':target,'status':'already_present'}
    if not rows:
        raise ValueError('Required table is absent; install the owning app first')
    query = 'ALTER TABLE `'+table+'` ADD INDEX `'+name+'` ('+', '.join('`'+c+'`' for c in columns)+'), ALGORITHM=INPLACE, LOCK=NONE'
    if not apply:
        return {'target':target,'status':'planned','sql':query}
    old = frappe.db.sql('SELECT @@SESSION.lock_wait_timeout')[0][0]
    try:
        # Avoid queueing behind a long metadata lock. This is distinct from
        # innodb_lock_wait_timeout and does not bound index-building runtime.
        frappe.db.sql('SET SESSION lock_wait_timeout=10')
        frappe.db.sql(query)
    finally:
        frappe.db.sql('SET SESSION lock_wait_timeout=%s',(old,))
    return {'target':target,'status':'created'}


# Review flags change on manual edits, imports, merges and direct SQL updates.
# Derive eligibility in MariaDB so these paths cannot drift out of sync.
REVIEW_CONDITION = """ifnull(lead_owner, '') != ''
    and (sr_dedupe_result = 'Duplicate' or sr_is_duplicate = 1 or sr_is_archived = 1)
    and ifnull(sr_assignment_stage, '') != 'Review Required'"""


def duplicate_index_ready():
    """Use the ordinary predicate until both the column and index are verified."""
    if getattr(frappe.db, "db_type", None) != "mariadb":
        return False
    try:
        return review_duplicates()["status"] == "already_present"
    except ValueError:
        return False


def review_duplicates(apply=False):
    """Optional MariaDB index for the minute worker. No writes by default."""
    if type(apply) is not bool or frappe.db.db_type != "mariadb":
        raise ValueError("MariaDB and boolean apply required")
    fields = frappe.db.sql("SHOW FULL COLUMNS FROM `tabCRM Lead` WHERE Field = 'nas_review_due_v1'", as_dict=True)
    if fields and (fields[0].Field != 'nas_review_due_v1' or fields[0].Comment != 'NAS duplicate review v1'
                   or 'VIRTUAL' not in fields[0].Extra):
        raise ValueError("Unexpected review column definition")
    existing = frappe.db.has_index('tabCRM Lead', 'idx_nas_review_due_v1')
    if existing:
        if not fields or [r[4] for r in existing] != ['nas_review_due_v1', 'modified']:
            raise ValueError("Unexpected review index definition")
        return {"status": "already_present"}
    if not apply:
        return {"status": "planned"}
    if not fields:
        frappe.db.sql(f"""ALTER TABLE `tabCRM Lead` WAIT 5 ADD COLUMN nas_review_due_v1
            TINYINT AS (IF({REVIEW_CONDITION},1,0)) VIRTUAL COMMENT 'NAS duplicate review v1',
            ALGORITHM=INPLACE, LOCK=NONE""")
    frappe.db.sql("""ALTER TABLE `tabCRM Lead` WAIT 5
        ADD INDEX idx_nas_review_due_v1 (nas_review_due_v1, modified), ALGORITHM=INPLACE, LOCK=NONE""")
    return {"status": "created"}
