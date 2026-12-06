import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from skill_proof import _catalog, core, eval_suite, evolve, mcp_server


HUB_SKILL = """---
name: ig-growth
description: Instagram growth and content hub for reels, carousels, captions, and viral research.
metadata:
  consolidated_from:
    - ig-caption
    - ig-viral
    - legacy-ig-alias
---

# IG Growth Hub

| Task | Read First |
| :--- | :--- |
| Captions | `references/ig-caption/SKILL.md` |
| Viral research | `references/ig-viral/SKILL.md` |
"""

SUB_CAPTION = """---
name: ig-caption
description: Write IG captions.
---
# IG Caption
"""

SUB_VIRAL = """---
name: ig-viral
description: Find viral reels.
---
# IG Viral
"""


class HubAwareDeepRoutingTests(unittest.TestCase):
    def test_consolidated_from_and_sub_skills_route_to_hub_with_recommended_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            hub = vdir / "ig-growth"
            (hub / "references" / "ig-caption").mkdir(parents=True)
            (hub / "references" / "ig-viral").mkdir(parents=True)
            (hub / "SKILL.md").write_text(HUB_SKILL, encoding="utf-8")
            (hub / "references" / "ig-caption" / "SKILL.md").write_text(SUB_CAPTION, encoding="utf-8")
            (hub / "references" / "ig-viral" / "SKILL.md").write_text(SUB_VIRAL, encoding="utf-8")

            eng = core.SkillProofEngine.from_config({"vault": vdir})

            # Explicit consolidated alias resolves to hub + deep reference
            sel1 = eng.begin_turn(turn_id="t1", session_id="s1", task_id="k1", query="use $ig-caption").selection
            self.assertEqual(sel1.status, "selected")
            self.assertEqual(sel1.reason, "explicit_skill_alias")
            self.assertEqual(sel1.selected.skill.name, "ig-growth")
            self.assertEqual(sel1.selected.recommended_reference, "references/ig-caption/SKILL.md")

            # Explicit consolidated_from alias without subfolder still resolves to hub
            sel2 = eng.begin_turn(turn_id="t2", session_id="s1", task_id="k2", query="use $legacy-ig-alias").selection
            self.assertEqual(sel2.status, "selected")
            self.assertEqual(sel2.selected.skill.name, "ig-growth")
            self.assertIsNone(sel2.selected.recommended_reference)

            # Natural language mentioning sub-skill slug routes to hub + exact deep reference
            sel3 = eng.begin_turn(
                turn_id="t3", session_id="s1", task_id="k3", query="find viral reels with ig-viral"
            ).selection
            self.assertEqual(sel3.status, "selected")
            self.assertEqual(sel3.selected.skill.name, "ig-growth")
            self.assertEqual(sel3.selected.recommended_reference, "references/ig-viral/SKILL.md")


class TelemetryHygieneTests(unittest.TestCase):
    def test_mcp_audit_skips_writes_for_temp_roots_or_test_runners(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            (vdir / "demo-skill").mkdir(parents=True)
            (vdir / "demo-skill" / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: Demo workflow.\n---\n# Demo\n",
                encoding="utf-8",
            )
            fake_audit = pathlib.Path(tmp) / "prod_audit.jsonl"
            with mock.patch.dict(os.environ, {"SKILL_PROOF_AUDIT_PATH": ""}, clear=False):
                with mock.patch("skill_proof.doctor.resolve_audit_path", return_value=fake_audit):
                    mcp_server._tool_select({"query": "use $demo-skill", "roots": [str(vdir)]})
            self.assertFalse(fake_audit.exists())
            self.assertTrue(mcp_server._roots_are_temporary({"r": vdir}))


class GoldenEvalAndRegressionGateTests(unittest.TestCase):
    def test_eval_suite_blocks_and_auto_rolls_back_regressing_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            state = pathlib.Path(tmp) / "state"
            hub = vdir / "ig-growth"
            (hub / "references" / "ig-caption").mkdir(parents=True)
            (hub / "references" / "ig-viral").mkdir(parents=True)
            (hub / "SKILL.md").write_text(HUB_SKILL, encoding="utf-8")
            (hub / "references" / "ig-caption" / "SKILL.md").write_text(SUB_CAPTION, encoding="utf-8")
            (hub / "references" / "ig-viral" / "SKILL.md").write_text(SUB_VIRAL, encoding="utf-8")

            suite_file = state / "golden.json"
            state.mkdir(parents=True, exist_ok=True)
            suite_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "g1",
                            "query": "Instagram carousel and viral reels growth",
                            "expected_skill": "ig-growth",
                            "expected_reference": "references/ig-viral/SKILL.md",
                        },
                        {"id": "g2", "query": "what is the capital of France?", "expected_skill": None},
                    ]
                ),
                encoding="utf-8",
            )

            before = eval_suite.run_eval_suite(suite_file, vault_dir=vdir)
            self.assertEqual(before["passed"], 2)
            self.assertEqual(before["accuracy"], 1.0)
            self.assertEqual(before["reference_accuracy"], 1.0)

            # Bad patch destroys description keywords -> causes routing regression -> auto-rollback!
            bad_md = HUB_SKILL.replace(
                "Instagram growth and content hub for reels, carousels, captions, and viral research.",
                "Unrelated banana recipes.",
            )
            res = evolve.apply_patch(
                "ig-growth",
                reason="bad description rewrite",
                content=bad_md,
                vault_dir=vdir,
                state_dir=state,
                eval_suite_path=suite_file,
                block_on_regression=True,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("rolled_back_on_regression"))
            self.assertTrue(res["eval_diff"]["regressed"])
            # Original file restored byte-for-byte
            self.assertEqual((hub / "SKILL.md").read_text(encoding="utf-8"), HUB_SKILL)


class OutcomeFailureAndDigestTests(unittest.TestCase):
    def test_evolve_queue_surfaces_execution_failures_and_digest_renders(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = pathlib.Path(tmp) / "vault"
            state = pathlib.Path(tmp) / "state"
            (vdir / "android-adb").mkdir(parents=True)
            (vdir / "android-adb" / "SKILL.md").write_text(
                "---\nname: android-adb\ndescription: Android ADB ops.\n---\n# ADB\n",
                encoding="utf-8",
            )

            audit = pathlib.Path(tmp) / "audit.jsonl"
            rows = [
                {
                    "schema": "skill-proof.audit.v1",
                    "status": "selected",
                    "selected": "android-adb",
                    "compliance": "compliant",
                    "tools": {"tool_outcomes": [{"tool": "terminal", "status": "failed"}]},
                },
                {
                    "schema": "skill-proof.audit.v1",
                    "status": "selected",
                    "selected": "android-adb",
                    "compliance": "compliant",
                    "tools": {"tool_outcomes": [{"tool": "terminal", "status": "failed"}]},
                },
            ]
            audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            q = evolve.evolve_queue(audit_path=audit, vault_dir=vdir)
            fail_tickets = [t for t in q["tickets"] if t["kind"] == "skill_execution_failure"]
            self.assertEqual(len(fail_tickets), 1)
            self.assertEqual(fail_tickets[0]["skill"], "android-adb")
            self.assertIn("terminal(2x)", fail_tickets[0]["reason"])

            dig = evolve.evolve_digest(audit_path=audit, vault_dir=vdir, state_dir=state, include_memcore=False)
            self.assertIn("# Skill Proof Evolution Digest", dig["markdown"])
            self.assertIn("skill_execution_failure", dig["markdown"])


if __name__ == "__main__":
    unittest.main()
