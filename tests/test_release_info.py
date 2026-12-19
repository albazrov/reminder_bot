import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot.release_info import API_ROOT, REPOSITORY, fetch_release, validate_release
from bot.service_registry import ServiceRegistry

SHA = "a" * 40


def metadata():
    return {"repository": REPOSITORY, "sha": SHA, "branch": "test", "pr": 165, "issues": [160, 162]}


class ReleaseInfoTest(unittest.TestCase):
    def pull(self):
        return {"number": 165, "merge_commit_sha": SHA, "merged_at": "2026-12-16T20:00:00Z",
                "base": {"ref": "test", "repo": {"full_name": REPOSITORY}},
                "body": "Refs #160, #162. PR #163. other/repo#999.",
                "body_html": '<p>Refs <a href="https://github.com/albazrov/reminder_bot/issues/160">#160</a>, '
                             '<a href="https://github.com/albazrov/reminder_bot/issues/162">#162</a>. '
                             '<a href="https://github.com/albazrov/reminder_bot/issues/163">PR #163</a>.</p>'}

    def test_exact_merged_revision_and_real_same_repository_issues_only(self):
        pull = self.pull()
        unrelated = {**pull, "merge_commit_sha": "b" * 40, "number": 166}
        payloads = {
            f"/commits/{SHA}/pulls?per_page=100": [unrelated, pull],
            "/issues/160": {"number": 160, "repository_url": API_ROOT},
            "/issues/162": {"number": 162, "repository_url": API_ROOT},
            "/issues/163": {"number": 163, "repository_url": API_ROOT, "pull_request": {}},
        }
        request = AsyncMock(side_effect=payloads.__getitem__)
        result = asyncio.run(fetch_release(SHA, "test", request=request))
        self.assertEqual(result, metadata())
        self.assertEqual(request.await_count, 4)
        self.assertNotIn("/issues/999", [c.args[0] for c in request.await_args_list])

    def rendered(self, html, *, raw="Refs #999"):
        pull = {**self.pull(), "body": raw, "body_html": html}
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        return asyncio.run(fetch_release(SHA, "test", request=request))

    def test_recorded_github_rendering_preserves_all_markdown_regressions(self):
        fixture = json.loads((Path(__file__).parent / "fixtures" / "release_body_gfm.json").read_text())
        self.assertGreaterEqual(len(fixture["cases"]), 15)
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(self.rendered(case["html"], raw=case["markdown"])["issues"], case["issues"])

    def test_missing_html_never_falls_back_to_guessing_raw_markdown(self):
        pull = self.pull()
        del pull["body_html"]
        with self.assertRaisesRegex(ValueError, "rendered description is missing"):
            asyncio.run(fetch_release(SHA, "test", request=AsyncMock(return_value=[pull])))

    def test_invalid_html_type_stays_unknown(self):
        for value in (42, {}, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.rendered(value)

    def test_null_description_is_a_known_empty_task_list(self):
        self.assertEqual(self.rendered(None, raw=None)["issues"], [])

    def test_rendered_body_has_a_byte_limit(self):
        with self.assertRaisesRegex(ValueError, "rendered release description"):
            self.rendered("Я" * (1024 * 1024 // 2 + 1))

    def test_links_inside_code_pre_and_hidden_blocks_are_excluded(self):
        url = "https://github.com/albazrov/reminder_bot/issues/160"
        for tag in ("code", "pre", "style", "script"):
            with self.subTest(tag=tag):
                self.assertEqual(self.rendered(f'<{tag}><a href="{url}">#160</a></{tag}>')["issues"], [])
        with self.assertRaisesRegex(ValueError, "Unclosed"):
            self.rendered('<pre><a href="' + url + '">#160</a>')

    def test_foreign_unsafe_and_pull_request_destinations_are_not_issues(self):
        urls = ("https://example.com/albazrov/reminder_bot/issues/160",
                "https://github.com/other/repo/issues/160", "javascript:#160",
                "https://github.com/albazrov/reminder_bot/pull/160",
                "https://github.com@other.example/albazrov/reminder_bot/issues/160",
                "https://github.com/albazrov/remınder_bot/issues/160")
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.rendered(f'<a href="{url}">#160</a>')["issues"], [])

    def test_long_literal_markdown_is_only_rendered_text(self):
        self.assertEqual(self.rendered('<p>' + '[' * 65536 + '</p>')["issues"], [])

    def test_many_reused_foreign_links_do_not_create_local_tasks(self):
        html = '<a href="https://example.com/foreign">#160</a>' * 2000
        self.assertEqual(self.rendered(html)["issues"], [])

    def test_root_relative_and_entity_encoded_links_are_validated(self):
        for url in ("/albazrov/reminder_bot/issues/160?x=1&amp;y=2",
                    "//github.com/albazrov/reminder_bot/issues/160",
                    "https://GITHUB.COM:443/albazrov/reminder_bot/issues/160",
                    "https://github.com/ALBAZROV/REMINDER_BOT/issues/160"):
            with self.subTest(url=url):
                self.assertEqual(self.rendered(f'<a href="{url}">task</a>')["issues"], [160])

    def test_open_mismatched_foreign_or_ambiguous_pr_is_never_claimed(self):
        for edit in (
            {"merged_at": None}, {"merge_commit_sha": "b" * 40},
            {"base": {"ref": "main", "repo": {"full_name": REPOSITORY}}},
            {"base": {"ref": "test", "repo": {"full_name": "other/repo"}}},
        ):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                asyncio.run(fetch_release(SHA, "test", request=AsyncMock(return_value=[{**self.pull(), **edit}])))
        with self.assertRaises(ValueError):
            asyncio.run(fetch_release(SHA, "test", request=AsyncMock(return_value=[self.pull(), self.pull()])))

    def test_unknown_issue_does_not_produce_a_partial_verified_list(self):
        async def request(path):
            if "/commits/" in path:
                return [self.pull()]
            raise OSError("temporary GitHub failure")
        with self.assertRaises(OSError):
            asyncio.run(fetch_release(SHA, "test", request=request))

    def test_reference_budget_and_cached_payload_validation(self):
        pull = self.pull()
        pull["body_html"] = " ".join(f'<a href="https://github.com/albazrov/reminder_bot/issues/{n}">#{n}</a>' for n in range(1, 12))
        request = AsyncMock(return_value=[pull])
        with self.assertRaises(ValueError):
            asyncio.run(fetch_release(SHA, "test", request=request))
        request.assert_awaited_once()
        for key, value in (("pr", True), ("issues", [True]), ("issues", [1, 1]),
                           ("repository", "other/repo"), ("branch", "main")):
            damaged = {**metadata(), key: value}
            self.assertIsNone(validate_release(damaged, SHA, "test"))
        self.assertIsNone(validate_release(metadata(), None, "test"))

    def test_cache_survives_initialize_is_branch_scoped_and_never_notifies(self):
        with tempfile.TemporaryDirectory() as root:
            registry = ServiceRegistry(Path(root) / "private" / "registry.sqlite3")
            registry.initialize(1001, -10001)
            registry.on_change = Mock()
            original = copy.deepcopy(metadata())
            registry.store_release_metadata(original)
            self.assertEqual(registry.release_metadata(SHA, "test"), original)
            self.assertIsNone(registry.release_metadata(SHA, "main"))
            self.assertIsNone(registry.release_metadata("b" * 40, "test"))
            registry.on_change.assert_not_called()
            registry.initialize(1001, -10001)
            self.assertEqual(registry.release_metadata(SHA, "test"), original)
            with registry._connection(notify=False) as db:
                db.execute("UPDATE system_release_metadata SET metadata_json='bad json'")
            self.assertIsNone(registry.release_metadata(SHA, "test"))
            with self.assertRaises(ValueError):
                registry.store_release_metadata({**original, "issues": [True]})

    @staticmethod
    def response(raw):
        response = AsyncMock()
        response.status = 200
        response.raise_for_status = Mock()
        async def chunks(size):
            for offset in range(0, len(raw), min(size, 97)):
                yield raw[offset:offset + min(size, 97)]
        response.content.iter_chunked = chunks
        response.__aenter__.return_value = response
        return response

    def test_http_reads_all_chunks_with_no_authentication_or_redirects(self):
        pull = self.pull()
        pull["body_html"] = '<a href="https://github.com/albazrov/reminder_bot/issues/160">#160</a>'
        session = Mock()
        session.get.side_effect = [
            self.response(json.dumps([pull]).encode()),
            self.response(json.dumps({"number": 160, "repository_url": API_ROOT}).encode()),
        ]
        with patch("bot.release_info.ClientSession") as factory:
            factory.return_value.__aenter__.return_value = session
            result = asyncio.run(fetch_release(SHA, "test"))
        self.assertEqual(result["issues"], [160])
        self.assertFalse(factory.call_args.kwargs["trust_env"])
        for call in session.get.call_args_list:
            self.assertTrue(call.args[0].startswith(API_ROOT + "/"))
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"]["Accept"], "application/vnd.github.full+json")
            self.assertEqual(call.kwargs["headers"]["X-GitHub-Api-Version"], "2022-11-28")
            self.assertNotIn("Authorization", call.kwargs["headers"])
            self.assertNotIn("auth", call.kwargs)

    def test_http_body_limit_rejects_oversized_metadata(self):
        session = Mock()
        session.get.return_value = self.response(b"x" * (1024**2 + 1))
        with patch("bot.release_info.ClientSession") as factory:
            factory.return_value.__aenter__.return_value = session
            with self.assertRaisesRegex(ValueError, "limit"):
                asyncio.run(fetch_release(SHA, "test"))
        session.get.assert_called_once()
