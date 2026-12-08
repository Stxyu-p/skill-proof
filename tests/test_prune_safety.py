"""Fail-closed pruning regressions for Skill Proof."""
import json
import pathlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from skill_proof import cli
from skill_proof.prune import audit_stats, prune_dead_skills


class TestPruneSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.archive = self.root / "archive"
        self.skill("unused-skill")
        self.audit = self.root / "audit.jsonl"
        # Keep host usage evidence hermetic: never read the real ~/.hermes ledger.
        self.usage = self.root / "usage.json"
        env = patch.dict("os.environ", {"SKILL_PROOF_USAGE_FILE": str(self.usage)})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def skill(self, name, marker="source"):
        path = self.vault / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(f"# {name}\n{marker}\n", encoding="utf-8")
        return path

    def write_usage(self, **entries):
        payload = {name: {"use_count": count, "last_used_at": "2026-12-06T00:00:00+00:00"}
                   for name, count in entries.items()}
        self.usage.write_text(json.dumps(payload), encoding="utf-8")

    def write_audit(self, *records):
        self.audit.write_text("".join(json.dumps({"schema": "skill-proof.audit.v1", "status": "selected", **r}) + "\n" for r in records), encoding="utf-8")

    def test_missing_audit_refuses_automatic_pruning(self):
        result = prune_dead_skills(vault_dir=self.vault, archive_dir=self.archive, audit_path=self.audit)
        self.assertTrue(result["refused"])
        self.assertEqual(audit_stats(audit_path=self.audit, vault_dir=self.vault)["dead_skills"], [])
        self.assertTrue((self.vault / "unused-skill").exists())
        self.assertFalse(self.archive.exists())

    def test_corrupt_audit_refuses_automatic_pruning(self):
        self.audit.write_text("not-json\n", encoding="utf-8")
        result = prune_dead_skills(vault_dir=self.vault, archive_dir=self.archive, audit_path=self.audit)
        self.assertTrue(result["refused"])
        self.assertTrue((self.vault / "unused-skill").exists())

    def test_schema_only_records_are_not_usable_for_pruning(self):
        self.write_audit({"status": None, "selected": None})
        stats = audit_stats(audit_path=self.audit, vault_dir=self.vault)
        self.assertFalse(stats["prune_safe"])
        self.assertEqual(stats["dead_skills"], [])

    def test_loaded_and_override_loaded_skills_are_not_marked_dead(self):
        self.skill("host-loaded")
        self.skill("override-loaded")
        self.write_audit(
            {"selected": "host-loaded", "loaded": True},
            {"selected": None, "loaded": False, "override_loaded": "override-loaded"},
        )
        stats = audit_stats(audit_path=self.audit, vault_dir=self.vault)
        self.assertNotIn("host-loaded", stats["dead_skills"])
        self.assertNotIn("override-loaded", stats["dead_skills"])
        self.assertIn("unused-skill", stats["dead_skills"])

    def test_cli_prune_passes_audit_path_and_defaults_to_dry_run(self):
        with patch("skill_proof.prune.prune_dead_skills", return_value={
            "vault_dir": "vault", "archive_dir": "archive", "pruned_count": 0,
            "skipped_count": 0, "pruned": [], "skipped": [], "dry_run": True,
        }) as prune:
            self.assertEqual(cli.main(["audit", "prune", "--audit-path", str(self.audit), "--json"]), 0)
        prune.assert_called_once_with(
            skills_to_prune=None, audit_path=str(self.audit), dry_run=True, stale_after_days=None
        )

    def test_host_usage_ledger_saves_router_silent_skills(self):
        self.skill("hand-loaded")
        self.write_audit({"selected": "someone-else", "loaded": True})
        self.write_usage(**{"hand-loaded": 4})
        stats = audit_stats(audit_path=self.audit, vault_dir=self.vault)
        self.assertEqual(stats["usage_evidence"], "host_usage_ledger")
        self.assertIn("hand-loaded", stats["saved_by_usage"])
        self.assertNotIn("hand-loaded", stats["dead_skills"])
        self.assertIn("unused-skill", stats["dead_skills"])

    def test_automatic_prune_refuses_without_usage_evidence(self):
        self.write_audit({"selected": "someone-else", "loaded": True})
        result = prune_dead_skills(vault_dir=self.vault, archive_dir=self.archive,
                                   audit_path=self.audit, dry_run=False)
        self.assertTrue(result["refused"])
        self.assertEqual(result["reason"], "usage_evidence_missing")
        self.assertTrue((self.vault / "unused-skill").exists())

    def test_archive_collision_preserves_both_existing_and_source_data(self):
        self.write_audit({"selected": "someone-else", "loaded": True})
        self.write_usage(**{"someone-else": 1})
        dest = self.archive / "unused-skill"
        dest.mkdir(parents=True)
        (dest / "old.txt").write_text("keep archive", encoding="utf-8")
        result = prune_dead_skills(vault_dir=self.vault, archive_dir=self.archive,
                                   audit_path=self.audit, dry_run=False)
        self.assertEqual((dest / "old.txt").read_text(encoding="utf-8"), "keep archive")
        self.assertTrue((self.vault / "unused-skill" / "SKILL.md").exists())
        self.assertIn("archive_destination_exists", [x["reason"] for x in result["skipped"]])


