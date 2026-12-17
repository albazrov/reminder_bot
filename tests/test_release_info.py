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
                "body": "Refs #160, #162. PR #163. other/repo#999."}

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

    def test_foreign_markdown_labels_and_url_fragments_are_not_local_issues(self):
        pull = self.pull()
        pull["body"] = (
            "[#160](https://github.com/other/repo/issues/160) "
            '[foreign #161](<https://github.com/other/repo/issues/161> "title") '
            "[#162][foreign]\n[foreign]: https://github.com/other/repo/issues/162\n"
            "https://example.com/page#163 "
            '[foreign](https://example.com/page "#167") '
            "https://other.example/?url=https://github.com/albazrov/reminder_bot/issues/168 "
            "Refs #164, [local](https://github.com/albazrov/reminder_bot/issues/165) "
            "https://github.com/albazrov/reminder_bot/issues/166"
        )
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        mocked = AsyncMock(side_effect=request)
        result = asyncio.run(fetch_release(SHA, "test", request=mocked))
        self.assertEqual(result["issues"], [164, 165, 166])
        self.assertEqual(mocked.await_count, 4)

    def test_parenthesized_issue_url_and_nested_foreign_label(self):
        pull = self.pull()
        pull["body"] = (
            "(https://github.com/albazrov/reminder_bot/issues/160) "
            "[[foreign #161]](https://other.example/issue) "
            "[own](<https://github.com/albazrov/reminder_bot/issues/162>) "
            "Refs #164"
        )
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        result = asyncio.run(fetch_release(SHA, "test", request=request))
        self.assertEqual(result["issues"], [160, 162, 164])

    def test_maximum_unclosed_markdown_input_keeps_request_budget(self):
        for body in ("[" * 65536, "[](" + "[" * 65532 + ")"):
            with self.subTest(prefix=body[:3]):
                pull = self.pull()
                pull["body"] = body
                request = AsyncMock(return_value=[pull])
                if body.startswith("[["):
                    with self.assertRaisesRegex(ValueError, "Unterminated"):
                        asyncio.run(fetch_release(SHA, "test", request=request))
                else:
                    result = asyncio.run(fetch_release(SHA, "test", request=request))
                    self.assertEqual(result["issues"], [])
                request.assert_awaited_once()

    def test_standalone_brackets_reference_links_and_nested_destination_titles(self):
        pull = self.pull()
        pull["body"] = (
            'Refs [#160] and #162. [foreign](https://example.com/a(b) "#167") '
            '[#168][foreign] [#169]\n'
            '[foreign]: https://example.com/issues/168\n'
            '[#169]: https://example.com/issues/169\n'
        )
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        result = asyncio.run(fetch_release(SHA, "test", request=request))
        self.assertEqual(result["issues"], [160, 162])

    def test_unterminated_title_is_not_cached_as_an_empty_issue_list(self):
        pull = self.pull()
        pull["body"] = '[foreign](https://example.com "unclosed)\nRefs #160'
        request = AsyncMock(return_value=[pull])
        with self.assertRaisesRegex(ValueError, "Unterminated Markdown title"):
            asyncio.run(fetch_release(SHA, "test", request=request))
        request.assert_awaited_once()

    def test_reference_reuse_does_not_expand_a_bounded_description(self):
        from bot.release_info import _reference_text
        body = '[ref]: https://example.com/' + 'a' * 30000 + '\n' + '[#160][ref] ' * 2000
        self.assertLessEqual(len(body), 65536)
        references = _reference_text(body)
        self.assertLessEqual(len(references), len(body))
        self.assertNotIn("#160", references)

    def test_invalid_reference_suffix_is_rejected_without_caching_empty_tasks(self):
        pull = self.pull()
        pull["body"] = '[notes]: https://example.com Refs #160'
        request = AsyncMock(return_value=[pull])
        with self.assertRaisesRegex(ValueError, "Markdown title"):
            asyncio.run(fetch_release(SHA, "test", request=request))
        request.assert_awaited_once()

    def test_literal_escaped_bracket_and_reference_chain_preserve_real_tasks_only(self):
        pull = self.pull()
        pull["body"] = (
            r"Use \[ as a literal. Refs #162 "
            "[unresolved][foreign #160][ref]\n\n"
            '[ref]: https://example.com/foreign "title"\n'
        )
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        result = asyncio.run(fetch_release(SHA, "test", request=request))
        self.assertEqual(result["issues"], [162])

    def test_long_unresolved_reference_chain_is_bounded_and_excludes_foreign_labels(self):
        from bot.release_info import _reference_text
        body = '[unknown]' * 4000 + '[foreign #160][ref]\n[ref]: https://example.com/foreign'
        result = _reference_text(body)
        self.assertLessEqual(len(result), len(body))
        self.assertNotIn('#160', result)

    def test_undefined_second_label_keeps_first_literal_even_if_defined(self):
        pull = self.pull()
        pull["body"] = '[#160][missing]\n\n[#160]: https://example.com/foreign'
        async def request(path):
            if "/commits/" in path:
                return [pull]
            return {"number": int(path.rsplit("/", 1)[1]), "repository_url": API_ROOT}
        result = asyncio.run(fetch_release(SHA, "test", request=request))
        self.assertEqual(result["issues"], [160])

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
        pull["body"] = "Refs " + " ".join(f"#{n}" for n in range(1, 12))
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
        pull["body"] = "Refs #160"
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
