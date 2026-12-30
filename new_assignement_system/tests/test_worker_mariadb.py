"""Real SQL/locking tests on a disposable, socket-only MariaDB instance.

Never connects to a configured site database. Requires mariadb-install-db and
mariadbd on PATH; the daemon runs as the invoking non-root user.
"""
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

import frappe
import pymysql
from new_assignement_system import jobs
from new_assignement_system.engine import eligibility, queue, strategies, sync


class Database:
    def __init__(self, connection):
        self.connection = connection

    def sql(self, query, values=None, as_dict=False):
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(query, values)
                rows = cursor.fetchall()
                if as_dict:
                    columns = [c[0] for c in cursor.description]
                    return [frappe._dict(zip(columns, row)) for row in rows]
                return rows
        except pymysql.err.OperationalError as error:
            if error.args[0] == 1205:
                raise frappe.QueryTimeoutError(str(error)) from error
            raise

    def set_value(self, doctype, name, values, **kwargs):
        columns = ', '.join('`'+key+'`=%s' for key in values)
        self.sql('UPDATE `tab'+doctype+'` SET '+columns+' WHERE name=%s', [*values.values(), name])

    def exists(self, *args):
        return True

    def has_column(self, *args):
        return True


@skipUnless(shutil.which('mariadbd') and shutil.which('mariadb-install-db'), 'requires disposable MariaDB tooling')
class MariaDBContentionTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix='nas-contention-')
        cls.root = Path(cls.folder.name)
        cls.output = (cls.root/'bootstrap.log').open('w')
        subprocess.run(['mariadb-install-db', '--no-defaults', '--datadir='+str(cls.root/'data'),
                        '--auth-root-authentication-method=normal', '--skip-test-db'],
                       check=True, stdout=cls.output, stderr=subprocess.STDOUT, timeout=45)
        cls.socket = str(cls.root/'db.sock')
        cls.server = subprocess.Popen(['mariadbd', '--no-defaults', '--datadir='+str(cls.root/'data'),
            '--socket='+cls.socket, '--pid-file='+str(cls.root/'db.pid'), '--skip-networking',
            '--skip-log-bin', '--innodb-buffer-pool-size=64M', '--max-connections=15',
            '--log-error='+str(cls.root/'server.log')], stdout=cls.output, stderr=subprocess.STDOUT)
        for _ in range(200):
            try:
                cls.admin = pymysql.connect(unix_socket=cls.socket, user='root', autocommit=True)
                break
            except pymysql.err.OperationalError:
                if cls.server.poll() is not None:
                    raise RuntimeError((cls.root/'server.log').read_text())
                time.sleep(.1)
        else:
            cls.server.terminate()
            raise RuntimeError('Disposable MariaDB did not start')
        with cls.admin.cursor() as cursor:
            cursor.execute('CREATE DATABASE worker_test')
        cls.a = cls.connect()
        cls.b = cls.connect()
        cls.db = Database(cls.a)
        cls.db.sql('''CREATE TABLE `tabNew Assignement System Queue` (
            name varchar(140) PRIMARY KEY, lead varchar(140), event_type varchar(40),
            status varchar(40), attempts int DEFAULT 0, capacity_waits int DEFAULT 0,
            next_retry_at datetime(6), locked_by varchar(140), locked_at datetime(6),
            modified datetime(6), modified_by varchar(140), error text
        ) ENGINE=InnoDB''')
        cls.db.sql('''CREATE TABLE `tabNew Assignement System Log` (
            name int PRIMARY KEY AUTO_INCREMENT, rule varchar(140), new_owner varchar(140),
            action varchar(140), status varchar(140), creation datetime(6),
            INDEX idx_nas_rule_owner_status_action_created (rule,new_owner,status,action,creation)
        ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC''')
        cls.db.sql('''CREATE TABLE `tabToDo` (
            name varchar(140) PRIMARY KEY, reference_type varchar(140), reference_name varchar(140),
            allocated_to varchar(140), status varchar(40), creation datetime(6),
            modified datetime(6), modified_by varchar(140)
        ) ENGINE=InnoDB''')
        cls.db.sql('CREATE TABLE `tabCRM Lead` (\n            name varchar(140) PRIMARY KEY, lead_owner varchar(140), status varchar(40),\n            converted int DEFAULT 0, _assign text, sr_assignment_stage varchar(40), sr_dedupe_stage varchar(40), sr_dedupe_result varchar(40),\n            INDEX idx_nas_owner_status_converted (lead_owner,status,converted)\n        ) ENGINE=InnoDB')
        cls.a.commit()

    @classmethod
    def connect(cls):
        return pymysql.connect(unix_socket=cls.socket, user='root', database='worker_test', autocommit=False)

    @classmethod
    def tearDownClass(cls):
        cls.a.close(); cls.b.close(); cls.admin.close()
        cls.server.terminate(); cls.server.wait(timeout=20)
        cls.output.close(); cls.folder.cleanup()

    def setUp(self):
        clock = patch.object(queue, 'now_datetime', return_value=datetime(2026,11,16,12))
        clock.start(); self.addCleanup(clock.stop)
        self.a.rollback(); self.b.rollback()
        self.db.sql('DELETE FROM `tabNew Assignement System Queue`')
        self.db.sql('DELETE FROM `tabNew Assignement System Log`')
        self.db.sql("DELETE FROM `tabCRM Lead`")
        self.db.sql("DELETE FROM `tabToDo`")
        self.db.sql("INSERT INTO `tabNew Assignement System Queue` (name,lead,event_type,status) VALUES ('Q','L','Insert','Pending')")
        self.a.commit()

    def test_manual_queue_cancellation_is_transactional(self):
        table = "`tabNew Assignement System Queue`"
        self.db.sql(f"UPDATE {table} SET status='Retry', next_retry_at=NOW()")
        self.db.sql(f"INSERT INTO {table} (name,lead,status) VALUES ('other','B','Pending'), ('done','L','Assigned')")
        self.a.commit()
        with patch.object(frappe, 'session', frappe._dict(user='manager')), patch.object(frappe, 'db', self.db):
            queue.cancel_superseded_work('L')
            self.a.rollback()
            self.assertEqual(self.db.sql(f"SELECT status FROM {table} WHERE name='Q'")[0][0], 'Retry')
            queue.cancel_superseded_work('L')
            self.a.commit()
        with patch.object(frappe, 'db', Database(self.b)):
            self.assertIsNone(queue.try_lock('Q'))
        self.assertEqual(dict(self.db.sql(f"SELECT name,status FROM {table}")),
                         {'Q': 'Cancelled', 'other': 'Pending', 'done': 'Assigned'})

    def test_todo_and_assignment_list_follow_manual_changes(self):
        self.db.sql("INSERT INTO `tabCRM Lead` (name, _assign) VALUES ('L', '')")
        self.db.sql("""INSERT INTO `tabToDo` (name,reference_type,reference_name,status,allocated_to)
                       VALUES ('old','CRM Lead','L','Open','previous')""")
        todo = frappe._dict()
        todo.db_insert = lambda: self.db.sql(
            "INSERT INTO `tabToDo` (name,reference_type,reference_name,status,allocated_to) VALUES (%s,%s,%s,%s,%s)",
            (todo.name,todo.reference_type,todo.reference_name,todo.status,todo.allocated_to))
        with (patch.object(frappe, 'db', self.db), patch.object(frappe, 'session', frappe._dict(user='manager')),
              patch.object(frappe, 'new_doc', return_value=todo), patch.object(frappe, 'generate_hash', return_value='new'),
              patch.object(sync, 'now_datetime', return_value=datetime(2026,12,28)), patch.object(sync, 'nowdate', return_value='2026-12-28')):
            self.assertTrue(sync._sync_todo('L', 'mis'))
            self.assertEqual(self.db.sql("SELECT _assign FROM `tabCRM Lead`")[0][0], '["mis"]')
            self.db.sql("UPDATE `tabCRM Lead` SET _assign=''")
            self.assertFalse(sync._sync_todo('L', 'mis'))
            self.assertEqual(self.db.sql("SELECT _assign FROM `tabCRM Lead`")[0][0], '["mis"]')
            self.assertEqual(self.db.sql("SELECT allocated_to FROM `tabToDo` WHERE status='Open'"), (('mis',),))
            self.assertFalse(sync._sync_todo('L', None))
            self.assertEqual(self.db.sql("SELECT _assign FROM `tabCRM Lead`")[0][0], '[]')
            self.assertFalse(self.db.sql("SELECT name FROM `tabToDo` WHERE status='Open'"))

    def test_rule_save_bounds_lock_and_restores_session(self):
        from new_assignement_system.new_assignement_system.doctype.new_assignement_system_rule.new_assignement_system_rule import _rule_lock_budget
        self.db.sql("UPDATE `tabNew Assignement System Queue` SET status='Processing' WHERE name='Q'")
        other = Database(self.b)
        other.db_type = 'mariadb'
        timeout = "SELECT @@SESSION.innodb_lock_wait_timeout"
        original = other.sql(timeout)
        read = "SELECT name FROM `tabNew Assignement System Queue` WHERE name='Q' FOR UPDATE"
        with patch.object(frappe, "db", other), patch.object(frappe, "_", side_effect=str), \
                patch.object(frappe, "throw", side_effect=frappe.ValidationError("busy")):
            with self.assertRaises(frappe.ValidationError):
                with _rule_lock_budget():
                    self.assertLessEqual(other.sql(timeout)[0][0], 2)
                    other.sql(read)
            self.assertEqual(other.sql(timeout), original)
            self.a.rollback()
            with _rule_lock_budget():
                self.assertEqual(other.sql(read)[0][0], "Q")
            self.assertEqual(other.sql(timeout), original)
        self.b.rollback()

    def test_second_worker_cannot_claim_locked_or_committed_processing_item(self):
        with patch.object(frappe, 'db', self.db):
            first = queue.try_lock('Q')
        self.assertEqual(first.attempts, 1)
        started = time.monotonic()
        with patch.object(frappe, 'db', Database(self.b)):
            with self.assertRaises(frappe.QueryTimeoutError):
                queue.try_lock('Q')
        self.assertLess(time.monotonic()-started, 2)
        self.b.rollback(); self.a.commit()
        with patch.object(frappe, 'db', Database(self.b)):
            self.assertIsNone(queue.try_lock('Q'))
        self.b.rollback()
        self.assertEqual(self.db.sql("SELECT attempts FROM `tabNew Assignement System Queue` WHERE name='Q'")[0][0], 1)

    def test_rolled_back_claim_is_recoverable(self):
        with patch.object(frappe, 'db', self.db):
            first = queue.try_lock('Q')
        self.a.rollback()
        with patch.object(frappe, 'db', Database(self.b)):
            second = queue.try_lock('Q')
        self.assertEqual(second.attempts, 1)
        self.assertNotEqual(first.locked_by, second.locked_by)
        self.b.commit()

    def test_latest_lookup_matches_original_aggregate(self):
        now = datetime(2026,11,16,12)
        fixtures = [
            ('R','A','Assigned','Success',now-timedelta(days=10)),
            ('R','A','Reassigned','Success',now-timedelta(days=2)),
            ('R','A','Assigned','Failed',now),
            ('R','A','Skipped','Success',now),
            ('OTHER','A','Assigned','Success',now),
            ('R','B','Assigned','Success',now-timedelta(days=1)),
        ]
        for row in fixtures:
            self.db.sql('INSERT INTO `tabNew Assignement System Log` (rule,new_owner,action,status,creation) VALUES (%s,%s,%s,%s,%s)',row)
        self.a.commit()
        expected = dict(self.db.sql("SELECT new_owner,MAX(creation) FROM `tabNew Assignement System Log` WHERE rule='R' AND status='Success' AND action IN ('Assigned','Reassigned') GROUP BY new_owner"))
        candidates = [frappe._dict(agent=name,current_open_leads=0) for name in ('A','B','C')]
        with patch.object(frappe, 'db', self.db):
            strategies._apply_rule_last_assigned(candidates,'R')
            selected = strategies._round_robin(candidates,'R')
        self.assertEqual({r.agent:r.rule_last_assigned_at for r in candidates}, {'A':expected['A'],'B':expected['B'],'C':None})
        self.assertEqual(selected.agent,'C')

    def test_covering_index_is_available_to_newest_lookup(self):
        for i in range(40):
            self.db.sql('INSERT INTO `tabNew Assignement System Log` (rule,new_owner,action,status,creation) VALUES (%s,%s,%s,%s,%s)',
                        ('R','A','Assigned','Success',datetime(2026,1,1)+timedelta(days=i)))
        plan = self.db.sql("EXPLAIN SELECT creation FROM `tabNew Assignement System Log` WHERE rule='R' AND new_owner='A' AND status='Success' AND action='Assigned' ORDER BY creation DESC LIMIT 1",as_dict=True)[0]
        self.assertEqual(plan.key,'idx_nas_rule_owner_status_action_created')
        self.assertIn('Using index',plan.Extra)

    def test_capacity_count_fails_fast_then_reads_latest_committed_capacity(self):
        self.db.sql("INSERT INTO `tabCRM Lead` (name,lead_owner,status,converted) VALUES ('L', 'agent', 'New', 0)")
        self.a.commit()
        # Establish a stale REPEATABLE READ snapshot before the competing commit.
        with self.b.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM `tabCRM Lead`")
        self.db.sql("INSERT INTO `tabCRM Lead` (name,lead_owner,status,converted) VALUES ('L2', 'agent', 'New', 0)")
        started = time.monotonic()
        with patch.object(frappe, "db", Database(self.b)):
            with self.assertRaises(frappe.QueryTimeoutError):
                eligibility.get_agent_fresh_lead_count("agent", "New", for_update=True)
        self.assertLess(time.monotonic() - started, 2)
        self.b.rollback()
        self.a.commit()
        with patch.object(frappe, "db", Database(self.b)):
            count = eligibility.get_agent_fresh_lead_count("agent", "New", for_update=True)
        self.assertEqual(count, 2)
        self.b.rollback()

    def test_capacity_uses_current_read_even_with_older_snapshot(self):
        self.db.sql("INSERT INTO `tabCRM Lead` (name,lead_owner,status,converted) VALUES ('L', 'agent', 'New', 0)")
        self.a.commit()
        with self.b.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM `tabCRM Lead`")
        self.db.sql("INSERT INTO `tabCRM Lead` (name,lead_owner,status,converted) VALUES ('L2', 'agent', 'New', 0)")
        self.a.commit()
        with patch.object(frappe, "db", Database(self.b)):
            count = eligibility.get_agent_fresh_lead_count("agent", "New", for_update=True)
        self.assertEqual(count, 2)
        self.b.rollback()


    def test_primary_notification_and_due_scan_cannot_both_release(self):
        columns = ['name', 'lead_owner', 'sr_assignment_stage', 'sr_dedupe_stage', 'sr_dedupe_result']
        self.db.sql('''INSERT INTO `tabCRM Lead`
            (name, sr_assignment_stage, sr_dedupe_stage, sr_dedupe_result)
            VALUES ('L', 'Waiting for Dedupe', 'Completed', 'Primary')''')
        self.a.commit()
        other = Database(self.b)
        # The notification worker has already read L under REPEATABLE READ.
        other.sql('SELECT name FROM `tabCRM Lead`')
        settings = frappe._dict(queue_enabled=1, enable_dedupe_readiness_check=1,
                                dedupe_required_stage="Completed", dedupe_allowed_results="Primary")
        with (
            patch('new_assignement_system.engine.context.lead_fields', return_value=columns),
            patch.object(jobs, 'set_assignment_state'),
            patch.object(queue, 'enqueue_lead', side_effect=lambda *args, **kw:
                         self.db.sql("UPDATE `tabCRM Lead` SET sr_assignment_stage='Queued'") or 'Q') as enqueue,
        ):
            # The periodic scan claims L first, the notification races and retries.
            with patch.object(frappe, 'db', self.db):
                self.assertEqual(jobs._release_waiting(['L'], settings), 1)
            with patch.object(frappe, 'db', other):
                self.assertEqual(jobs._release_waiting(['L'], settings, completed_only=True), 0)
                self.a.commit()
                self.assertEqual(jobs._release_waiting(['L'], settings, completed_only=True), 0)
            enqueue.assert_called_once()
        self.b.rollback()
