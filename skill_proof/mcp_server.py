#!/usr/bin/env python3
"""Minimal stdio MCP server exposing Skill Proof to any MCP-capable agent host.

Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout.  Tools:

  skill_roots  — detected skill roots for common agent ecosystems
  skill_scan   — catalog summary, diagnostics, and canonical root suggestions
  skill_select — deterministic selection for a query (offline, stdlib only)

Register it in Claude Code, Codex, Antigravity, Cursor, or any MCP client with
a command like:  python /path/to/skill-proof/mcp_server.py
"""

from __future__ import annotations

from collections import Counter
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
from . import _catalog, core, doctor, eval_suite, evolve, vault

SERVER_INFO = {"name": "skill-proof", "version": core.__version__}
FALLBACK_PROTOCOL = "2024-11-05"
SERVER_INSTRUCTIONS = (
    "Skill Proof — Deterministic Skill Router, Cryptographic Provenance & Global Skill Vault.\n\n"
    "## Mandatory Agent Habit (When to Use Skill Proof)\n"
    "1. **Route Before Acting (`skill_select`):** Before starting a specialized engineering, research, design, or domain workflow, "
    "call `skill_select` with `query` set to the user's intent (pass `include_content: true` to inline the winning `SKILL.md` in one round-trip).\n"
    "2. **Read or Search When Needed (`skill_read` / `skill_search`):** Call `skill_read` with the selected skill `name` to load its full instructions, "
    "or `skill_search` to discover top-K matching skills across the Global Skill Vault (`~/.agents/skills`).\n"
    "3. **Governed Self-Improvement (`skill_evolve_queue` / `skill_apply_patch` / `skill_rollback`):** Inspect offline evolution signals "
    "(router misses, hygiene defects, MemCore lessons) and apply validated, ledgered, junction-safe patches directly into the Canonical Vault."
)

_ENGINE_CACHE: dict[tuple, core.SkillProofEngine] = {}
_TURN_SEQ = 0

_ROOTS_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Skill root directories; defaults to detected agent roots",
}

