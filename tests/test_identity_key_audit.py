"""The local release check must distinguish technical names from identity keys."""
import unittest

from scripts.audit_identity_keys import identity_blockers


class IdentityKeyAuditTest(unittest.TestCase):
    def setUp(self):
        self.report = {
            "label_keys": [{"table": "runtime_counters", "columns": ["name"]},
                           {"table": "membership_aliases", "columns": ["service_id", "membership_id", "name"]}],
            "label_references": [],
            "roster_probe": {"duplicate_rejected": True, "duplicate_unchanged": True,
                             "inactive_after_removal": True, "new_owner_after_unlinked_rejoin": True},
            "distinct_namesake_users": 2,
            "roster": {"different": 0, "unlinked_legacy": 1, "unlinked_catalog": 1},
        }

    def test_alias_and_intentionally_unbound_member_do_not_block(self):
        self.assertEqual(identity_blockers(self.report), [])

    def test_lifecycle_probes_block_independently(self):
        for key, message in (("inactive_after_removal", "removed membership still active"),
                             ("new_owner_after_unlinked_rejoin", "unverified rejoin reused former identity")):
            with self.subTest(key=key):
                probe = {**self.report["roster_probe"], key: False}
                self.assertEqual(identity_blockers({**self.report, "roster_probe": probe}), [message])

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