class TestAgeDecay(unittest.TestCase):
    """Opt-in age decay: unused-for-N-days is a different claim than never-used."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.archive = self.root / "archive"
        self.audit = self.root / "audit.jsonl"
        self.usage = self.root / "usage.json"

    def tearDown(self):
        self.tmp.cleanup()

    def skill(self, name):
        path = self.vault / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")

    def usage_for(self, name, days_ago, count=3):
        stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        payload = {name: {"use_count": count, "last_used_at": stamp}}
        self.usage.write_text(json.dumps(payload), encoding="utf-8")

    def audit_for(self, name, days_ago):
        stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        self.audit.write_text(
            json.dumps({"schema": "skill-proof.audit.v1", "status": "selected",
                        "selected": name, "ts": stamp}) + "\n",
            encoding="utf-8",
        )

    def stats(self, **kw):
        return audit_stats(vault_dir=self.vault, audit_path=self.audit, usage_path=self.usage, **kw)

    def test_off_by_default(self):
        self.skill("old-skill")
        self.audit_for("someone-else", 1)
        self.usage_for("old-skill", 400)
        res = self.stats()
        self.assertIsNone(res["stale_by_age_count"])
        self.assertEqual(res["stale_by_age"], [])

    def test_flags_use_older_than_window(self):
        self.skill("old-skill")
        self.audit_for("someone-else", 1)
        self.usage_for("old-skill", 40)
        res = self.stats(stale_after_days=30)
        self.assertEqual(res["stale_by_age"], ["old-skill"])
        self.assertEqual(res["stale_by_age_count"], 1)
        self.assertIn("old-skill", res["stale_last_seen"])

    def test_keeps_recent_use(self):
        self.skill("fresh-skill")
        self.audit_for("someone-else", 1)
        self.usage_for("fresh-skill", 2)
        self.assertEqual(self.stats(stale_after_days=30)["stale_by_age"], [])

    def test_recent_router_selection_rescues_an_old_ledger_entry(self):
        self.skill("selected-recently")
        self.usage_for("selected-recently", 90)
        self.audit_for("selected-recently", 1)
        self.assertEqual(self.stats(stale_after_days=30)["stale_by_age"], [])

    def test_prune_targets_stale_skill_when_age_decay_requested(self):
        self.skill("old-skill")
        self.audit_for("someone-else", 1)
        self.usage_for("old-skill", 40)
        result = prune_dead_skills(
            vault_dir=self.vault, archive_dir=self.archive,
            audit_path=self.audit, usage_path=self.usage,
            dry_run=True, stale_after_days=30,
        )
        self.assertIn("old-skill", [item["skill"] for item in result["pruned"]])


if __name__ == "__main__":
    unittest.main()
