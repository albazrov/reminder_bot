"""The local release check must distinguish technical names from identity keys."""
import unittest

from scripts.audit_identity_keys import identity_blockers


class IdentityKeyAuditTest(unittest.TestCase):
    def setUp(self):
        self.report = {
            "label_keys": [{"table": "runtime_counters", "columns": ["name"]},
                           {"table": "membership_aliases", "columns": ["service_id", "membership_id", "name"]}],
            "label_references": [],
            "roster_probe": {"duplicate_rejected": True, "duplicate_unchanged": True},
            "distinct_namesake_users": 2,
            "roster": {"different": 0, "unlinked_legacy": 1, "unlinked_catalog": 1},
        }

    def test_alias_and_intentionally_unbound_member_do_not_block(self):
        self.assertEqual(identity_blockers(self.report), [])

    def test_keys_references_and_silent_overwrite_are_independent_blockers(self):
        self.report["label_keys"].append({"table": "service_members", "columns": ["service_id", "name"]})
        self.report["label_references"].append({
            "table": "member_together", "parent": "service_members", "from": ["peer_service_id", "peer_name"],
        })
        self.report["roster_probe"]["duplicate_unchanged"] = False
        self.report["roster"]["unlinked_catalog"] = 0
        self.report["distinct_namesake_users"] = 1
        self.assertEqual(identity_blockers(self.report), [
            "service_members(service_id, name)",
            "member_together -> service_members (peer_service_id, peer_name)",
            "unresolved duplicate changed the roster", "namesakes merged", "unmatched roster records",
        ])
