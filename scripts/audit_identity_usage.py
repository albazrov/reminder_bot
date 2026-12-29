"""Find potential identity lookups in project sources. No database or credentials are opened."""
from __future__ import annotations

import ast
from collections import Counter
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
LABEL = r"(?:name|local_name|old_name|new_name|peer_name|task|task_name|person_key|short_name)"
SQL = re.compile(r"\b(?:SELECT|UPDATE|DELETE|INSERT|JOIN|WHERE|AND|ON)\b", re.I)
MATCH = re.compile(rf"\b{LABEL}\s*(?:=|IS\b|IN\s*\()|(?:=|IS\s+)\s*\w+\.{LABEL}\b", re.I)
RELATION = re.compile(r"\b(?:user_id|membership_id|issue_id|account_id|telegram_id|contact_id|replacement_id)\b", re.I)
JS = re.compile(r"\.(?:find|filter|some|findIndex)\(.*?\.(?:name|task|local_name)\s*={2,3}")


def key_label(node):
    if isinstance(node, ast.Name):
        return node.id in {"name", "task", "person_key", "task_name", "peer_name"}
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value in ("name", "task", "person_key", "local_name", "task_name")
    if isinstance(node, ast.Tuple):
        return any(key_label(x) for x in node.elts)
    return False


def inspect_python(source):
    tree = ast.parse(source)
    parts = {id(child) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for child in node.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            value = "".join(str(v.value) if isinstance(v, ast.Constant) else "?" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in parts:
            value = node.value
        elif (isinstance(node, ast.Subscript) and key_label(node.slice)
              or isinstance(node, ast.DictComp) and key_label(node.key)
              or isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in {"get", "setdefault", "pop"} and node.args and key_label(node.args[0])):
            yield node.lineno, "python_label_key"
            continue
        else:
            continue
        if SQL.search(value) and MATCH.search(value):
            yield node.lineno, "sql_with_id" if RELATION.search(value) else "sql_review"


def audit(root=ROOT):
    hits = []
    counts = Counter()
    groups = [root.glob("*.py"), *((root / folder).rglob("*") for folder in ("bot", "scripts", "webapp"))]
    for group in groups:
        for path in sorted(group):
            if path.suffix not in {".py", ".js", ".sql", ".html"} or not path.is_file():
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            source = path.read_text(encoding="utf-8")
            counts[path.suffix] += 1
            if path.suffix == ".py":
                found = inspect_python(source)
            else:
                found = ((n, "sql_review" if path.suffix == ".sql" else "js_label_match")
                         for n, line in enumerate(source.splitlines(), 1)
                         if (MATCH if path.suffix == ".sql" else JS).search(line))
            for line, kind in sorted(set(found)):
                hits.append({"path": path.relative_to(root).as_posix(), "line": line, "kind": kind})
    return {"files": counts, "candidates": Counter(hit["kind"] for hit in hits), "locations": hits}


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
