from unittest import TestCase
from unittest.mock import MagicMock, patch
import frappe
from new_assignement_system.maintenance import worker_indexes as indexes


class WorkerIndexTests(TestCase):
    def rows(self, target):
        _, name, columns = indexes.TARGETS[target]
        return [frappe._dict(INDEX_NAME=name,COLUMN_NAME=c,SUB_PART=None) for c in columns]

    def test_existing_definition_is_idempotent(self):
        for target in indexes.TARGETS:
            db=MagicMock();db.sql.return_value=self.rows(target)
            with patch.object(frappe,'db',db):
                self.assertEqual(indexes.install(target,apply=True)['status'],'already_present')
            db.sql.assert_called_once()

    def test_retry_lookup_index_covers_newest_action_and_is_opt_in(self):
        db = MagicMock()
        db.sql.return_value = [frappe._dict(INDEX_NAME="PRIMARY", COLUMN_NAME="name", SUB_PART=None)]
        with patch.object(frappe, "db", db):
            plan = indexes.install("queue_retry")
        db.sql.assert_called_once()
        self.assertEqual(plan["status"], "planned")
        self.assertIn("ALTER TABLE `tabNew Assignement System Log`", plan["sql"])
        self.assertIn("(`queue`, `lead`, `status`, `creation`, `action`)", plan["sql"])

    def test_default_only_returns_plan(self):
        db=MagicMock();db.sql.return_value=[frappe._dict(INDEX_NAME='PRIMARY',COLUMN_NAME='name',SUB_PART=None)]
        with patch.object(frappe,'db',db):
            result=indexes.install()
        self.assertEqual(result['status'],'planned')
        db.sql.assert_called_once()

    def test_mismatching_named_index_rejected(self):
        db=MagicMock();db.sql.return_value=[frappe._dict(INDEX_NAME=indexes.TARGETS['assignment'][1],COLUMN_NAME='rule',SUB_PART=None)]
        with patch.object(frappe,'db',db),self.assertRaises(ValueError):
            indexes.install(apply=True)

    def test_failed_ddl_restores_metadata_timeout(self):
        db=MagicMock();db.sql.side_effect=[
            [frappe._dict(INDEX_NAME='PRIMARY',COLUMN_NAME='name',SUB_PART=None)],[(90,)],None,RuntimeError('busy'),None]
        with patch.object(frappe,'db',db),self.assertRaises(RuntimeError):
            indexes.install(apply=True)
        self.assertEqual(db.sql.call_args.args,('SET SESSION lock_wait_timeout=%s',(90,)))
