"""Bounded public release metadata, resolved in the background, never by UI clicks."""
from __future__ import annotations

import json
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout

REPOSITORY = "albazrov/reminder_bot"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
WEB_ROOT = f"https://github.com/{REPOSITORY}"
SHA = re.compile(r"[0-9a-f]{40}")
MAX_ISSUES = 10
# Tested public merge_commit_sha contract; supported until 2028-03-10.
# https://docs.github.com/en/rest/about-the-rest-api/api-versions
API_VERSION = "2022-11-28"


def _merged_time(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def positive_number(value) -> bool:
    return type(value) is int and 0 < value < 10**9


def validate_release(value, sha: str, branch: str) -> dict | None:
    if not isinstance(sha, str) or not isinstance(branch, str) or not isinstance(value, dict) or value.get("sha") != sha or not SHA.fullmatch(sha):
        return None
    issues = value.get("issues")
    if (value.get("repository") != REPOSITORY or value.get("branch") != branch
            or branch not in {"test", "main"} or not positive_number(value.get("pr"))
            or not isinstance(issues, list) or len(issues) > MAX_ISSUES
            or not all(positive_number(n) for n in issues) or len(set(issues)) != len(issues)):
        return None
    return {key: value[key] for key in ("repository", "sha", "branch", "pr", "issues")}


class _IssueLinks(HTMLParser):
    """Use GitHub-rendered links; never interpret Markdown or code examples."""
    _BLOCKED = {"code", "pre", "script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocked = []
        self.urls = set()

    def handle_starttag(self, tag, attrs):
        if tag in self._BLOCKED:
            self.blocked.append(tag)
        elif tag == "a" and not self.blocked:
            href = dict(attrs).get("href")
            if isinstance(href, str):
                self.urls.add(href)

    def handle_endtag(self, tag):
        if tag in self._BLOCKED:
            if not self.blocked or self.blocked[-1] != tag:
                raise ValueError("Invalid rendered code block")
            self.blocked.pop()


def _issue_numbers(html: str) -> set[int]:
    parser = _IssueLinks()
    parser.feed(html)
    parser.close()
    if parser.blocked:
        raise ValueError("Unclosed rendered code block")
    numbers = set()
    for url in parser.urls:
        # GitHub keeps root-relative destinations in rendered descriptions.
        if url.startswith("/"):
            url = "https:" + url if url.startswith("//") else "https://github.com" + url
        try:
            parsed = urlsplit(url)
            own_host = (parsed.scheme == "https" and parsed.hostname == "github.com"
                        and parsed.username is None and parsed.password is None
                        and parsed.port in (None, 443))
        except ValueError:
            continue
        issue = re.fullmatch(r"/" + re.escape(REPOSITORY) + r"/issues/([1-9][0-9]{0,8})/?", parsed.path, flags=re.IGNORECASE | re.ASCII)
        if own_host and issue:
            numbers.add(int(issue[1]))
    return numbers


async def fetch_release(sha: str, branch: str, *, request=None) -> dict:
    if not isinstance(sha, str) or not SHA.fullmatch(sha) or not isinstance(branch, str) or branch not in {"test", "main"}:
        raise ValueError("Unknown release revision")
    if request is None:
        async with ClientSession(timeout=ClientTimeout(total=15), trust_env=False) as session:
            async def get(path):
                async with session.get(
                    API_ROOT + path, allow_redirects=False,
                    headers={"Accept": "application/vnd.github.full+json", "X-GitHub-Api-Version": API_VERSION},
                ) as response:
                    response.raise_for_status()
                    if response.status != 200:
                        raise ValueError("Unexpected GitHub response")
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        raw.extend(chunk)
                        if len(raw) > 1024 * 1024:
                            raise ValueError("GitHub response exceeds limit")
                    return json.loads(raw)
            return await fetch_release(sha, branch, request=get)
    pulls = await request(f"/commits/{sha}/pulls?per_page=100")
    if not isinstance(pulls, list) or len(pulls) > 100:
        raise ValueError("Invalid associated pull requests")
    matches = [p for p in pulls if isinstance(p, dict) and p.get("merge_commit_sha") == sha
               and _merged_time(p.get("merged_at")) and isinstance(p.get("base"), dict)
               and p["base"].get("ref") == branch
               and isinstance(p["base"].get("repo"), dict)
               and p["base"]["repo"].get("full_name") == REPOSITORY
               and positive_number(p.get("number"))]
    if len(matches) != 1:
        raise ValueError("Merged release pull request is unknown")
    pull = matches[0]
    if "body_html" not in pull:
        raise ValueError("GitHub rendered description is missing")
    html = pull["body_html"]
    if html is None and pull.get("body") is None:
        html = ""
    if not isinstance(html, str) or len(html.encode("utf-8")) > 1024 * 1024:
        raise ValueError("Invalid rendered release description")
    # The full media type renders GFM on GitHub, including issue autolinks.
    # Use GitHub's rendering of links/code rather than guessing from raw text.
    numbers = _issue_numbers(html)
    if len(numbers) > MAX_ISSUES:
        raise ValueError("Too many release references")
    issues = []
    for number in sorted(numbers):
        issue = await request(f"/issues/{number}")
        if (not isinstance(issue, dict) or not positive_number(issue.get("number"))
                or issue["number"] != number or issue.get("repository_url") != API_ROOT):
            raise ValueError("Invalid issue reference")
        if "pull_request" not in issue:
            issues.append(number)
    return {"repository": REPOSITORY, "sha": sha, "branch": branch, "pr": pull["number"], "issues": issues}
