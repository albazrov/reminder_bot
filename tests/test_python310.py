"""Compatibility checks for the Debian application runtime, also run on newer CI."""
import ast
import unittest
from pathlib import Path


class DebianRuntimeTest(unittest.TestCase):
    def test_application(self):
        for path in (Path(__file__).resolve().parents[1] / "bot").rglob("*.py"):
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 10))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        if node.value.id == "asyncio":
                            self.assertNotIn(node.attr, {"timeout", "timeout_at", "TaskGroup", "Runner"})
