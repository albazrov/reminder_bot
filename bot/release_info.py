"""Bounded public release metadata, resolved in the background, never by UI clicks."""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout

REPOSITORY = "albazrov/reminder_bot"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
WEB_ROOT = f"https://github.com/{REPOSITORY}"
SHA = re.compile(r"[0-9a-f]{40}")
MAX_ISSUES = 10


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


def _markdown_title_end(text: str, index: int) -> int:
    if index >= len(text) or text[index] not in ("\"", "'", "("):
        raise ValueError("Invalid Markdown title")
    delimiter = ")" if text[index] == "(" else text[index]
    index += 1
    while index < len(text) and text[index] != delimiter:
        if text[index] == "\\" and index + 1 < len(text):
            index += 1
        index += 1
    if index == len(text):
        raise ValueError("Unterminated Markdown title")
    return index + 1


def _reference_text(body: str) -> str:
    """Linear Markdown-label filtering; malformed links remain retryable."""
    definitions = {}
    definition = re.compile(r"(?m)^[ \t]{0,3}\[([^\]\n]+)\]:[ \t]*(<[^>\n]*>|[^\s\n]+)([^\n]*)$")

    def reference_definition(match):
        suffix = match[3].strip()
        if suffix and _markdown_title_end(suffix, 0) != len(suffix):
            raise ValueError("Invalid Markdown reference suffix")
        target = match[2].removeprefix("<").removesuffix(">")
        definitions[" ".join(match[1].casefold().split())] = target
        return " " + target + " "

    body = definition.sub(reference_definition, body)
    chunks = []
    index, length = 0, len(body)

    def label_end(start):
        depth, end = 1, start + 1
        while end < length and depth:
            char = body[end]
            end += 1
            if char == "\\" and end < length:
                end += 1
            elif char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
        if depth:
            raise ValueError("Unterminated Markdown label")
        return end

    while index < length:
        start = index
        if body[index] == "\\" and index + 1 < length:
            chunks.append(body[index:index + 2])
            index += 2
            continue
        if body[index] != "[":
            index += 1
            while index < length and body[index] not in "[\\":
                index += 1
            chunks.append(body[start:index])
            continue
        index = label_end(start)
        label = " ".join(body[start + 1:index - 1].casefold().split())
        if index < length and body[index] == "[":
            end = label_end(index)
            reference = " ".join(body[index + 1:end - 1].casefold().split()) or label
            if reference in definitions:
                # Definition destinations already occur once in the text.
                # Repeating a long URL per use would expand a bounded body.
                chunks.append(" ")
                index = end
            else:
                # Preserve the first literal/shortcut; the second label may
                # start a valid link with the following label. At most two
                # scans per label, without rewinding over the first one.
                chunks.append(" " if label in definitions else body[start:index])
            continue
        if index == length or body[index] != "(":
            chunks.append(" " if label in definitions else body[start:index])
            continue
        index += 1
        while index < length and body[index].isspace():
            index += 1
        target_start = index
        if index < length and body[index] == "<":
            index += 1
            target_start = index
            while index < length and body[index] != ">":
                index += 1
            if index == length:
                raise ValueError("Unterminated Markdown destination")
            target = body[target_start:index]
            index += 1
        else:
            depth = 0
            while index < length:
                char = body[index]
                if depth == 0 and (char.isspace() or char == ")"):
                    break
                index += 1
                if char == "\\" and index < length:
                    index += 1
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
            if depth:
                raise ValueError("Unterminated Markdown destination")
            target = body[target_start:index]
        while index < length and body[index].isspace():
            index += 1
        if index < length and body[index] in ("\"", "'", "("):
            index = _markdown_title_end(body, index)
            while index < length and body[index].isspace():
                index += 1
        if index == length or body[index] != ")":
            raise ValueError("Unterminated Markdown link")
        index += 1
        chunks.append(" " + target + " ")
    return "".join(chunks)


async def fetch_release(sha: str, branch: str, *, request=None) -> dict:
    if not isinstance(sha, str) or not SHA.fullmatch(sha) or not isinstance(branch, str) or branch not in {"test", "main"}:
        raise ValueError("Unknown release revision")
    if request is None:
        async with ClientSession(timeout=ClientTimeout(total=15), trust_env=False) as session:
            async def get(path):
                async with session.get(
                    API_ROOT + path, allow_redirects=False,
                    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"},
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
    body = pull.get("body") or ""
    if not isinstance(body, str) or len(body) > 65536:
        raise ValueError("Invalid release description")
    # Explicit same-repository references only; issue endpoints also return PRs,
    # so verify each reference before presenting it as a task.
    references = _reference_text(body)
    numbers = set()
    for url in re.findall(r"https?://[^\s<>\"')\]]+", references):
        try:
            parsed = urlsplit(url.rstrip(".,;!"))
        except ValueError:
            continue
        local_issue = re.fullmatch(r"/" + re.escape(REPOSITORY) + r"/issues/([1-9][0-9]{0,8})/?", parsed.path)
        if parsed.scheme == "https" and parsed.netloc == "github.com" and local_issue:
            numbers.add(int(local_issue[1]))
    bare_references = re.sub(r"https?://[^\s<>]+", " ", references)
    numbers.update(int(n) for n in re.findall(r"(?<![\w/\\])#([1-9][0-9]{0,8})\b", bare_references))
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
