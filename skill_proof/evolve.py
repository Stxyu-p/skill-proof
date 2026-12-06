"""Offline, deterministic governed skill evolution for Skill Proof.

Separates deterministic governance (signal collection, schema/link validation,
single-writer canonical vault writes, churn limits, ledgering, and junction-safe
atomic rollback) from semantic synthesis (performed by the host agent or an
opt-in runner).  Zero LLM or external network dependencies.
"""

from __future__ import annotations

from collections import Counter
import datetime
import difflib
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import tempfile
import uuid
from typing import Any, Optional

from . import _catalog, _compliance, crystallize as _cryst, eval_suite as _eval, prune as _prune, vault as _vault

LEDGER_SCHEMA = "skill-proof.ledger.v1"
DEFAULT_MAX_LINES = 500
DEFAULT_MAX_PATCHES_PER_24H = 5

_REF_LINK_RE = re.compile(r"`(references/[^`\s]+)`")
_CORRUPT_PIPE_RE = re.compile(r"^\|\s*\|\s*[^|\n]+\|\s*`references/", re.MULTILINE)
_FM_KEY_RE = re.compile(r"^([a-zA-Z0-9_-]+)\s*:\s*(.*)$")


def default_state_dir() -> pathlib.Path:
    override = os.environ.get("SKILL_PROOF_STATE_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser().resolve()
    return (pathlib.Path.home() / ".skill-proof").resolve()


def default_ledger_path(state_dir: Optional[pathlib.Path | str] = None) -> pathlib.Path:
    base = pathlib.Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    return base / "vault_ledger.jsonl"


def _snapshots_dir(state_dir: Optional[pathlib.Path | str] = None) -> pathlib.Path:
    base = pathlib.Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    return base / "snapshots"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _parse_frontmatter(text: str) -> tuple[Optional[dict[str, str]], list[str]]:
    """Parse top YAML frontmatter strictly; return (fields_or_None, errors)."""
    errors: list[str] = []
    if not text or not text.strip():
        return None, ["content is empty"]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, ["missing opening YAML frontmatter delimiter '---' on line 1"]
    fm_end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            fm_end = idx
            break
    if fm_end is None:
        return None, ["unclosed YAML frontmatter (missing closing '---')"]

    after_fm = "\n".join(lines[fm_end + 1 :]).lstrip()
    if after_fm.startswith("---\n") or after_fm.startswith("---\r\n") or after_fm == "---":
        errors.append("duplicate YAML frontmatter block detected after closing '---'")

    fm_lines = lines[1:fm_end]
    fields: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        raw = fm_lines[i]
        if raw and not raw[0].isspace():
            m = _FM_KEY_RE.match(raw)
            if m:
                key = m.group(1).strip()
                val = m.group(2).strip()
                if val in (">-", ">", "|", "|-"):
                    folded: list[str] = []
                    i += 1
                    while i < len(fm_lines) and (not fm_lines[i].strip() or fm_lines[i][0].isspace()):
                        if fm_lines[i].strip():
                            folded.append(fm_lines[i].strip())
                        i += 1
                    fields[key] = " ".join(folded).strip()
                    continue
                fields[key] = val.strip('"').strip("'").strip()
        i += 1
    return fields, errors


def validate_skill_content(
    content: str,
    *,
    skill_dir: Optional[pathlib.Path] = None,
    rel_path: str = "SKILL.md",
    max_lines: int = DEFAULT_MAX_LINES,
    enforce_hermes_desc_limit: bool = False,
) -> list[str]:
    """Deterministic quality gate for SKILL.md and reference files.

    Returns a list of hard violation messages; an empty list means valid.
    """
    violations: list[str] = []
    if not isinstance(content, str) or not content.strip():
        return ["content must be non-empty text"]

    stub_hits = _catalog.find_stub_markers(content)
    if stub_hits:
        violations.append(f"contains compressed Trimtok stub marker: {stub_hits[0]}")

    is_skill_md = pathlib.PurePosixPath(rel_path.replace("\\", "/")).name == "SKILL.md"
    if is_skill_md:
        fields, fm_errors = _parse_frontmatter(content)
        violations.extend(fm_errors)
        if fields is not None:
            name = fields.get("name", "").strip()
            desc = fields.get("description", "").strip()
            if not name:
                violations.append("frontmatter requires non-empty 'name'")
            if not desc:
                violations.append("frontmatter requires non-empty 'description'")
            elif enforce_hermes_desc_limit and len(desc) > 60:
                violations.append(f"description length {len(desc)} exceeds 60-char Hermes index limit")

        if "## Sub-skills (load on demand)" in content:
            violations.append("contains legacy auto-appended '## Sub-skills (load on demand)' table")
        if "(no description)" in content or "| >- |" in content or _CORRUPT_PIPE_RE.search(content):
            violations.append("contains corrupted routing table cell ('(no description)', '| >- |', or broken pipe)")

        line_count = len(content.splitlines())
        if max_lines > 0 and line_count > max_lines:
            violations.append(f"SKILL.md line count ({line_count}) exceeds bloat guard ({max_lines} lines)")

        if skill_dir is not None:
            for rel in _REF_LINK_RE.findall(content):
                if "<" in rel or ">" in rel:
                    continue
                rel_posix = pathlib.PurePosixPath(rel.replace("\\", "/"))
                if rel_posix.is_absolute() or ".." in rel_posix.parts:
                    violations.append(f"reference link escapes skill directory: {rel}")
                    continue
                target = skill_dir / rel
                if not target.exists():
                    violations.append(f"broken reference link: {rel}")

    return violations


def _resolve_vault_target(
    skill_name: str,
    rel_path: str = "SKILL.md",
    vault_dir: Optional[pathlib.Path | str] = None,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, str]:
    slug = _cryst._slugify_skill_name(skill_name)
    if not slug or slug == "unnamed-skill":
        raise ValueError(f"invalid skill name: {skill_name!r}")
    v_root = (pathlib.Path(vault_dir).expanduser() if vault_dir else _vault.get_vault_root()).resolve()
    skill_dir = (v_root / slug).resolve()
    try:
        skill_dir.relative_to(v_root)
    except ValueError as exc:
        raise ValueError(f"skill path escapes vault root: {skill_name!r}") from exc

    norm_rel = str(rel_path or "SKILL.md").replace("\\", "/").strip().lstrip("/")
    if not norm_rel or ".." in pathlib.PurePosixPath(norm_rel).parts:
        raise ValueError(f"invalid relative path: {rel_path!r}")
    target = (skill_dir / norm_rel).resolve()
    try:
        target.relative_to(skill_dir)
    except ValueError as exc:
        raise ValueError(f"target path escapes skill directory: {rel_path!r}") from exc
    return v_root, skill_dir, target, slug


def _atomic_write_in_place(target: pathlib.Path, content: str) -> None:
    """Write via same-directory temp file + os.replace so parent junctions stay intact."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[pathlib.Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=target.name + ".",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = pathlib.Path(fh.name)
            fh.write(content)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def read_ledger(
    *,
    state_dir: Optional[pathlib.Path | str] = None,
    skill: Optional[str] = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    ledger_path = default_ledger_path(state_dir)
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if skill and obj.get("skill") != skill:
            continue
        entries.append(obj)
    if limit > 0:
        return entries[-limit:]
    return entries


def _recent_patch_count(
    skill: str,
    *,
    state_dir: Optional[pathlib.Path | str] = None,
    window_hours: int = 24,
) -> int:
    entries = read_ledger(state_dir=state_dir, skill=skill, limit=0)
    if not entries:
        return 0
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=window_hours)
    count = 0
    for row in entries:
        if row.get("action") not in ("patch", "write", "create"):
            continue
        ts_raw = str(row.get("ts") or "")
        try:
            ts = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts >= cutoff:
            count += 1
    return count


def _append_ledger(entry: dict[str, Any], *, state_dir: Optional[pathlib.Path | str] = None) -> pathlib.Path:
    ledger_path = default_ledger_path(state_dir)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    return ledger_path


def _diff_stats(before: str, after: str) -> dict[str, Any]:
    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="before",
            tofile="after",
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
    return {
        "added": added,
        "removed": removed,
        "preview": "\n".join(diff_lines[:40]),
    }


def apply_patch(
    skill_name: str,
    *,
    reason: str,
    content: Optional[str] = None,
    target: Optional[str] = None,
    replacement: Optional[str] = None,
    replace_all: bool = False,
    rel_path: str = "SKILL.md",
    actor: str = "host-agent",
    evidence: Optional[list[str]] = None,
    verification_cmd: str = "",
    vault_dir: Optional[pathlib.Path | str] = None,
    state_dir: Optional[pathlib.Path | str] = None,
    max_lines: int = DEFAULT_MAX_LINES,
    max_patches_per_24h: int = DEFAULT_MAX_PATCHES_PER_24H,
    enforce_hermes_desc_limit: bool = False,
    eval_suite_path: Optional[pathlib.Path | str] = None,
    block_on_regression: bool = True,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Single-writer governed patch/write gate for the Canonical Skill Vault.

    Validates content before writing, enforces immutability & churn limits,
    saves a pre-write snapshot, updates the file atomically in place (preserving
    all Windows NTFS junctions pointing at the skill), and records a ledger entry.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string explaining why the skill is evolving")

    has_content = content is not None
    has_replace = target is not None and replacement is not None
    if has_content == has_replace:
        raise ValueError("specify exactly one of 'content' (full write) or 'target'+'replacement' (surgical patch)")

    v_root, skill_dir, target_file, slug = _resolve_vault_target(skill_name, rel_path=rel_path, vault_dir=vault_dir)

    if skill_dir.exists() and _vault.is_skill_immutable(skill_dir):
        raise PermissionError(f"Skill '{slug}' at '{skill_dir}' is immutable (governance: locked)")

    existed = target_file.is_file()
    before_text = target_file.read_text(encoding="utf-8", errors="replace") if existed else ""

    if has_replace:
        if not existed:
            raise ValueError(f"cannot apply surgical replacement: file does not exist ({target_file})")
        if not target:
            raise ValueError("target text for surgical replacement must be non-empty")
        hits = before_text.count(target)
        if hits == 0:
            raise ValueError(f"target text not found in {slug}/{rel_path}")
        if hits > 1 and not replace_all:
            raise ValueError(
                f"target text matched {hits} times in {slug}/{rel_path}; pass replace_all=True or include more context"
            )
        after_text = before_text.replace(target, replacement) if replace_all else before_text.replace(target, replacement, 1)
        action = "patch"
    else:
        after_text = str(content)
        action = "write" if existed else "create"

    if existed and after_text == before_text:
        return {
            "ok": True,
            "changed": False,
            "dry_run": dry_run,
            "skill": slug,
            "rel_path": rel_path,
            "target_file": str(target_file),
            "message": "no-op: resulting content is identical to existing file",
        }

    # Churn guard (anti-over-patching)
    recent_patches = _recent_patch_count(slug, state_dir=state_dir)
    if not force and max_patches_per_24h > 0 and recent_patches >= max_patches_per_24h:
        raise ValueError(
            f"churn guard blocked write to '{slug}': {recent_patches} patches in last 24h "
            f"(limit {max_patches_per_24h}); pass force=True to override"
        )

    # Quality gate
    violations = validate_skill_content(
        after_text,
        skill_dir=skill_dir if skill_dir.exists() else None,
        rel_path=rel_path,
        max_lines=max_lines,
        enforce_hermes_desc_limit=enforce_hermes_desc_limit,
    )
    if violations:
        return {
            "ok": False,
            "changed": False,
            "dry_run": dry_run,
            "skill": slug,
            "rel_path": rel_path,
            "target_file": str(target_file),
            "violations": violations,
        }

    stats = _diff_stats(before_text, after_text)
    before_sha = _sha256_text(before_text) if existed else None
    after_sha = _sha256_text(after_text)
    entry_id = uuid.uuid4().hex[:12]
    ts = _utc_now()
    proof = _cryst.SkillProof.create(
        slug,
        verification_cmd=verification_cmd,
        exit_code=None,
        timestamp=ts,
        executed=False,
    )

    if dry_run:
        return {
            "ok": True,
            "changed": True,
            "dry_run": True,
            "action": action,
            "skill": slug,
            "rel_path": rel_path,
            "target_file": str(target_file),
            "before_sha256": before_sha,
            "after_sha256": after_sha,
            "diff": stats,
            "violations": [],
        }

    snap_path: Optional[pathlib.Path] = None
    if existed:
        s_dir = _snapshots_dir(state_dir)
        s_dir.mkdir(parents=True, exist_ok=True)
        snap_path = s_dir / f"{entry_id}.bak"
        snap_path.write_text(before_text, encoding="utf-8", newline="\n")

    eval_before = None
    eval_path = pathlib.Path(eval_suite_path).expanduser() if eval_suite_path else None
    if eval_path is not None and eval_path.is_file():
        eval_before = _eval.run_eval_suite(eval_path, vault_dir=v_root)

    _atomic_write_in_place(target_file, after_text)

    eval_diff = None
    if eval_before is not None and eval_path is not None:
        eval_after = _eval.run_eval_suite(eval_path, vault_dir=v_root)
        eval_diff = _eval.compare_eval(eval_before, eval_after)
        if block_on_regression and eval_diff["regressed"]:
            if existed:
                _atomic_write_in_place(target_file, before_text)
            elif target_file.is_file():
                target_file.unlink()
            return {
                "ok": False,
                "changed": False,
                "dry_run": False,
                "rolled_back_on_regression": True,
                "skill": slug,
                "rel_path": rel_path.replace("\\", "/"),
                "target_file": str(target_file),
                "eval_diff": eval_diff,
                "violations": [
                    f"routing regression on {len(eval_diff['regressions'])} golden case(s): "
                    + ", ".join(r["id"] for r in eval_diff["regressions"][:5])
                ],
            }

    ledger_entry = {
        "schema": LEDGER_SCHEMA,
        "id": entry_id,
        "ts": ts,
        "action": action,
        "actor": str(actor or "host-agent"),
        "skill": slug,
        "rel_path": rel_path.replace("\\", "/"),
        "vault_root": str(v_root),
        "target_file": str(target_file),
        "existed": existed,
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "snapshot_file": str(snap_path) if snap_path else None,
        "added_lines": stats["added"],
        "removed_lines": stats["removed"],
        "reason": reason.strip(),
        "evidence": [str(x).strip() for x in (evidence or []) if str(x).strip()],
        "verification_cmd": verification_cmd,
        "proof_hash": proof.proof_hash,
        **({"eval_diff": {k: eval_diff[k] for k in ("before_accuracy", "after_accuracy", "accuracy_delta", "regressed")}} if eval_diff else {}),
    }
    ledger_path = _append_ledger(ledger_entry, state_dir=state_dir)

    return {
        "ok": True,
        "changed": True,
        "dry_run": False,
        "entry_id": entry_id,
        "action": action,
        "skill": slug,
        "rel_path": ledger_entry["rel_path"],
        "target_file": str(target_file),
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "proof_hash": proof.proof_hash,
        "snapshot_file": str(snap_path) if snap_path else None,
        "ledger_path": str(ledger_path),
        "diff": stats,
        **({"eval_diff": eval_diff} if eval_diff else {}),
        "violations": [],
    }


def rollback_patch(
    *,
    entry_id: Optional[str] = None,
    skill: Optional[str] = None,
    actor: str = "host-agent",
    state_dir: Optional[pathlib.Path | str] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Junction-safe atomic rollback of a ledgered Vault evolution entry."""
    if not entry_id and not skill:
        raise ValueError("provide either 'entry_id' or 'skill' to roll back")

    entries = read_ledger(state_dir=state_dir, skill=skill if not entry_id else None, limit=0)
    target_entry: Optional[dict[str, Any]] = None
    if entry_id:
        for row in reversed(entries):
            if row.get("id") == entry_id:
                target_entry = row
                break
    else:
        for row in reversed(entries):
            if row.get("action") in ("patch", "write", "create"):
                target_entry = row
                break

    if target_entry is None:
        raise ValueError(f"ledger entry not found (entry_id={entry_id!r}, skill={skill!r})")

    slug = str(target_entry["skill"])
    rel_path = str(target_entry.get("rel_path") or "SKILL.md")
    effective_vault = vault_dir or target_entry.get("vault_root")
    v_root, skill_dir, target_file, _ = _resolve_vault_target(slug, rel_path=rel_path, vault_dir=effective_vault)

    if skill_dir.exists() and _vault.is_skill_immutable(skill_dir):
        raise PermissionError(f"Skill '{slug}' at '{skill_dir}' is immutable (governance: locked)")

    current_text = target_file.read_text(encoding="utf-8", errors="replace") if target_file.is_file() else ""
    current_sha = _sha256_text(current_text) if target_file.is_file() else None

    existed_before = bool(target_entry.get("existed", True))
    snap_raw = target_entry.get("snapshot_file")

    if not existed_before:
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "action": "rollback_delete",
                "rolled_back_id": target_entry["id"],
                "skill": slug,
                "target_file": str(target_file),
            }
        if target_file.is_file():
            target_file.unlink()
        rb_id = uuid.uuid4().hex[:12]
        _append_ledger(
            {
                "schema": LEDGER_SCHEMA,
                "id": rb_id,
                "ts": _utc_now(),
                "action": "rollback",
                "actor": actor,
                "skill": slug,
                "rel_path": rel_path,
                "vault_root": str(v_root),
                "target_file": str(target_file),
                "rolled_back_id": target_entry["id"],
                "before_sha256": current_sha,
                "after_sha256": None,
                "reason": f"rollback create {target_entry['id']}",
            },
            state_dir=state_dir,
        )
        return {
            "ok": True,
            "dry_run": False,
            "entry_id": rb_id,
            "action": "rollback_delete",
            "rolled_back_id": target_entry["id"],
            "skill": slug,
            "target_file": str(target_file),
        }

    if not snap_raw or not pathlib.Path(snap_raw).is_file():
        raise ValueError(f"snapshot file missing for entry {target_entry['id']}: {snap_raw}")

    restore_text = pathlib.Path(snap_raw).read_text(encoding="utf-8", errors="replace")
    restore_sha = _sha256_text(restore_text)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "rollback",
            "rolled_back_id": target_entry["id"],
            "skill": slug,
            "rel_path": rel_path,
            "target_file": str(target_file),
            "before_sha256": current_sha,
            "after_sha256": restore_sha,
        }

    _atomic_write_in_place(target_file, restore_text)
    rb_id = uuid.uuid4().hex[:12]
    _append_ledger(
        {
            "schema": LEDGER_SCHEMA,
            "id": rb_id,
            "ts": _utc_now(),
            "action": "rollback",
            "actor": actor,
            "skill": slug,
            "rel_path": rel_path,
            "vault_root": str(v_root),
            "target_file": str(target_file),
            "rolled_back_id": target_entry["id"],
            "before_sha256": current_sha,
            "after_sha256": restore_sha,
            "reason": f"rollback {target_entry['id']}",
        },
        state_dir=state_dir,
    )
    return {
        "ok": True,
        "dry_run": False,
        "entry_id": rb_id,
        "action": "rollback",
        "rolled_back_id": target_entry["id"],
        "skill": slug,
        "rel_path": rel_path,
        "target_file": str(target_file),
        "before_sha256": current_sha,
        "after_sha256": restore_sha,
    }


