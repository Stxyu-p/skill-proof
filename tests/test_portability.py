"""Portability tests: cross-agent root detection, the CLI, and the MCP server."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from skill_proof import core, mcp_server


class FakeVectorIndex:
    def __init__(self):
        self.sync_calls = 0
        self.fastpath = False
        self._memory_vectors = {"demo-skill": (1.0, 0.0)}

    def sync_catalog(self, skills):
        self.sync_calls += 1

    def rank(self, query, top_k=20):
        return []

    def record_lexical_fastpath(self):
        self.fastpath = True



_PLUGIN_DIR = pathlib.Path(__file__).resolve().parents[1]


def _skill_bytes(name: str, description: str) -> bytes:
    return f"---\nname: {name}\ndescription: {description}\n---\n\nBody text.\n".encode("utf-8")


class RootDetectionTests(unittest.TestCase):
    def test_detects_only_existing_roots_in_precedence_order(self):
        with tempfile.TemporaryDirectory(prefix="skill_proof_detect_") as tmp:
            home = pathlib.Path(tmp) / "home"
            cwd = pathlib.Path(tmp) / "project"
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".agents" / "skills").mkdir(parents=True)
            (home / ".gemini" / "antigravity-cli" / "skills").mkdir(parents=True)
            (cwd / ".agents" / "skills").mkdir(parents=True)
            (home / ".cursor" / "skills").mkdir(parents=True)

            detected = core.detect_agent_roots(home=home, cwd=cwd, hermes_home="")

            self.assertEqual(
                list(detected),
                ["project-agents", "agents", "claude", "antigravity-cli", "cursor"],
            )
            self.assertEqual(detected["agents"], home / ".agents" / "skills")
            self.assertNotIn("gemini", detected)
            self.assertNotIn("opencode", detected)

    def test_detects_codex_and_gemini_config_roots(self):
        with tempfile.TemporaryDirectory(prefix="skill_proof_detect_extra_") as tmp:
            home = pathlib.Path(tmp) / "home"
            (home / ".codex" / "skills").mkdir(parents=True)
            (home / ".gemini" / "config" / "skills").mkdir(parents=True)
            detected = core.detect_agent_roots(home=home, hermes_home="")
            self.assertIn("codex", detected)
            self.assertIn("gemini-config", detected)
            self.assertEqual(detected["codex"], home / ".codex" / "skills")
            self.assertEqual(detected["gemini-config"], home / ".gemini" / "config" / "skills")

    def test_detects_qwen_trae_void_continue_roots_when_present(self):
        with tempfile.TemporaryDirectory(prefix="skill_proof_detect_new_") as tmp:
            home = pathlib.Path(tmp) / "home"
            for name in ("qwen", "trae", "void", "continue"):
                (home / f".{name}" / "skills").mkdir(parents=True)
            detected = core.detect_agent_roots(home=home, hermes_home="")
            for name in ("qwen", "trae", "void", "continue"):
                self.assertIn(name, detected)
                self.assertEqual(detected[name], home / f".{name}" / "skills")

    def test_new_roots_absent_are_not_detected_and_not_created(self):
        with tempfile.TemporaryDirectory(prefix="skill_proof_detect_absent_") as tmp:
            home = pathlib.Path(tmp) / "home"
            home.mkdir(parents=True)
            detected = core.detect_agent_roots(home=home, hermes_home="")
            for name in ("qwen", "trae", "void", "continue"):
                self.assertNotIn(name, detected)
                self.assertFalse((home / f".{name}").exists())


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="skill_proof_cli_")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        folder = self.root / "demo-skill"
        folder.mkdir()
        (folder / "SKILL.md").write_bytes(_skill_bytes("demo-skill", "Demo workflow"))

    def run_cli(self, *arguments):
        completed = subprocess.run(
            [sys.executable, str(_PLUGIN_DIR / "cli.py"), *arguments],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout

    def test_select_json(self):
        output = self.run_cli("select", "--query", "Use $demo-skill", "--root", str(self.root), "--json")
        payload = json.loads(output)
        self.assertEqual(payload["version"], core.__version__)
        self.assertEqual(payload["decision"]["status"], "selected")
        self.assertEqual(payload["selected"]["name"], "demo-skill")
        self.assertEqual(payload["selected"]["root_id"], "root-1")

    def test_scan_json_counts_and_suggestions(self):
        output = self.run_cli("scan", "--root", str(self.root), "--json")
        payload = json.loads(output)
        self.assertEqual(payload["skill_count"], 1)
        self.assertEqual(payload["diagnostic_counts"], {})
        self.assertEqual(payload["root_suggestions"], [])

    def test_select_plain_text(self):
        output = self.run_cli("select", "--query", "Use $demo-skill", "--root", str(self.root))
        self.assertIn("decision: selected (explicit_skill)", output)
        self.assertIn("demo-skill", output)

    def test_roots_json(self):
        payload = json.loads(self.run_cli("roots", "--json"))
        self.assertEqual(payload["version"], core.__version__)
        self.assertIsInstance(payload["roots"], dict)

    def test_read_outline_cli_omits_body_and_code(self):
        skill_file = self.root / "demo-skill" / "SKILL.md"
        skill_file.write_text(chr(10).join([
            "---", "name: demo-skill", "description: Demo workflow", "---", "",
            "# Deploy", "", "This paragraph must be omitted.", "", "## Procedure",
            "1. Inspect service health", "2. Restart affected worker", "", "```bash",
            "secret-command", "```", "",
        ]), encoding="utf-8")
        payload = json.loads(self.run_cli(
            "read", "demo-skill", "--level", "outline", "--root", str(self.root), "--json"
        ))
        self.assertEqual(payload["level"], "outline")
        self.assertEqual(payload["content"].splitlines(), [
            "# Deploy", "## Procedure", "1. Inspect service health", "2. Restart affected worker"
        ])
        self.assertNotIn("paragraph must be omitted", payload["content"])
        self.assertNotIn("secret-command", payload["content"])


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="skill_proof_mcp_")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        folder = self.root / "demo-skill"
        folder.mkdir()
        (folder / "SKILL.md").write_bytes(_skill_bytes("demo-skill", "Demo workflow"))

    def converse(self, requests):
        completed = subprocess.run(
            [sys.executable, str(_PLUGIN_DIR / "mcp_server.py")],
            input="\n".join(json.dumps(item) for item in requests) + "\n",
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]

    def test_initialize_lists_tools_and_calls_select(self):
        responses = self.converse(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "skill_select",
                        "arguments": {"query": "Use $demo-skill", "roots": [str(self.root)]},
                    },
                },
            ]
        )
        # The notification gets no response.
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "skill-proof")
        tool_names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "skill_roots",
                "skill_scan",
                "skill_select",
                "skill_search",
                "skill_read",
                "skill_doctor",
                "skill_vault_status",
                "skill_overlap",
                "skill_evolve_queue",
                "skill_apply_patch",
                "skill_ledger",
                "skill_rollback",
                "skill_eval_suite",
                "skill_evolve_digest",
            ],
        )
        call = responses[2]["result"]
        self.assertFalse(call["isError"])
        payload = json.loads(call["content"][0]["text"])
        self.assertEqual(payload["selected"]["name"], "demo-skill")
        self.assertEqual(payload["decision"]["status"], "selected")

        # Test skill_search and skill_read
        more_responses = self.converse(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "skill_search",
                        "arguments": {"query": "demo workflow", "roots": [str(self.root)]},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "skill_read",
                        "arguments": {"name": "demo-skill", "roots": [str(self.root)]},
                    },
                },
            ]
        )
        self.assertEqual(len(more_responses), 2)
        search_res = json.loads(more_responses[0]["result"]["content"][0]["text"])
        self.assertTrue(len(search_res["results"]) > 0)
        self.assertEqual(search_res["results"][0]["name"], "demo-skill")
        read_res = json.loads(more_responses[1]["result"]["content"][0]["text"])
        self.assertEqual(read_res["name"], "demo-skill")
        self.assertIn("Demo workflow", read_res["content"])

    def test_skill_read_duplicate_names_returns_error_without_content(self):
        duplicate = self.root / "duplicate"
        duplicate.mkdir()
        (duplicate / "SKILL.md").write_bytes(_skill_bytes("Demo-Skill", "Another demo"))

        response = mcp_server.handle(
            {
                "method": "tools/call",
                "params": {
                    "name": "skill_read",
                    "arguments": {"name": "demo-skill", "roots": [str(self.root)]},
                },
            }
        )

        self.assertTrue(response["isError"])
        text = response["content"][0]["text"]
        self.assertNotIn("Body text", text)
        self.assertIn("ambiguous", text.lower())

    def test_skill_read_outline_mcp_omits_body_and_code(self):
        skill_file = self.root / "demo-skill" / "SKILL.md"
        skill_file.write_text(chr(10).join([
            "---", "name: demo-skill", "description: Demo workflow", "---", "",
            "# Deploy", "", "This paragraph must be omitted.", "", "## Procedure",
            "1. Inspect service health", "2. Restart affected worker", "", "```bash",
            "secret-command", "```", "",
        ]), encoding="utf-8")
        response = mcp_server.handle({
            "method": "tools/call",
            "params": {
                "name": "skill_read",
                "arguments": {"name": "demo-skill", "roots": [str(self.root)], "level": "outline"},
            },
        })
        payload = json.loads(response["content"][0]["text"])
        self.assertFalse(response["isError"])
        self.assertEqual(payload["level"], "outline")
        self.assertEqual(payload["content"].splitlines(), [
            "# Deploy", "## Procedure", "1. Inspect service health", "2. Restart affected worker"
        ])
        self.assertNotIn("paragraph must be omitted", payload["content"])
        self.assertNotIn("secret-command", payload["content"])

    def test_explicit_skill_select_skips_vector_catalog_sync(self):
        vector_index = FakeVectorIndex()
        with patch.object(mcp_server, "_vector_index", return_value=vector_index) as get_index:
            result = mcp_server._tool_select(
                {"query": "Use $demo-skill", "roots": [str(self.root)]}
            )

        self.assertEqual(result["decision"]["status"], "selected")
        get_index.assert_not_called()
        self.assertEqual(vector_index.sync_calls, 0)

    def test_explicit_skill_search_skips_vector_catalog_sync(self):
        vector_index = FakeVectorIndex()
        with patch.object(mcp_server, "_vector_index", return_value=vector_index) as get_index:
            result = mcp_server._tool_search(
                {"query": "Use $demo-skill", "roots": [str(self.root)]}
            )

        self.assertTrue(result["results"])
        get_index.assert_not_called()
        self.assertEqual(vector_index.sync_calls, 0)

    def test_non_explicit_mcp_queries_still_sync_vector_catalog(self):
        for handler, query in (
            (mcp_server._tool_select, "find a demo workflow"),
            (mcp_server._tool_search, "find a demo workflow"),
        ):
            with self.subTest(handler=handler.__name__):
                vector_index = FakeVectorIndex()
                # The engines resolve the index through the shared factory's
                # env resolver (core.vector_index_from_env), not a module-local
                # helper, since the unified-pipeline migration.
                with patch.object(core, "vector_index_from_env", return_value=vector_index):
                    handler({"query": query, "roots": [str(self.root)]})
                self.assertEqual(vector_index.sync_calls, 1)

    def test_unknown_method_and_tool_errors_do_not_crash(self):
        responses = self.converse(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "no/such/method"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "no-such-tool", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "skill_select", "arguments": {"query": "  "}},
                },
                {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            ]
        )
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0]["error"]["code"], -32601)
        self.assertEqual(responses[1]["error"]["code"], -32601)
        self.assertTrue(responses[2]["result"]["isError"])
        self.assertEqual(responses[3]["result"], {})


class VersionConsistencyTests(unittest.TestCase):
    def test_manifest_matches_core_version(self):
        manifest = (_PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")
        version_lines = [line for line in manifest.splitlines() if line.startswith("version:")]
        if version_lines:
            self.assertEqual(version_lines[0].split(":", 1)[1].strip(), core.__version__)
        from skill_proof import mcp_server
        self.assertEqual(mcp_server.SERVER_INFO["version"], core.__version__)


if __name__ == "__main__":
    unittest.main()
