import io
import json
import unittest
from unittest.mock import patch

from scripts import issue_delivery_preflight as preflight


FORM = """### Цель

Добавить ссылку на карту меню.

### Критерии приёмки

- [ ] Ссылка видна в руководстве и ведёт на карту меню.

### Тестирование

Проверить ссылку и запустить unittest.

### Режим выпуска

{mode}

### Ручная приёмка

{manual}
"""


def label_event(event_id, event, actor):
    return {"id": event_id, "event": event, "actor": {"login": actor},
            "label": {"name": preflight.START_LABEL}}


def issue_with_label(state="OPEN", **fields):
    return {"state": state, "labels": {"nodes": [{"name": preflight.START_LABEL}]},
            "lastEditedAt": None, **fields}


class IssueDeliveryPreflightTests(unittest.TestCase):
    def test_test_only_stops_before_production(self):
        body = FORM.format(mode="test-only", manual="_No response_")
        stages = preflight.preview(body)["этапы"]
        self.assertIn("Raspberry Pi и Debian", stages[-1])
        self.assertFalse(any("main" in stage for stage in stages))

    def test_auto_mode_still_requires_release_permission(self):
        body = FORM.format(mode="prod-auto", manual="_No response_")
        stages = preflight.preview(body)["этапы"]
        self.assertIn("Разрешение на слияние в main и выпуск в прод", stages)
        self.assertEqual(stages[-1], "Проверка SHA main и службы prod на Debian")

    def test_manual_approval_required_before_opening_release(self):
        with self.assertRaisesRegex(ValueError, "Опишите ручную приёмку"):
            preflight.parse_form(FORM.format(mode="prod-after-approval", manual="_No response_"))
        body = FORM.format(mode="prod-after-approval", manual="Открыть справку в test.")
        stages = preflight.preview(body)["этапы"]
        self.assertLess(stages.index("Ручная приёмка"), stages.index("PR test → main, CI и ревью CodeRabbit"))

    def test_missing_field_or_invalid_mode_is_rejected(self):
        body = FORM.format(mode="test-only", manual="")
        with self.assertRaisesRegex(ValueError, "Тестирование"):
            preflight.parse_form(body.replace("Проверить ссылку и запустить unittest.", "_No response_"))
        for mode in ("unknown", "`prod-auto", "prod-auto`"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "Режим выпуска"):
                preflight.parse_form(FORM.format(mode=mode, manual=""))

    def test_duplicate_release_mode_is_rejected(self):
        body = FORM.format(mode="test-only", manual="_No response_")
        with self.assertRaisesRegex(ValueError, "указан дважды"):
            preflight.parse_form(body + "\n### Режим выпуска\n\nprod-auto")

    def test_empty_checklist_does_not_count_as_acceptance(self):
        body = FORM.format(mode="test-only", manual="_No response_")
        body = body.replace("- [ ] Ссылка видна в руководстве и ведёт на карту меню.", "- [ ]")
        with self.assertRaisesRegex(ValueError, "хотя бы один пункт"):
            preflight.parse_form(body)

    def test_hidden_comments_do_not_fill_required_sections(self):
        with self.assertRaisesRegex(ValueError, "ручную приёмку"):
            preflight.parse_form(FORM.format(mode="prod-after-approval", manual="<!-- TODO -->"))
        body = FORM.format(mode="test-only", manual="")
        with self.assertRaisesRegex(ValueError, "хотя бы один пункт"):
            preflight.parse_form(body.replace("Ссылка видна в руководстве и ведёт на карту меню.", "<!-- TODO -->"))

    def test_only_latest_owner_grant_allows_pilot(self):
        issue = issue_with_label()
        owner_grant = label_event(1, "labeled", "albazrov")
        revoked = label_event(2, "unlabeled", "albazrov")
        other_grant = label_event(3, "labeled", "another-user")
        self.assertTrue(preflight.start_authorization(issue, [owner_grant])[0])
        self.assertFalse(preflight.start_authorization(issue, [owner_grant, revoked])[0])
        self.assertFalse(preflight.start_authorization(issue, [owner_grant, revoked, other_grant])[0])

    def test_closed_issue_with_old_grant_is_not_authorized(self):
        issue = issue_with_label("CLOSED")
        self.assertFalse(preflight.start_authorization(issue, [label_event(1, "labeled", "albazrov")])[0])

    def test_grant_requires_current_label(self):
        issue = issue_with_label(labels={"nodes": []})
        self.assertFalse(preflight.start_authorization(issue, [label_event(1, "labeled", "albazrov")])[0])

    def test_edit_requires_new_owner_grant(self):
        issue = issue_with_label(lastEditedAt="2026-12-04T10:00:02Z")
        old_grant = dict(label_event(1, "labeled", "albazrov"), created_at="2026-12-04T10:00:01Z")
        new_grant = dict(label_event(3, "labeled", "albazrov"), created_at="2026-12-04T10:00:03Z")
        self.assertFalse(preflight.start_authorization(issue, [old_grant])[0])
        self.assertTrue(preflight.start_authorization(issue, [old_grant, new_grant])[0])

    def test_edit_in_grant_second_requires_new_grant(self):
        grant = dict(label_event(1, "labeled", "albazrov"), created_at="2026-12-04T10:00:01Z")
        for edited in ("2026-12-04T10:00:01Z", "2026-12-04T10:00:01.123Z"):
            with self.subTest(edited=edited):
                issue = issue_with_label(lastEditedAt=edited)
                self.assertFalse(preflight.start_authorization(issue, [grant])[0])

    def test_local_preview_never_calls_github_or_grants_permission(self):
        body = FORM.format(mode="prod-auto", manual="")
        with (patch("sys.argv", ["preflight", "--body-file", "issue.md"]),
              patch.object(preflight.Path, "read_text", return_value=body),
              patch.object(preflight, "gh_json") as github,
              patch("sys.stdout", new_callable=io.StringIO) as stdout):
            preflight.main()
        github.assert_not_called()
        self.assertFalse(json.loads(stdout.getvalue())["разрешение на запуск"])

    def test_github_preview_checks_all_event_pages_and_records_dev_sha(self):
        issue = issue_with_label(body=FORM.format(mode="test-only", manual=""), url="https://example.org/1")
        events = [[label_event(1, "labeled", "albazrov")], [label_event(2, "unlabeled", "albazrov")]]
        responses = [{"data": {"repository": {"issue": issue}}}, events, {"commit": {"sha": "a" * 40}}]
        responses.append(responses[0])
        with (patch("sys.argv", ["preflight", "--issue", "1"]),
              patch.object(preflight, "gh_json", side_effect=responses) as github,
              patch("sys.stdout", new_callable=io.StringIO) as stdout):
            preflight.main()
        self.assertIn("--paginate", github.call_args_list[1].args)
        result = json.loads(stdout.getvalue())
        self.assertFalse(result["разрешение на запуск"])
        self.assertEqual(result["базовый SHA dev"], "a" * 40)

    def test_edited_issue_cannot_inherit_a_new_grant_for_an_old_description(self):
        issue = issue_with_label(body=FORM.format(mode="prod-auto", manual=""), url="https://example.org/1")
        for change in ({"body": FORM.format(mode="test-only", manual="")}, {"state": "CLOSED"},
                       {"labels": {"nodes": []}}, {"updatedAt": "2026-12-19T13:00:00Z"}):
            responses = [
                {"data": {"repository": {"issue": issue}}},
                [[label_event(1, "labeled", "albazrov")]],
                {"commit": {"sha": "a" * 40}},
                {"data": {"repository": {"issue": {**issue, **change}}}},
            ]
            with (self.subTest(change=change), patch("sys.argv", ["preflight", "--issue", "1"]),
                  patch.object(preflight, "gh_json", side_effect=responses),
                  patch("sys.stdout", new_callable=io.StringIO) as stdout,
                  patch("sys.stderr", new_callable=io.StringIO) as stderr,
                  self.assertRaises(SystemExit) as error):
                preflight.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn("изменилась", stderr.getvalue())
            self.assertEqual(stdout.getvalue(), "")

    def test_unavailable_repository_fails_without_grant(self):
        with (patch("sys.argv", ["preflight", "--issue", "1"]),
              patch.object(preflight, "gh_json", return_value={"data": {"repository": None}}),
              patch("sys.stderr", new_callable=io.StringIO) as stderr,
              self.assertRaises(SystemExit) as error):
            preflight.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("не найдена", stderr.getvalue())

    def test_description_digest_changes_with_test_scenario(self):
        body = FORM.format(mode="test-only", manual="_No response_")
        edited = body.replace("Проверить ссылку", "Проверить адрес ссылки")
        self.assertNotEqual(preflight.preview(body)["хеш описания"],
                            preflight.preview(edited)["хеш описания"])