def _scan_vault_hygiene(vault_dir: pathlib.Path, max_lines: int = DEFAULT_MAX_LINES) -> list[dict[str, Any]]:
    tickets: list[dict[str, Any]] = []
    if not vault_dir.is_dir():
        return tickets
    for entry in sorted(vault_dir.iterdir()):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        violations = validate_skill_content(text, skill_dir=entry, rel_path="SKILL.md", max_lines=max_lines)
        # Exclude pure line-count warnings from high-priority defects unless severe
        if violations:
            tickets.append(
                {
                    "kind": "hygiene_violation",
                    "priority": "high",
                    "skill": entry.name,
                    "reason": "; ".join(violations[:3]),
                    "evidence": [str(skill_md)],
                    "suggested_action": "Fix frontmatter, broken links, or corrupted table via skill_apply_patch.",
                }
            )
    return tickets


def _read_memcore_lessons(memcore_db: pathlib.Path, limit: int = 10) -> list[dict[str, Any]]:
    """Read-only lookup of accepted durable MemCore lessons/decisions as evolution signals."""
    if not memcore_db.is_file():
        return []
    uri = f"file:{memcore_db.as_posix()}?mode=ro"
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "memory" not in tables:
            return []
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memory)").fetchall()}
        if not {"id", "lifecycle"}.issubset(cols):
            return []
        text_col = "content" if "content" in cols else ("proposition" if "proposition" in cols else None)
        if not text_col:
            return []
        where_parts = ["lifecycle = 'accepted'"]
        if "memory_type" in cols:
            where_parts.append("memory_type IN ('lesson', 'decision', 'preference')")
        order_col = "updated_at" if "updated_at" in cols else ("created_at" if "created_at" in cols else "rowid")
        when_col = "when_to_use" if "when_to_use" in cols else "'' AS when_to_use"
        query = (
            f"SELECT id, {text_col} AS body, {when_col} FROM memory "
            f"WHERE {' AND '.join(where_parts)} ORDER BY {order_col} DESC LIMIT ?"
        )
        rows = conn.execute(query, (limit,)).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            body = str(row["body"] or "").strip()
            if not body:
                continue
            out.append(
                {
                    "kind": "memcore_lesson",
                    "priority": "medium",
                    "skill": None,
                    "reason": body[:220] + ("..." if len(body) > 220 else ""),
                    "evidence": [f"memcore:{row['id']}"],
                    "when_to_use": str(row["when_to_use"] or ""),
                    "suggested_action": (
                        "Check if this durable MemCore lesson belongs in an existing skill's pitfalls/invariants "
                        "(patch via skill_apply_patch) or warrants a new crystallized skill."
                    ),
                }
            )
        return out
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def _scan_tool_failure_outcomes(
    audit_path: Optional[pathlib.Path | str] = None,
    min_fail_turns: int = 2,
) -> list[dict[str, Any]]:
    """Surface skills whose loaded executions repeatedly ended in failed tool runs."""
    default_audit = _catalog.default_hermes_home() / "plugin-data" / "skill-proof" / "audit.jsonl"
    a_path = pathlib.Path(audit_path).expanduser() if audit_path else default_audit
    records, _ = _compliance.read_audit_records(a_path)
    fail_turns: Counter[str] = Counter()
    failed_tools: dict[str, Counter[str]] = {}
    for row in records:
        selected = row.get("selected")
        if not isinstance(selected, str) or not selected:
            continue
        tools_blob = row.get("tools") if isinstance(row.get("tools"), dict) else {}
        outcomes = tools_blob.get("tool_outcomes") if isinstance(tools_blob.get("tool_outcomes"), list) else []
        bad = [
            str(o.get("tool") or "unknown")
            for o in outcomes
            if isinstance(o, dict) and str(o.get("status") or "").lower() in ("failed", "error")
        ]
        if bad or row.get("outcome_failed") is True or row.get("compliance") == "non_compliant":
            fail_turns[selected] += 1
            bucket = failed_tools.setdefault(selected, Counter())
            for t in bad:
                bucket[t] += 1
    tickets: list[dict[str, Any]] = []
    for skill_name, cnt in fail_turns.most_common():
        if cnt < min_fail_turns:
            continue
        top_tools = ", ".join(f"{t}({n}x)" for t, n in failed_tools.get(skill_name, Counter()).most_common(3))
        detail = f" (failing tools: {top_tools})" if top_tools else ""
        tickets.append(
            {
                "kind": "skill_execution_failure",
                "priority": "high",
                "skill": skill_name,
                "reason": f"Loaded skill had {cnt} turn(s) with failed tool execution or non-compliance{detail}",
                "evidence": [f"audit:{a_path}"],
                "suggested_action": (
                    "Inspect failing command/pitfall steps in this skill and harden procedures via skill_apply_patch."
                ),
            }
        )
    return tickets


