from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from new_assignement_system.new_assignement_system.doctype.new_assignement_system_rule.new_assignement_system_rule import (
    NewAssignementSystemRule, _rule_lock_budget,
)


class TestRuleSave(TestCase):
    def test_duplicate_never_updates_existing_rule(self):
        rule = frappe._dict(doctype="New Assignement System Rule", rule_name="Team A", flags=frappe._dict())
        with (
            patch.object(frappe, "has_permission", return_value=True),
            patch.object(frappe, "_", side_effect=str),
            patch.object(frappe, "get_list") as query,
            patch.object(frappe, "throw", side_effect=frappe.DuplicateEntryError) as reject,
        ):
            for enabled, label in [(0, "disabled"), (1, "enabled")]:
                query.return_value = [frappe._dict(enabled=enabled)]
                with self.assertRaises(frappe.DuplicateEntryError):
                    NewAssignementSystemRule._check_duplicate_rule_name(rule)
                self.assertIn(label, reject.call_args.args[0])

    def test_preserves_stricter_session_limit(self):
        db = MagicMock(db_type="mariadb")
        db.sql.return_value = [(1,)]
        with patch.object(frappe, "db", db), _rule_lock_budget():
            pass
        db.sql.assert_called_once_with("SELECT @@SESSION.innodb_lock_wait_timeout")