TOOLS = [
    {
        "name": "skill_roots",
        "description": (
            "List detected skill roots on this machine "
            "(Codex, Claude Code, Gemini/Antigravity CLI, Cursor, OpenCode, Cline, Hermes)."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "skill_scan",
        "description": (
            "Scan skill roots and report catalog size, diagnostics, and canonical "
            "root suggestions. Read-only and offline."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"roots": _ROOTS_SCHEMA},
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_select",
        "description": (
            "Select one SKILL.md for a query and return the evidence: decision status "
            "and reason, selected skill, ranked candidates. Pass include_content=true to "
            "inline the winning SKILL.md body in a single call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "roots": _ROOTS_SCHEMA,
                "min_score": {"type": "number"},
                "min_margin": {"type": "number"},
                "limit": {"type": "integer"},
                "include_content": {
                    "type": "boolean",
                    "description": "Inline the full SKILL.md content of the selected skill in one round-trip (default: false)",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_search",
        "description": (
            "Search skills using hybrid ranking (Anthropic Tool Search style). "
            "Returns top matching skill names, descriptions, and file paths."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "Max skills to return, default 5"},
                "roots": _ROOTS_SCHEMA,
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_read",
        "description": "Read a skill by name; level='outline' returns headings and list items without body prose or code (default: full).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Canonical name of the skill"},
                "roots": _ROOTS_SCHEMA,
                "level": {
                    "type": "string",
                    "enum": ["full", "outline"],
                    "description": "Read depth; full preserves the complete SKILL.md (default), outline returns structure only",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_doctor",
        "description": "Run Skill Proof standalone health, stub-corruption, cross-root drift, audit, and vector index diagnostics.",
        "inputSchema": {
            "type": "object",
            "properties": {"roots": _ROOTS_SCHEMA},
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_vault_status",
        "description": "Inspect the Global Skill Vault and client linkage/drift/stub status across detected roots.",
        "inputSchema": {
            "type": "object",
            "properties": {"roots": _ROOTS_SCHEMA},
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_overlap",
        "description": "Detect shadowed copies and near-duplicate skills across detected roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roots": _ROOTS_SCHEMA,
                "min_similarity": {"type": "number"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_evolve_queue",
        "description": (
            "Offline deterministic evolution queue: surfaces vault hygiene defects, router misses/noisy nudges "
            "from audit.jsonl, and optional read-only MemCore lessons for the host agent to synthesize into patches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "audit_path": {"type": "string", "description": "Optional override path to audit.jsonl"},
                "vault_dir": {"type": "string", "description": "Optional override Canonical Vault directory"},
                "candidates_path": {"type": "string", "description": "Optional skill-proof.candidate.v1 JSONL path"},
                "include_memcore": {"type": "boolean", "description": "Include accepted MemCore lessons read-only (default: false)"},
                "limit": {"type": "integer", "description": "Max tickets to return (default: 20)"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_apply_patch",
        "description": (
            "Single-writer governed patch/write gate for the Canonical Skill Vault (~/.agents/skills). "
            "Validates frontmatter, links, bloat, and churn limits; writes atomically in place (junction-safe) "
            "with pre-write snapshot and ledger proof."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "Canonical skill slug in ~/.agents/skills"},
                "reason": {"type": "string", "description": "Why this skill is evolving"},
                "rel_path": {"type": "string", "description": "Relative file inside skill dir (default: SKILL.md)"},
                "content": {"type": "string", "description": "Full file content (mutually exclusive with target+replacement)"},
                "target": {"type": "string", "description": "Exact existing snippet to replace (surgical patch mode)"},
                "replacement": {"type": "string", "description": "Replacement snippet for target"},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence of target (default: false)"},
                "evidence": {"type": "array", "items": {"type": "string"}, "description": "Supporting evidence refs (e.g. memcore:ID, audit turn)"},
                "verification_cmd": {"type": "string", "description": "Optional verification command"},
                "actor": {"type": "string", "description": "Actor name recorded in ledger (default: host-agent)"},
                "dry_run": {"type": "boolean", "description": "Validate and preview diff without writing (default: false)"},
                "force": {"type": "boolean", "description": "Override 24h churn guard (default: false)"},
                "eval_suite_path": {"type": "string", "description": "Optional golden queries JSON path; auto-rolls back if patch causes routing regression"},
                "block_on_regression": {"type": "boolean", "description": "Auto-rollback on golden eval regression (default: true)"},
                "vault_dir": {"type": "string", "description": "Optional override Canonical Vault directory"},
                "state_dir": {"type": "string", "description": "Optional override ledger/snapshot directory"},
            },
            "required": ["skill", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_ledger",
        "description": "Read recent governed evolution entries from the Skill Proof Vault ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "Optional filter by skill slug"},
                "limit": {"type": "integer", "description": "Max entries to return (default: 20)"},
                "state_dir": {"type": "string", "description": "Optional override ledger directory"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_rollback",
        "description": "Junction-safe atomic rollback of a ledgered Skill Proof Vault patch by entry_id or latest skill entry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "Specific ledger entry ID to roll back"},
                "skill": {"type": "string", "description": "Roll back latest patch for this skill if entry_id omitted"},
                "dry_run": {"type": "boolean", "description": "Preview rollback without writing (default: false)"},
                "vault_dir": {"type": "string", "description": "Optional override Canonical Vault directory"},
                "state_dir": {"type": "string", "description": "Optional override ledger/snapshot directory"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_eval_suite",
        "description": "Run the offline Golden Routing Regression Suite (CI/CD for Skills) and report recall, abstain precision, deep-ref accuracy, and failures.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "suite_path": {"type": "string", "description": "Optional golden queries JSON/JSONL path (default: ~/.skill-proof/golden_queries.json)"},
                "vault_dir": {"type": "string", "description": "Optional override Canonical Vault directory"},
                "roots": _ROOTS_SCHEMA,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_evolve_digest",
        "description": "Generate a weekly-ready offline evolution digest combining telemetry stats, Golden Eval score, top evolution tickets, and MemCore lessons.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "audit_path": {"type": "string"},
                "vault_dir": {"type": "string"},
                "state_dir": {"type": "string"},
                "eval_suite_path": {"type": "string"},
                "include_memcore": {"type": "boolean"},
                "top_tickets": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
]


class MethodNotFound(Exception):
    pass


def _roots(parameters):
    given = parameters.get("roots") or []
    if given:
        return {
            f"root-{index}": pathlib.Path(str(value)).expanduser()
            for index, value in enumerate(given, start=1)
        }
    return core.detect_agent_roots()


def _get_engine(roots, *, min_score: float = 0.28, min_margin: float = 0.05, max_candidates: int = 3):
    key = (
        tuple((k, str(v)) for k, v in sorted(roots.items())),
        round(float(min_score), 4),
        round(float(min_margin), 4),
        int(max_candidates),
    )
    engine = _ENGINE_CACHE.get(key)
    if engine is None:
        engine = core.SkillProofEngine.from_config(
            roots,
            min_score=min_score,
            min_margin=min_margin,
            max_candidates=max_candidates,
        )
        if len(_ENGINE_CACHE) >= 16:
            _ENGINE_CACHE.clear()
        _ENGINE_CACHE[key] = engine
    return engine


def _next_turn_id(prefix: str = "mcp") -> str:
    global _TURN_SEQ
    _TURN_SEQ += 1
    return f"{prefix}-{_TURN_SEQ}"


def _tool_roots(parameters):
    return {"roots": {root_id: str(path) for root_id, path in core.detect_agent_roots().items()}}


def _vector_index():
    """Read the shared, explicit vector settings for this standalone process."""
    try:
        return core.vector_index_from_env()
    except (sqlite3.Error, OSError):
        return None


def _tool_scan(parameters):
    roots = _roots(parameters)
    catalog = core.scan_catalog(roots)
    prioritized = _catalog.prioritize_diagnostics(catalog.diagnostics)
    return {
        "roots": {root_id: str(path) for root_id, path in roots.items()},
        "skill_count": len(catalog.skills),
        "catalog_hash": catalog.catalog_hash,
        "diagnostic_counts": dict(sorted(Counter(item.code for item in catalog.diagnostics).items())),
        "diagnostics": [
            {"code": item.code, "root_id": item.root_id, "relative_path": item.relative_path}
            for item in prioritized[:20]
        ],
        "diagnostics_omitted": max(0, len(prioritized) - 20),
        "root_suggestions": core.suggest_roots(roots) if roots else [],
    }


def _roots_are_temporary(roots: dict[str, pathlib.Path] | None) -> bool:
    if not roots:
        return False
    tmp_root = os.path.normcase(str(pathlib.Path(tempfile.gettempdir()).resolve()))
    for path in roots.values():
        try:
            resolved = os.path.normcase(str(pathlib.Path(path).expanduser().resolve()))
            if os.path.commonpath((resolved, tmp_root)) != tmp_root:
                return False
        except (OSError, ValueError):
            return False
    return True


def _append_mcp_audit(
    turn_id: str,
    selection: core.Selection,
    skill_count: int,
    roots: dict[str, pathlib.Path] | None = None,
) -> None:
    if os.environ.get("SKILL_PROOF_TELEMETRY", "1").strip() == "0":
        return
    explicit_audit = bool(os.environ.get("SKILL_PROOF_AUDIT_PATH", "").strip())
    if not explicit_audit:
        if "pytest" in sys.modules or "unittest" in sys.modules:
            return
        if _roots_are_temporary(roots):
            return
    try:
        audit_path = doctor.resolve_audit_path()
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        selected = selection.selected
        row = {
            "schema": "skill-proof.audit.v1",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "mcp",
            "turn_id": turn_id,
            "status": selection.status,
            "reason": selection.reason,
            "selected": selected.skill.name if selected is not None else None,
            "score": selected.score if selected is not None else None,
            "skill_count": skill_count,
        }
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _tool_select(parameters):
    query = parameters.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    roots = _roots(parameters)
    engine = _get_engine(
        roots,
        min_score=float(parameters.get("min_score", 0.28)),
        min_margin=float(parameters.get("min_margin", 0.05)),
        max_candidates=int(parameters.get("limit", 3)),
    )
    turn_id = _next_turn_id("mcp")
    selection = engine.begin_turn(
        turn_id=turn_id, session_id="mcp", task_id="mcp", query=query
    ).selection
    catalog = engine.latest_catalog()
    if catalog is None:  # pragma: no cover - begin_turn always scans
        catalog = core.Catalog((), (), "")
    _append_mcp_audit(turn_id, selection, len(catalog.skills), roots=roots)
    selected = selection.selected
    selected_payload = None
    if selected is not None:
        selected_payload = {
            "name": selected.skill.name,
            "score": selected.score,
            "reasons": list(selected.reasons),
            "root_id": selected.skill.root_id,
            "relative_path": selected.skill.relative_path,
            "has_proof_contract": selected.skill.proof_contract is not None,
        }
        if selected.recommended_reference:
            selected_payload["recommended_reference"] = selected.recommended_reference
        if parameters.get("include_content"):
            selected_payload["source_path"] = str(selected.skill.source_path)
            try:
                selected_payload["content"] = selected.skill.source_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                selected_payload["content"] = ""
    return {
        "decision": {
            "status": selection.status,
            "reason": selection.reason,
            "explicit": selection.explicit,
        },
        "selected": selected_payload,
        "candidates": [
            {
                "name": item.skill.name,
                "score": item.score,
                "reasons": list(item.reasons),
            }
            for item in selection.candidates
        ],
        "skill_count": len(catalog.skills),
    }


def _tool_search(parameters):
    query = parameters.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    limit = int(parameters.get("limit", 5))
    roots = _roots(parameters)
    engine = _get_engine(roots, max_candidates=max(limit, 5))
    selection = engine.begin_turn(
        turn_id=_next_turn_id("mcp-search"), session_id="mcp", task_id="mcp-search", query=query
    ).selection
    catalog = engine.latest_catalog()
    if catalog is None:  # pragma: no cover - begin_turn always scans
        catalog = core.Catalog((), (), "")
    skills_found = []
    seen = set()
    if selection.selected and selection.selected.skill.name not in seen:
        s = selection.selected.skill
        seen.add(s.name)
        skills_found.append({
            "name": s.name,
            "description": s.description,
            "source_path": str(s.source_path),
            "score": selection.selected.score,
            "reasons": list(selection.selected.reasons),
        })
    for cand in selection.candidates:
        s = cand.skill
        if s.name not in seen:
            seen.add(s.name)
            skills_found.append({
                "name": s.name,
                "description": s.description,
                "source_path": str(s.source_path),
                "score": cand.score,
                "reasons": list(cand.reasons),
            })
        if len(skills_found) >= limit:
            break
    return {
        "query": query,
        "status": selection.status,
        "results": skills_found,
    }


def _tool_read(parameters):
    from . import reading

    return reading.read_skill(
        parameters.get("name"),
        _roots(parameters),
        level=parameters.get("level", "full"),
    )


def _tool_doctor(parameters):
    roots = _roots(parameters) if parameters.get("roots") else None
    return doctor.run_doctor(roots=roots)


def _tool_vault_status(parameters):
    roots = _roots(parameters)
    return vault.status(roots=roots)


def _tool_overlap(parameters):
    roots = _roots(parameters)
    catalog = core.scan_catalog(roots)
    min_sim = float(parameters.get("min_similarity", 0.4))
    limit = int(parameters.get("limit", 20))
    return core.overlap_report(catalog, min_similarity=min_sim, limit=limit)


def _tool_evolve_queue(parameters):
    return evolve.evolve_queue(
        audit_path=parameters.get("audit_path"),
        vault_dir=parameters.get("vault_dir"),
        candidates_path=parameters.get("candidates_path"),
        include_memcore=bool(parameters.get("include_memcore", False)),
        limit=int(parameters.get("limit", 20)),
    )


def _tool_apply_patch(parameters):
    skill = parameters.get("skill")
    if not isinstance(skill, str) or not skill.strip():
        raise ValueError("skill must be a non-empty string")
    return evolve.apply_patch(
        skill,
        reason=str(parameters.get("reason") or ""),
        content=parameters.get("content"),
        target=parameters.get("target"),
        replacement=parameters.get("replacement"),
        replace_all=bool(parameters.get("replace_all", False)),
        rel_path=str(parameters.get("rel_path") or "SKILL.md"),
        actor=str(parameters.get("actor") or "host-agent"),
        evidence=parameters.get("evidence"),
        verification_cmd=str(parameters.get("verification_cmd") or ""),
        vault_dir=parameters.get("vault_dir"),
        state_dir=parameters.get("state_dir"),
        dry_run=bool(parameters.get("dry_run", False)),
        force=bool(parameters.get("force", False)),
        eval_suite_path=parameters.get("eval_suite_path"),
        block_on_regression=bool(parameters.get("block_on_regression", True)),
    )


def _tool_ledger(parameters):
    rows = evolve.read_ledger(
        state_dir=parameters.get("state_dir"),
        skill=parameters.get("skill"),
        limit=int(parameters.get("limit", 20)),
    )
    return {"count": len(rows), "entries": rows}


def _tool_rollback(parameters):
    return evolve.rollback_patch(
        entry_id=parameters.get("entry_id"),
        skill=parameters.get("skill"),
        actor="host-agent",
        state_dir=parameters.get("state_dir"),
        vault_dir=parameters.get("vault_dir"),
        dry_run=bool(parameters.get("dry_run", False)),
    )


def _tool_eval_suite(parameters):
    suite_path = parameters.get("suite_path") or eval_suite.default_suite_path()
    roots = _roots(parameters) if parameters.get("roots") else None
    return eval_suite.run_eval_suite(suite_path, roots=roots, vault_dir=parameters.get("vault_dir"))


def _tool_evolve_digest(parameters):
    return evolve.evolve_digest(
        audit_path=parameters.get("audit_path"),
        vault_dir=parameters.get("vault_dir"),
        state_dir=parameters.get("state_dir"),
        eval_suite_path=parameters.get("eval_suite_path"),
        include_memcore=bool(parameters.get("include_memcore", True)),
        top_tickets=int(parameters.get("top_tickets", 8)),
    )


_TOOLS = {
    "skill_roots": _tool_roots,
    "skill_scan": _tool_scan,
    "skill_select": _tool_select,
    "skill_search": _tool_search,
    "skill_read": _tool_read,
    "skill_doctor": _tool_doctor,
    "skill_vault_status": _tool_vault_status,
    "skill_overlap": _tool_overlap,
    "skill_evolve_queue": _tool_evolve_queue,
    "skill_apply_patch": _tool_apply_patch,
    "skill_ledger": _tool_ledger,
    "skill_rollback": _tool_rollback,
    "skill_eval_suite": _tool_eval_suite,
    "skill_evolve_digest": _tool_evolve_digest,
}


def handle(request):
    method = request.get("method")
    parameters = request.get("params") if isinstance(request.get("params"), dict) else {}
    if method == "initialize":
        requested = parameters.get("protocolVersion")
        protocol = requested if isinstance(requested, str) and requested else FALLBACK_PROTOCOL
        return {
            "protocolVersion": protocol,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
            "instructions": SERVER_INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = str(parameters.get("name"))
        handler = _TOOLS.get(name)
        if handler is None:
            raise MethodNotFound(f"unknown tool: {name}")
        arguments = parameters.get("arguments") if isinstance(parameters.get("arguments"), dict) else {}
        try:
            result = handler(arguments)
        except ValueError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {
            "content": [
                {"type": "text", "text": json.dumps(result, ensure_ascii=False, sort_keys=True)}
            ],
            "isError": False,
        }
    raise MethodNotFound(str(method))


def _write(payload) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    if not os.environ.get("SKILL_PROOF_EMBEDDING_PROVIDER"):
        val = _catalog.read_hermes_plugin_setting(
            core.default_hermes_home() / "config.yaml", "skill-proof", "embedding_provider"
        )
        if val in ("local", "gateway", "off"):
            os.environ["SKILL_PROOF_EMBEDDING_PROVIDER"] = val
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(request, dict):
            continue
        request_id = request.get("id")
        try:
            result = handle(request)
        except MethodNotFound as exc:
            if request_id is not None:
                _write({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": str(exc)}})
            continue
        except Exception as exc:  # never crash the host loop
            if request_id is not None:
                _write(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": f"internal error: {exc}"},
                    }
                )
            continue
        if request_id is not None:
            _write({"jsonrpc": "2.0", "id": request_id, "result": result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