def evolve_queue(
    *,
    audit_path: Optional[pathlib.Path | str] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    candidates_path: Optional[pathlib.Path | str] = None,
    include_memcore: bool = False,
    memcore_db: Optional[pathlib.Path | str] = None,
    limit: int = 20,
    min_miss_count: int = 2,
    min_skip_count: int = 3,
    max_lines: int = DEFAULT_MAX_LINES,
) -> dict[str, Any]:
    """Build a prioritized, evidence-backed evolution queue offline (zero LLM).

    Intended to be consumed by a Host Agent (Antigravity, Claude Code, Codex,
    Hermes) or an opt-in runner that drafts surgical diffs and submits them to
    `apply_patch`.
    """
    v_dir = (pathlib.Path(vault_dir).expanduser() if vault_dir else _vault.get_vault_root()).resolve()
    tickets: list[dict[str, Any]] = []

    # 1. Vault hygiene violations
    tickets.extend(_scan_vault_hygiene(v_dir, max_lines=max_lines))

    # 1b. Outcome-driven tool execution failures after skill load
    tickets.extend(_scan_tool_failure_outcomes(audit_path=audit_path))

    # 2. Audit misses & noisy nudges
    misses = _prune.audit_misses(audit_path=audit_path, top_n=15)
    for item in misses.get("missed_skills") or []:
        cnt = int(item.get("count") or 0)
        if cnt >= min_miss_count:
            tickets.append(
                {
                    "kind": "router_miss",
                    "priority": "high" if cnt >= 4 else "medium",
                    "skill": item.get("skill"),
                    "reason": f"Manually override-loaded {cnt}x without being selected by router",
                    "evidence": [f"audit:{misses['audit_path']}", f"statuses={item.get('by_status')}"],
                    "suggested_action": "Sharpen frontmatter description/trigger keywords via skill_apply_patch.",
                }
            )
    for item in misses.get("noisy_skills") or []:
        skips = int(item.get("skipped_nudge") or 0)
        rate = float(item.get("skip_rate") or 0.0)
        if skips >= min_skip_count and rate >= 0.5:
            tickets.append(
                {
                    "kind": "noisy_nudge",
                    "priority": "medium",
                    "skill": item.get("skill"),
                    "reason": f"Selected {item.get('selected')}x but skipped {skips}x ({round(rate * 100)}% skip rate)",
                    "evidence": [f"audit:{misses['audit_path']}"],
                    "suggested_action": "Narrow overly broad trigger words in frontmatter description via skill_apply_patch.",
                }
            )
    for item in misses.get("wrong_selections") or []:
        cnt = int(item.get("count") or 0)
        loaded_name = item.get("override_loaded") or item.get("loaded")
        if cnt >= min_miss_count:
            tickets.append(
                {
                    "kind": "wrong_selection",
                    "priority": "high",
                    "skill": item.get("selected"),
                    "reason": f"Selected instead of '{loaded_name}' {cnt}x",
                    "evidence": [f"audit:{misses['audit_path']}"],
                    "suggested_action": (
                        f"Disambiguate triggers between '{item.get('selected')}' and '{loaded_name}' "
                        "via skill_apply_patch."
                    ),
                }
            )

    # 3. External candidate JSONL (e.g. memcore graduate output)
    if candidates_path:
        for cand in _cryst.load_candidates_jsonl(candidates_path):
            tickets.append(
                {
                    "kind": "graduation_candidate",
                    "priority": "high",
                    "skill": cand["name"],
                    "reason": cand["description"],
                    "evidence": cand.get("evidence") or [f"candidates:{candidates_path}"],
                    "suggested_action": "Merge into an existing skill via skill_apply_patch or crystallize as a new skill.",
                }
            )

    # 4. Optional read-only MemCore accepted lessons
    if include_memcore:
        db = pathlib.Path(memcore_db).expanduser() if memcore_db else (pathlib.Path.home() / ".memcore" / "memory.db")
        tickets.extend(_read_memcore_lessons(db, limit=10))

    rank = {"high": 0, "medium": 1, "low": 2}
    tickets.sort(key=lambda t: (rank.get(str(t.get("priority")), 9), str(t.get("kind") or ""), str(t.get("skill") or "")))
    if limit > 0:
        tickets = tickets[:limit]

    return {
        "vault_dir": str(v_dir),
        "audit_path": misses.get("audit_path"),
        "audit_turns": misses.get("total_turns", 0),
        "ticket_count": len(tickets),
        "tickets": tickets,
    }


