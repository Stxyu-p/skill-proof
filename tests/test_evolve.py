import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout

from skill_proof import cli, evolve, mcp_server, vault


VALID_SKILL = """---
name: demo-skill
description: Run demo workflow safely.
---

# Demo Skill

Read `references/guide.md` before acting.

## Verification
Run `pytest -q` and confirm exit code 0.
"""


class EvolveValidationTests(unittest.TestCase):
    def test_rejects_double_frontmatter_and_broken_refs_and_corrupt_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "demo-skill"
            sdir.mkdir()
            double_fm = "---\nname: demo-skill\ndescription: ok\n---\n\n---\nname: demo-skill\n---\nBody\n"
            v = evolve.validate_skill_content(double_fm, skill_dir=sdir)
            self.assertTrue(any("duplicate YAML frontmatter" in x for x in v), v)

            broken_ref = "---\nname: demo-skill\ndescription: ok\n---\nLoad `references/missing.md`.\n"
            v2 = evolve.validate_skill_content(broken_ref, skill_dir=sdir)
            self.assertTrue(any("broken reference link" in x for x in v2), v2)

            corrupt_table = "---\nname: demo-skill\ndescription: ok\n---\n## Sub-skills (load on demand)\n| >- | `references/a.md` |\n"
            v3 = evolve.validate_skill_content(corrupt_table, skill_dir=sdir)
            self.assertTrue(any("Sub-skills" in x for x in v3), v3)
            self.assertTrue(any("corrupted routing table" in x for x in v3), v3)

            stub = "---\nname: demo-skill\ndescription: ok\n---\nSome output [@#c1x12] truncated\n"
            v4 = evolve.validate_skill_content(stub, skill_dir=sdir)
            self.assertTrue(any("Trimtok stub" in x for x in v4), v4)

            long_desc = "---\nname: demo-skill\ndescription: " + ("x" * 65) + "\n---\nBody\n"
            v5 = evolve.validate_skill_content(long_desc, enforce_hermes_desc_limit=True)
            self.assertTrue(any("60-char" in x for x in v5), v5)

            bloated = "---\nname: demo-skill\ndescription: ok\n---\n" + ("line\n" * 60)
            v6 = evolve.validate_skill_content(bloated, max_lines=50)
            self.assertTrue(any("bloat guard" in x for x in v6), v6)

    def test_accepts_valid_skill_with_existing_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "demo-skill"
            (sdir / "references").mkdir(parents=True)
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            self.assertEqual(evolve.validate_skill_content(VALID_SKILL, skill_dir=sdir), [])


