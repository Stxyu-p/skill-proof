"""Analyze the retained audit window and preview/archive unselected skills.

A missing skill from a finite log is only an unobserved candidate, not proof
that it is permanently unused; destructive archival is explicit and fail-closed.
"""
from __future__ import annotations

from collections import Counter
import json
import os
import pathlib
import shutil
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import _catalog, _compliance, vault


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp from a ledger or audit row; None when unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _last_selected_by_skill(records: list[dict[str, Any]]) -> dict[str, datetime]:
    """Newest router-selection timestamp per skill — selection is use, not silence."""
    newest: dict[str, datetime] = {}
    for record in records:
        name = record.get("selected")
        if not isinstance(name, str) or not name:
            continue
        ts = _parse_ts(record.get("ts"))
        if ts is None:
            continue
        current = newest.get(name)
        if current is None or ts > current:
            newest[name] = ts
    return newest


def _default_usage_file() -> pathlib.Path:
    override = os.environ.get("SKILL_PROOF_USAGE_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return _catalog.default_hermes_home() / "skills" / ".usage.json"


def read_host_usage(path: Optional[pathlib.Path | str] = None) -> dict[str, dict[str, Any]]:
    """Per-skill host usage ledger (Hermes ``skills/.usage.json``).

    Router selection is not usage: a skill loaded by hand every session never
    shows up as ``selected``, so treating "never selected" as "dead" archives
    live skills. A missing or unreadable ledger returns ``{}`` so callers can
    tell "no evidence" apart from "zero use".
    """
    usage_path = pathlib.Path(path).expanduser() if path else _default_usage_file()
    try:
        data = json.loads(usage_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    ledger: dict[str, dict[str, Any]] = {}
    for name, record in data.items():
        if not isinstance(name, str) or not name or not isinstance(record, dict):
            continue
        count = record.get("use_count")
        ledger[name] = {
            "use_count": count if isinstance(count, int) and not isinstance(count, bool) else 0,
            "last_used_at": record.get("last_used_at") or record.get("last_viewed_at") or "",
        }
    return ledger


def audit_stats(
    audit_path: Optional[pathlib.Path | str] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    usage_path: Optional[pathlib.Path | str] = None,
    stale_after_days: Optional[int] = None,
) -> dict[str, Any]:
    default_audit = _catalog.default_hermes_home() / "plugin-data" / "skill-proof" / "audit.jsonl"
    a_path = pathlib.Path(audit_path).expanduser() if audit_path else default_audit
    v_dir = (pathlib.Path(vault_dir).expanduser() if vault_dir else vault.get_vault_root()).resolve()

    records, corrupt = _compliance.read_audit_records(a_path)
    usable_statuses = {"selected", "no_match", "ambiguous", "blocked"}
    unusable_records = sum(1 for record in records if record.get("status") not in usable_statuses)
    records = [record for record in records if record.get("status") in usable_statuses]
    if not a_path.is_file():
        prune_block_reason = "audit_log_missing"
    elif corrupt:
        prune_block_reason = "audit_log_corrupt"
    elif unusable_records:
        prune_block_reason = "audit_log_has_unusable_records"
    elif not records:
        prune_block_reason = "audit_log_has_no_usable_records"
    else:
        prune_block_reason = None
    status_counts = Counter()
    skill_counts = Counter()

    for r in records:
        st = r.get("status")
        if st:
            status_counts[st] += 1
        used_names = set()
        selected = r.get("selected")
        if isinstance(selected, str) and selected:
            used_names.add(selected)
        override = r.get("override_loaded")
        if isinstance(override, str) and override:
            used_names.add(override)
        elif isinstance(override, (list, tuple, set)):
            used_names.update(name for name in override if isinstance(name, str) and name)
        for name in used_names:
            skill_counts[name] += 1

    total_turns = len(records)
    selected_turns = status_counts.get("selected", 0)
    selection_rate = (selected_turns / total_turns) if total_turns > 0 else 0.0

    # Vault skills
    vault_skills = [s["name"] for s in vault.list_vault_skills(v_dir)]
    active_in_vault = set(vault_skills)

    ledger = read_host_usage(usage_path) if prune_block_reason is None else {}
    ledger_folded = {name.casefold(): name for name in ledger}

    def host_use_count(skill_name: str) -> int:
        record = ledger.get(skill_name) or ledger.get(ledger_folded.get(skill_name.casefold(), ""), {})
        return int(record.get("use_count") or 0)

    router_silent: list[str] = []
    saved_by_usage: list[str] = []
    if prune_block_reason is None:
        router_silent = [s for s in vault_skills if s not in skill_counts]
        saved_by_usage = [s for s in router_silent if host_use_count(s) > 0]
        saved = set(saved_by_usage)
        dead_skills = [s for s in router_silent if s not in saved]
        used_skills_count = len(active_in_vault - set(dead_skills))
        dead_skills_count = len(dead_skills)
    else:
        dead_skills = []
        used_skills_count = None
        dead_skills_count = None

    stale_by_age: list[str] = []
    stale_last_seen: dict[str, str] = {}
    if stale_after_days is not None and stale_after_days >= 0 and ledger:
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(stale_after_days))
        selected_ts = _last_selected_by_skill(records)
        for skill_name in vault_skills:
            record = ledger.get(skill_name) or ledger.get(ledger_folded.get(skill_name.casefold(), ""), {})
            last = _parse_ts(record.get("last_used_at"))
            selected = selected_ts.get(skill_name)
            if selected is not None and (last is None or selected > last):
                last = selected
            if last is None or last >= cutoff:
                continue
            stale_by_age.append(skill_name)
            stale_last_seen[skill_name] = last.isoformat()

    return {
        "audit_path": str(a_path),
        "vault_dir": str(v_dir),
        "usage_file": str(pathlib.Path(usage_path).expanduser()) if usage_path else str(_default_usage_file()),
        "usage_evidence": "host_usage_ledger" if ledger else "unavailable",
        "usage_records": len(ledger),
        "saved_by_usage_count": len(saved_by_usage),
        "saved_by_usage": sorted(saved_by_usage),
        "router_silent_count": len(router_silent),
        "total_turns": total_turns,
        "first_record_ts": records[0].get("ts") if records else None,
        "last_record_ts": records[-1].get("ts") if records else None,
        "corrupt_records": corrupt,
        "unusable_records": unusable_records,
        "prune_safe": prune_block_reason is None,
        "prune_block_reason": prune_block_reason,
        "selection_rate": selection_rate,
        "status_counts": dict(status_counts),
        "top_skills": skill_counts.most_common(15),
        "vault_skills_count": len(vault_skills),
        "used_skills_count": used_skills_count,
        "dead_skills_count": dead_skills_count,
        "dead_skills": dead_skills,
        "stale_after_days": stale_after_days,
        "stale_by_age_count": len(stale_by_age) if stale_after_days is not None else None,
        "stale_by_age": sorted(stale_by_age),
        "stale_last_seen": stale_last_seen,
    }


def audit_misses(
    audit_path: Optional[pathlib.Path | str] = None,
    top_n: int = 15,
) -> dict[str, Any]:
    """Summarize router false negatives (override_loaded) and noisy nudges (skipped_nudge)."""
    default_audit = _catalog.default_hermes_home() / "plugin-data" / "skill-proof" / "audit.jsonl"
    a_path = pathlib.Path(audit_path).expanduser() if audit_path else default_audit
    records, corrupt = _compliance.read_audit_records(a_path)

    total_turns = len(records)
    selected_turns = 0
    compliant_turns = 0
    skipped_nudge_turns = 0
    override_turns = 0

    missed_counts: Counter[str] = Counter()
    missed_by_status: dict[str, Counter[str]] = {}
    wrong_selections: Counter[tuple[str, str]] = Counter()
    sel_per_skill: Counter[str] = Counter()
    skip_per_skill: Counter[str] = Counter()
    blocked_reasons: Counter[str] = Counter()

    for r in records:
        st = str(r.get("status") or "")
        sel = r.get("selected")
        ov = r.get("override_loaded")
        comp = r.get("compliance")

        if st == "selected":
            selected_turns += 1
            if isinstance(sel, str) and sel:
                sel_per_skill[sel] += 1
            if comp == "compliant":
                compliant_turns += 1
            elif comp == "skipped_nudge":
                skipped_nudge_turns += 1
                if isinstance(sel, str) and sel:
                    skip_per_skill[sel] += 1
        elif st == "blocked":
            reason = str(r.get("reason") or "unknown")
            blocked_reasons[reason] += 1

        if isinstance(ov, str) and ov:
            override_turns += 1
            missed_counts[ov] += 1
            missed_by_status.setdefault(ov, Counter())[st] += 1
            if st == "selected" and isinstance(sel, str) and sel and sel != ov:
                wrong_selections[(sel, ov)] += 1

    # Recall estimate: compliant router selections / (compliant + overrides where router did not deliver that skill)
    denom = compliant_turns + override_turns
    estimated_recall = (compliant_turns / denom) if denom > 0 else None

    missed_skills = [
        {
            "skill": name,
            "count": count,
            "by_status": dict(missed_by_status[name]),
        }
        for name, count in missed_counts.most_common(max(1, int(top_n)))
    ]
    wrong_list = [
        {"selected": s, "override_loaded": o, "count": c}
        for (s, o), c in wrong_selections.most_common(max(1, int(top_n)))
    ]
    noisy_skills = [
        {
            "skill": name,
            "selected": sel_per_skill[name],
            "skipped_nudge": count,
            "skip_rate": round(count / sel_per_skill[name], 3) if sel_per_skill[name] else 0.0,
        }
        for name, count in skip_per_skill.most_common(max(1, int(top_n)))
    ]

    return {
        "audit_path": str(a_path),
        "total_turns": total_turns,
        "corrupt_records": corrupt,
        "selected_turns": selected_turns,
        "compliant_turns": compliant_turns,
        "skipped_nudge_turns": skipped_nudge_turns,
        "override_turns": override_turns,
        "estimated_recall": round(estimated_recall, 4) if estimated_recall is not None else None,
        "missed_skills": missed_skills,
        "wrong_selections": wrong_list,
        "noisy_skills": noisy_skills,
        "blocked_reasons": dict(blocked_reasons),
    }


def prune_dead_skills(
    skills_to_prune: Optional[list[str]] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    archive_dir: Optional[pathlib.Path | str] = None,
    dry_run: bool = True,
    audit_path: Optional[pathlib.Path | str] = None,
    usage_path: Optional[pathlib.Path | str] = None,
    stale_after_days: Optional[int] = None,
) -> dict[str, Any]:
    v_dir = (pathlib.Path(vault_dir).expanduser() if vault_dir else vault.get_vault_root()).resolve()
    a_dir = (pathlib.Path(archive_dir).expanduser() if archive_dir else v_dir.parent / "archive").resolve()

    # Block archive path escapes: archive must sit OUTSIDE the vault but never inside a vault skill.
    try:
        if v_dir.is_relative_to(a_dir) or a_dir.is_relative_to(v_dir):
            raise ValueError(f"refusing unsafe archive dir overlapping vault: {a_dir}")
    except AttributeError:
        # Python 3.9 fallback: compare commonpath
        import os as _os
        try:
            if _os.path.commonpath([str(v_dir), str(a_dir)]) in (str(v_dir), str(a_dir)):
                raise ValueError(f"refusing unsafe archive dir overlapping vault: {a_dir}")
        except (OSError, ValueError):
            pass

    if skills_to_prune is None:
        stats = audit_stats(
            audit_path=audit_path, vault_dir=v_dir, usage_path=usage_path,
            stale_after_days=stale_after_days,
        )
        if not stats["prune_safe"]:
            return {
                "vault_dir": str(v_dir),
                "archive_dir": str(a_dir),
                "pruned_count": 0,
                "skipped_count": 0,
                "pruned": [],
                "skipped": [],
                "dry_run": True,
                "refused": True,
                "reason": stats["prune_block_reason"],
            }
        # Router silence alone is not evidence of disuse; without the host usage
        # ledger the candidate list is unverified, so automatic pruning stops here.
        if stats["usage_evidence"] != "host_usage_ledger":
            return {
                "vault_dir": str(v_dir),
                "archive_dir": str(a_dir),
                "pruned_count": 0,
                "skipped_count": 0,
                "pruned": [],
                "skipped": [],
                "dry_run": True,
                "refused": True,
                "reason": "usage_evidence_missing",
            }
        target_skills = list(dict.fromkeys(
            list(stats["dead_skills"]) + list(stats.get("stale_by_age") or [])
        ))
    else:
        target_skills = list(skills_to_prune)

    pruned = []
    skipped = []

    for name in target_skills:
        safe = vault._safe_skill_name(name)
        if safe is None:
            skipped.append({"skill": name, "reason": "invalid_skill_name"})
            continue
        src = v_dir / safe
        if not src.exists():
            skipped.append({"skill": safe, "reason": "not_found"})
            continue
        # Don't prune immutable SOPs
        if vault.is_skill_immutable(src):
            skipped.append({"skill": safe, "reason": "immutable_sop_locked"})
            continue

        dest = a_dir / safe
        if dest.exists():
            skipped.append({"skill": safe, "reason": "archive_destination_exists"})
            continue
        if not dry_run:
            a_dir.mkdir(parents=True, exist_ok=True)
            try:
                if vault._is_reparse(src):
                    src.rmdir()
                else:
                    shutil.move(str(src), str(dest))
                pruned.append({"skill": safe, "destination": str(dest)})
            except Exception as exc:
                skipped.append({"skill": safe, "reason": str(exc)})
        else:
            pruned.append({"skill": safe, "destination": str(dest), "dry_run": True})

    return {
        "vault_dir": str(v_dir),
        "archive_dir": str(a_dir),
        "pruned_count": len(pruned),
        "skipped_count": len(skipped),
        "pruned": pruned,
        "skipped": skipped,
        "dry_run": dry_run,
    }