def evolve_digest(
    *,
    audit_path: Optional[pathlib.Path | str] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    state_dir: Optional[pathlib.Path | str] = None,
    eval_suite_path: Optional[pathlib.Path | str] = None,
    include_memcore: bool = True,
    memcore_db: Optional[pathlib.Path | str] = None,
    top_tickets: int = 8,
) -> dict[str, Any]:
    """Build a compact weekly-ready evolution digest (JSON + Markdown)."""
    v_dir = (pathlib.Path(vault_dir).expanduser() if vault_dir else _vault.get_vault_root()).resolve()
    stats = _prune.audit_stats(audit_path=audit_path, vault_dir=v_dir)
    misses = _prune.audit_misses(audit_path=audit_path, top_n=10)
    queue = evolve_queue(
        audit_path=audit_path,
        vault_dir=v_dir,
        include_memcore=include_memcore,
        memcore_db=memcore_db,
        limit=top_tickets,
    )
    ledger_recent = read_ledger(state_dir=state_dir, limit=10)

    suite_file = (
        pathlib.Path(eval_suite_path).expanduser()
        if eval_suite_path
        else _eval.default_suite_path(state_dir=state_dir)
    )
    eval_summary = None
    if suite_file.is_file():
        full_eval = _eval.run_eval_suite(suite_file, vault_dir=v_dir)
        eval_summary = {
            "suite": str(suite_file),
            "passed": full_eval["passed"],
            "total": full_eval["total"],
            "accuracy": full_eval["accuracy"],
            "recall": full_eval["recall"],
            "abstain_accuracy": full_eval["abstain_accuracy"],
            "reference_accuracy": full_eval["reference_accuracy"],
            "elapsed_ms": full_eval["elapsed_ms"],
            "failures": full_eval["failures"][:5],
        }

    recall_val = misses.get("estimated_recall")
    recall_str = f"{recall_val:.1%}" if isinstance(recall_val, (int, float)) else "n/a"
    md_lines = [
        f"# Skill Proof Evolution Digest ({_utc_now()})",
        "",
        f"- **Vault:** `{v_dir}` ({stats['vault_skills_count']} skills)",
        f"- **Telemetry:** {stats['total_turns']} turns | selection {stats['selection_rate']:.1%} | estimated recall {recall_str}",
        f"- **Recent Ledger Entries:** {len(ledger_recent)}",
    ]
    if eval_summary is not None:
        md_lines.append(
            f"- **Golden Eval Suite:** {eval_summary['passed']}/{eval_summary['total']} "
            f"(acc {eval_summary['accuracy']:.1%}, recall {eval_summary['recall']:.1%}, "
            f"abstain {eval_summary['abstain_accuracy']:.1%}, deep-ref {eval_summary['reference_accuracy']:.1%}, "
            f"{eval_summary['elapsed_ms']}ms)"
        )
    md_lines.extend(["", f"## Top Evolution Tickets ({queue['ticket_count']})"])
    if not queue["tickets"]:
        md_lines.append("- None — vault and routing signals are clean.")
    else:
        for t in queue["tickets"]:
            sk = t.get("skill") or "<unassigned>"
            md_lines.append(f"- **[{t['priority'].upper()}] `{t['kind']}` · `{sk}`** — {t['reason']}")

    return {
        "ts": _utc_now(),
        "vault_dir": str(v_dir),
        "audit_turns": stats["total_turns"],
        "selection_rate": stats["selection_rate"],
        "estimated_recall": recall_val,
        "golden_eval": eval_summary,
        "recent_ledger_count": len(ledger_recent),
        "queue": queue,
        "markdown": "\n".join(md_lines) + "\n",
    }