class EvolvePatchAndRollbackTests(unittest.TestCase):
    def test_surgical_patch_dry_run_apply_ledger_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            sdir = vdir / "demo-skill"
            state = pathlib.Path(tmp) / "state"
            (sdir / "references").mkdir(parents=True)
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (sdir / "SKILL.md").write_text(VALID_SKILL, encoding="utf-8")

            # Dry run does not mutate file or ledger
            dry = evolve.apply_patch(
                "demo-skill",
                reason="add pitfall note",
                target="## Verification",
                replacement="## Pitfalls\n- Never skip preflight.\n\n## Verification",
                vault_dir=vdir,
                state_dir=state,
                dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["changed"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual((sdir / "SKILL.md").read_text(encoding="utf-8"), VALID_SKILL)
            self.assertEqual(evolve.read_ledger(state_dir=state), [])

            # Real patch
            applied = evolve.apply_patch(
                "demo-skill",
                reason="add pitfall note",
                target="## Verification",
                replacement="## Pitfalls\n- Never skip preflight.\n\n## Verification",
                evidence=["memcore:mem-abc123"],
                vault_dir=vdir,
                state_dir=state,
            )
            self.assertTrue(applied["ok"])
            self.assertFalse(applied["dry_run"])
            self.assertIn("## Pitfalls", (sdir / "SKILL.md").read_text(encoding="utf-8"))
            ledger = evolve.read_ledger(state_dir=state, skill="demo-skill")
            self.assertEqual(len(ledger), 1)
            self.assertEqual(ledger[0]["id"], applied["entry_id"])
            self.assertEqual(ledger[0]["evidence"], ["memcore:mem-abc123"])

            # Rollback restores byte-for-byte original
            rb = evolve.rollback_patch(entry_id=applied["entry_id"], state_dir=state, vault_dir=vdir)
            self.assertTrue(rb["ok"])
            self.assertEqual((sdir / "SKILL.md").read_text(encoding="utf-8"), VALID_SKILL)
            self.assertEqual(len(evolve.read_ledger(state_dir=state, skill="demo-skill")), 2)

    def test_churn_guard_blocks_over_patching_until_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            state = pathlib.Path(tmp) / "state"
            sdir = vdir / "demo-skill"
            (sdir / "references").mkdir(parents=True)
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (sdir / "SKILL.md").write_text(VALID_SKILL, encoding="utf-8")

            for i in range(2):
                res = evolve.apply_patch(
                    "demo-skill",
                    reason=f"iter {i}",
                    content=VALID_SKILL + f"\n<!-- v{i} -->\n",
                    vault_dir=vdir,
                    state_dir=state,
                    max_patches_per_24h=2,
                )
                self.assertTrue(res["ok"])

            with self.assertRaises(ValueError) as ctx:
                evolve.apply_patch(
                    "demo-skill",
                    reason="iter 2 should block",
                    content=VALID_SKILL + "\n<!-- v2 -->\n",
                    vault_dir=vdir,
                    state_dir=state,
                    max_patches_per_24h=2,
                )
            self.assertIn("churn guard", str(ctx.exception))

            forced = evolve.apply_patch(
                "demo-skill",
                reason="iter 2 forced",
                content=VALID_SKILL + "\n<!-- v2 -->\n",
                vault_dir=vdir,
                state_dir=state,
                max_patches_per_24h=2,
                force=True,
            )
            self.assertTrue(forced["ok"])

    def test_junction_stays_intact_across_patch_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            client = pathlib.Path(tmp) / "client"
            state = pathlib.Path(tmp) / "state"
            sdir = vdir / "demo-skill"
            (sdir / "references").mkdir(parents=True)
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (sdir / "SKILL.md").write_text(VALID_SKILL, encoding="utf-8")
            client.mkdir()

            link_path = client / "demo-skill"
            linked = vault.create_junction_or_link(sdir, link_path, force=True)
            if not linked:
                self.skipTest("symlinks/junctions unavailable in this environment")

            res = evolve.apply_patch(
                "demo-skill",
                reason="junction test",
                target="Run demo workflow safely.",
                replacement="Run demo workflow safely and deterministically.",
                vault_dir=vdir,
                state_dir=state,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(vault._is_reparse(link_path) or link_path.is_symlink())
            self.assertIn("deterministically", (link_path / "SKILL.md").read_text(encoding="utf-8"))

            rb = evolve.rollback_patch(skill="demo-skill", state_dir=state, vault_dir=vdir)
            self.assertTrue(rb["ok"])
            self.assertTrue(vault._is_reparse(link_path) or link_path.is_symlink())
            self.assertEqual((link_path / "SKILL.md").read_text(encoding="utf-8"), VALID_SKILL)

    def test_create_and_rollback_removes_created_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            state = pathlib.Path(tmp) / "state"
            content = "---\nname: fresh-skill\ndescription: Fresh skill.\n---\n# Fresh\n"
            res = evolve.apply_patch(
                "fresh-skill",
                reason="create new skill",
                content=content,
                vault_dir=vdir,
                state_dir=state,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "create")
            self.assertTrue((vdir / "fresh-skill" / "SKILL.md").is_file())

            rb = evolve.rollback_patch(entry_id=res["entry_id"], state_dir=state, vault_dir=vdir)
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["action"], "rollback_delete")
            self.assertFalse((vdir / "fresh-skill" / "SKILL.md").exists())


class EvolveQueueAndSurfacesTests(unittest.TestCase):
    def test_evolve_queue_collects_hygiene_audit_candidates_and_memcore(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            bad_dir = vdir / "broken-skill"
            bad_dir.mkdir(parents=True)
            (bad_dir / "SKILL.md").write_text(
                "---\nname: broken-skill\ndescription: Broken.\n---\nSee `references/nope.md`.\n",
                encoding="utf-8",
            )

            audit = pathlib.Path(tmp) / "audit.jsonl"
            audit_rows = [
                {"schema": "skill-proof.audit.v1", "status": "no_match", "override_loaded": "missed-skill"},
                {"schema": "skill-proof.audit.v1", "status": "no_match", "override_loaded": "missed-skill"},
                {"schema": "skill-proof.audit.v1", "status": "selected", "selected": "wrong-a", "override_loaded": "right-b"},
                {"schema": "skill-proof.audit.v1", "status": "selected", "selected": "wrong-a", "override_loaded": "right-b"},
                {"schema": "skill-proof.audit.v1", "status": "selected", "selected": "noisy-x", "compliance": "skipped_nudge"},
                {"schema": "skill-proof.audit.v1", "status": "selected", "selected": "noisy-x", "compliance": "skipped_nudge"},
                {"schema": "skill-proof.audit.v1", "status": "selected", "selected": "noisy-x", "compliance": "skipped_nudge"},
            ]
            audit.write_text("\n".join(json.dumps(r) for r in audit_rows) + "\n", encoding="utf-8")

            cands = pathlib.Path(tmp) / "cands.jsonl"
            cands.write_text(
                json.dumps({
                    "schema": "skill-proof.candidate.v1",
                    "name": "grad-skill",
                    "description": "Graduated procedure",
                    "steps": ["Run check"],
                }) + "\n",
                encoding="utf-8",
            )

            mdb = pathlib.Path(tmp) / "memory.db"
            conn = sqlite3.connect(str(mdb))
            try:
                conn.execute(
                    "CREATE TABLE memory (id TEXT, lifecycle TEXT, memory_type TEXT, content TEXT, when_to_use TEXT, updated_at TEXT)"
                )
                conn.execute(
                    "INSERT INTO memory VALUES ('mem-1', 'accepted', 'lesson', 'Always close SQLite handles on Windows', 'testing', '2026-12-06T00:00:00Z')"
                )
                conn.commit()
            finally:
                conn.close()

            q = evolve.evolve_queue(
                audit_path=audit,
                vault_dir=vdir,
                candidates_path=cands,
                include_memcore=True,
                memcore_db=mdb,
            )
            kinds = {t["kind"] for t in q["tickets"]}
            self.assertIn("hygiene_violation", kinds)
            self.assertIn("router_miss", kinds)
            self.assertIn("wrong_selection", kinds)
            self.assertIn("noisy_nudge", kinds)
            self.assertIn("graduation_candidate", kinds)
            self.assertIn("memcore_lesson", kinds)

    def test_mcp_and_cli_evolve_end_to_end(self):
        tools_res = mcp_server.handle({"method": "tools/list"})
        tool_names = {t["name"] for t in tools_res["tools"]}
        for expected in ("skill_evolve_queue", "skill_apply_patch", "skill_ledger", "skill_rollback"):
            self.assertIn(expected, tool_names)

        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            state = pathlib.Path(tmp) / "state"
            sdir = vdir / "demo-skill"
            (sdir / "references").mkdir(parents=True)
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (sdir / "SKILL.md").write_text(VALID_SKILL, encoding="utf-8")

            # MCP apply -> ledger -> rollback
            call_patch = mcp_server.handle({
                "method": "tools/call",
                "params": {
                    "name": "skill_apply_patch",
                    "arguments": {
                        "skill": "demo-skill",
                        "reason": "mcp patch test",
                        "target": "Run `pytest -q`",
                        "replacement": "Run `pytest -q --tb=short`",
                        "vault_dir": str(vdir),
                        "state_dir": str(state),
                    },
                },
            })
            self.assertFalse(call_patch["isError"])
            patch_payload = json.loads(call_patch["content"][0]["text"])
            self.assertTrue(patch_payload["ok"])

            call_ledger = mcp_server.handle({
                "method": "tools/call",
                "params": {"name": "skill_ledger", "arguments": {"state_dir": str(state)}},
            })
            self.assertEqual(json.loads(call_ledger["content"][0]["text"])["count"], 1)

            call_rb = mcp_server.handle({
                "method": "tools/call",
                "params": {
                    "name": "skill_rollback",
                    "arguments": {"skill": "demo-skill", "vault_dir": str(vdir), "state_dir": str(state)},
                },
            })
            self.assertFalse(call_rb["isError"])
            self.assertEqual((sdir / "SKILL.md").read_text(encoding="utf-8"), VALID_SKILL)

            # CLI queue & patch & ledger & rollback
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["evolve", "queue", "--vault", str(vdir), "--json"])
            self.assertEqual(rc, 0)
            self.assertIn("tickets", json.loads(buf.getvalue()))

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main([
                    "evolve", "patch",
                    "--skill", "demo-skill",
                    "--reason", "cli patch",
                    "--target", "Run `pytest -q`",
                    "--replacement", "Run `pytest -v`",
                    "--vault", str(vdir),
                    "--state-dir", str(state),
                    "--json",
                ])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
