from __future__ import annotations

"""Catalog layer: catalog types, SKILL.md scanning, frontmatter parsing,
filesystem and text predicates (v0.16 module split)."""

import hashlib
import json
import os
import pathlib
import re
import stat
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Iterable, Mapping, Optional, Sequence

try:
    from ._proof import ProofContract, parse_contract, parse_contract_with_diagnostic
except ImportError:
    from _proof import ProofContract, parse_contract, parse_contract_with_diagnostic


_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._: -]{0,126}[A-Za-z0-9._:-])?$")


_EXCLUDED_DIRS = {
    ".archive",
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
}


# ponytail: lru_cache on normalize_identifier cuts repeated NFKC normalization
@lru_cache(maxsize=8192)
def normalize_identifier(value: str) -> str:
    """Normalize a human identifier for equality, never for display."""
    return unicodedata.normalize("NFKC", str(value or "")).casefold().strip()


def normalize_identifiers(names: Iterable[str]) -> frozenset[str]:
    """Return a frozenset of non-empty normalized identifiers from an iterable."""
    return frozenset(norm for name in names if (norm := normalize_identifier(name)))


CAPABILITY_TOOL_MAP: dict[str, tuple[str, ...]] = {
    "fs:read": ("read_file", "view", "readfile", "search_files"),
    "fs:write": ("write_file", "patch", "edit", "write_to_file", "replace_file_content", "skill_manage"),
    "shell:exec": ("terminal", "bash", "execute_command", "exec", "sh", "zsh"),
    "skill:manage": ("skill_manage",),
}


def _expand_capabilities_to_tools(caps_or_tools: Iterable[str]) -> tuple[str, ...]:
    tools = []
    for item in caps_or_tools:
        clean = item.strip().lower()
        if clean in CAPABILITY_TOOL_MAP:
            tools.extend(CAPABILITY_TOOL_MAP[clean])
        else:
            norm = normalize_identifier(item)
            if norm:
                tools.append(norm)
    return tuple(dict.fromkeys(tools))


@dataclass(frozen=True)
class Diagnostic:
    code: str
    root_id: str
    relative_path: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SkillInvariants:
    required_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    ordered_tools: tuple[str, ...] = ()
    required_binaries: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.required_tools and not self.forbidden_tools and not self.ordered_tools and not self.required_binaries


@dataclass(frozen=True)
class SkillRecord:
    skill_id: str
    name: str
    normalized_name: str
    description: str
    tags: tuple[str, ...]
    root_id: str
    relative_path: str
    source_sha256: str
    source_bytes: int
    root_path: pathlib.Path
    source_path: pathlib.Path
    invariants: SkillInvariants = SkillInvariants()
    aliases: tuple[str, ...] = ()
    related_skills: tuple[str, ...] = ()
    sub_skills: tuple[tuple[str, str], ...] = ()
    proof_contract: Optional[ProofContract] = None
    proof_contract_error: Optional[str] = None


@dataclass(frozen=True)
class Catalog:
    skills: tuple[SkillRecord, ...]
    diagnostics: tuple[Diagnostic, ...]
    catalog_hash: str
    # Derived lookup tables for candidate pruning; built once on construction
    # and excluded from equality/hash comparisons.
    index: Optional["CatalogIndex"] = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.index is None:
            from ._ranking import _build_catalog_index  # local import: type<->index cycle
            object.__setattr__(self, "index", _build_catalog_index(self.skills))

    def by_name(self, name: str) -> tuple[SkillRecord, ...]:
        wanted = normalize_identifier(name)
        return tuple(skill for skill in self.skills if skill.normalized_name == wanted)

    def by_alias(self, name: str) -> tuple[tuple[SkillRecord, Optional[str]], ...]:
        """Resolve a consolidated/sub-skill alias to its owning hub skill and optional ref path."""
        wanted = normalize_identifier(name)
        if not wanted:
            return ()
        matches: list[tuple[SkillRecord, Optional[str]]] = []
        seen_ids: set[str] = set()
        for skill in self.skills:
            if skill.skill_id in seen_ids:
                continue
            ref_hit: Optional[str] = None
            matched = False
            for sub_slug, rel_ref in skill.sub_skills:
                if normalize_identifier(sub_slug) == wanted:
                    matched = True
                    ref_hit = rel_ref
                    break
            if not matched:
                for alias in skill.aliases:
                    if normalize_identifier(alias) == wanted:
                        matched = True
                        break
            if matched:
                seen_ids.add(skill.skill_id)
                matches.append((skill, ref_hit))
        return tuple(matches)


class _FrontmatterError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _parse_scalar(raw: str, field: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] == '"':
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise _FrontmatterError("invalid_frontmatter", f"invalid quoted {field}") from exc
        if not isinstance(parsed, str):
            raise _FrontmatterError("invalid_frontmatter", f"{field} must be a scalar")
        return parsed.strip()
    if value[0] == "'":
        if len(value) < 2 or value[-1] != "'":
            raise _FrontmatterError("invalid_frontmatter", f"invalid quoted {field}")
        return value[1:-1].replace("''", "'").strip()
    if value[0] in "[{|>" or value.startswith("&") or value.startswith("*"):
        raise _FrontmatterError("invalid_frontmatter", f"unsupported {field} scalar")
    return value.strip()


def _parse_list_value(
    lines: list[str], index: int, closing: int, value: str
) -> tuple[tuple[str, ...], int]:
    """Parse an inline list or a YAML block list ("tags:" then "  - ui" lines)."""
    if value.strip():
        return _parse_inline_tags(value), index + 1
    cursor = index + 1
    collected: list[str] = []
    while cursor < closing:
        subline = lines[cursor]
        if subline.strip() and not subline[0].isspace():
            break
        stripped = subline.strip()
        if stripped.startswith("-"):
            collected.append(stripped[1:].strip())
        cursor += 1
    if not collected:
        return (), cursor
    return _parse_inline_tags("[" + ", ".join(collected) + "]"), cursor


def _parse_inline_tags(raw: str) -> tuple[str, ...]:
    value = raw.strip()
    if not value:
        return ()
    if value.startswith("[") and value.endswith("]"):
        pieces = value[1:-1].split(",")
    else:
        pieces = [value]
    tags = []
    for piece in pieces:
        tag = _parse_scalar(piece, "tag")
        if tag and tag not in tags:
            tags.append(tag)
    return tuple(tags[:32])


def _parse_skill(
    raw: bytes,
    *,
    root_id: str,
    relative_path: str,
    root_path: pathlib.Path,
    source_path: pathlib.Path,
) -> SkillRecord:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _FrontmatterError("invalid_utf8", "SKILL.md is not valid UTF-8") from exc
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise _FrontmatterError("invalid_frontmatter", "frontmatter must start at byte zero")
    try:
        closing = lines.index("---", 1)
    except ValueError as exc:
        raise _FrontmatterError("invalid_frontmatter", "missing closing frontmatter delimiter") from exc
    body = "\n".join(lines[closing + 1 :]).strip()
    if not body:
        raise _FrontmatterError("invalid_frontmatter", "instruction body is empty")

    fields: dict[str, str] = {}
    tags: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    consolidated_from: tuple[str, ...] = ()
    related_skills: tuple[str, ...] = ()
    invariants_data: dict[str, tuple[str, ...]] = {}
    proof_contract_raw: Any = None
    skip_until = 0
    for index, line in enumerate(lines[1:closing], start=1):
        if index < skip_until:
            continue
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        stripped_key = key.strip()
        is_top_level = len(key) == len(key.lstrip())
        if is_top_level and stripped_key in {"name", "description"}:
            if stripped_key in fields:
                raise _FrontmatterError("invalid_frontmatter", f"duplicate {stripped_key}")
            if stripped_key == "description" and re.fullmatch(r"[>|][+-]?(?:\s+#.*)?", value.strip()):
                parts = []
                cursor = index + 1
                while cursor < closing:
                    continuation = lines[cursor]
                    if continuation.strip() and not continuation.startswith(' '):
                        break
                    parts.append(continuation.strip())
                    cursor += 1
                skip_until = cursor
                # Description is search metadata: normalize block whitespace rather
                # than promising full YAML folding/chomping semantics.
                fields[stripped_key] = ' '.join(' '.join(parts).split())
            else:
                fields[stripped_key] = _parse_scalar(value, stripped_key)
        elif stripped_key in {"tags", "aliases", "consolidated_from", "related_skills", "related"}:
            parsed_list, skip_until = _parse_list_value(lines, index, closing, value)
            if stripped_key == "tags":
                tags = parsed_list
            elif stripped_key == "aliases":
                aliases = parsed_list
            elif stripped_key == "consolidated_from":
                consolidated_from = parsed_list
            else:
                related_skills = parsed_list
        elif is_top_level and stripped_key in {"forbidden_capabilities", "forbidden_capability"}:
            parsed_list, skip_until = _parse_list_value(lines, index, closing, value)
            expanded = _expand_capabilities_to_tools(parsed_list)
            invariants_data["forbidden_tools"] = tuple(
                dict.fromkeys(invariants_data.get("forbidden_tools", ()) + expanded)
            )
        elif is_top_level and stripped_key == "mode":
            mode_val = value.strip().strip("'\"").lower()
            if mode_val in ("readonly", "read-only"):
                invariants_data["forbidden_tools"] = tuple(
                    dict.fromkeys(invariants_data.get("forbidden_tools", ()) + ("write_file", "patch", "skill_manage"))
                )
        elif is_top_level and stripped_key in {"proof_contract", "contract"}:
            raw_val = value.strip()
            if raw_val:
                proof_contract_raw = raw_val
            else:
                parts = []
                cursor = index + 1
                while cursor < closing:
                    subline = lines[cursor]
                    if subline.strip() and len(subline) == len(subline.lstrip()):
                        break
                    parts.append(subline)
                    cursor += 1
                skip_until = cursor
                # Keep indentation: YAML-style contracts need their nesting.
                # Dedent by the first non-blank line's indent so the parser
                # sees a top-level mapping instead of indented fragments.
                if parts:
                    first_nonblank = next((p for p in parts if p.strip()), parts[0])
                    first_indent = len(first_nonblank) - len(first_nonblank.lstrip())
                    dedented = [p[first_indent:] if len(p) >= first_indent else p.lstrip() for p in parts]
                    proof_contract_raw = "\n".join(dedented).strip()
                else:
                    proof_contract_raw = ""
        elif is_top_level and stripped_key == "invariants":
            cursor = index + 1
            inv_lines = []
            while cursor < closing:
                subline = lines[cursor]
                if subline.strip() and len(subline) == len(subline.lstrip()):
                    break
                if subline.strip() and not subline.lstrip().startswith("#"):
                    inv_lines.append(subline)
                cursor += 1
            skip_until = cursor
            for inv_line in inv_lines:
                if ":" in inv_line:
                    ik, iv = inv_line.split(":", 1)
                    ik_norm = normalize_identifier(ik)
                    if ik_norm in {"required_tools", "forbidden_tools", "ordered_tools", "required_binaries"}:
                        invariants_data[ik_norm] = tuple(
                            normalize_identifier(x) for x in _parse_inline_tags(iv) if normalize_identifier(x)
                        )
                    elif ik_norm in {"forbidden_capabilities", "forbidden_capability"}:
                        expanded = _expand_capabilities_to_tools(_parse_inline_tags(iv))
                        invariants_data["forbidden_tools"] = tuple(
                            dict.fromkeys(invariants_data.get("forbidden_tools", ()) + expanded)
                        )

    name = fields.get("name", "")
    description = fields.get("description", "")
    if not name or not description:
        raise _FrontmatterError("invalid_frontmatter", "name and description are required")
    if not _NAME_RE.fullmatch(name):
        raise _FrontmatterError("invalid_frontmatter", "name contains unsupported characters")

    stable_ref = f"{root_id}:{relative_path}:{normalize_identifier(name)}"
    skill_id = "skl-" + hashlib.sha256(stable_ref.encode("utf-8")).hexdigest()[:20]
    inv_obj = SkillInvariants(
        required_tools=_expand_capabilities_to_tools(invariants_data.get("required_tools", ())),
        forbidden_tools=_expand_capabilities_to_tools(invariants_data.get("forbidden_tools", ())),
        ordered_tools=_expand_capabilities_to_tools(invariants_data.get("ordered_tools", ())),
        required_binaries=invariants_data.get("required_binaries", ()),
    )
    parsed_contract = None
    contract_error: Optional[str] = None
    if proof_contract_raw:
        parsed_contract, contract_error = parse_contract_with_diagnostic(proof_contract_raw, skill=name)
    if parsed_contract is not None and parsed_contract.is_empty:
        parsed_contract = None
    norm_self = normalize_identifier(name)
    sub_skills_map: dict[str, str] = {}
    refs_dir = source_path.parent / "references"
    try:
        if refs_dir.is_dir():
            for child in sorted(refs_dir.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    sub_slug = child.name.strip()
                    if sub_slug and normalize_identifier(sub_slug) != norm_self:
                        sub_skills_map[sub_slug] = f"references/{sub_slug}/SKILL.md"
    except OSError:
        pass

    merged_aliases: list[str] = []
    seen_alias: set[str] = {norm_self}
    for candidate_alias in (*aliases, *consolidated_from, *sub_skills_map.keys()):
        norm_a = normalize_identifier(candidate_alias)
        if norm_a and norm_a not in seen_alias:
            seen_alias.add(norm_a)
            merged_aliases.append(candidate_alias)

    return SkillRecord(
        skill_id=skill_id,
        name=name,
        normalized_name=norm_self,
        description=description,
        tags=tags,
        root_id=root_id,
        relative_path=relative_path,
        source_sha256=hashlib.sha256(raw).hexdigest(),
        source_bytes=len(raw),
        root_path=root_path,
        source_path=source_path,
        invariants=inv_obj,
        aliases=tuple(merged_aliases),
        related_skills=related_skills,
        sub_skills=tuple(sub_skills_map.items()),
        proof_contract=parsed_contract,
        proof_contract_error=contract_error,
    )


def _is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        return os.path.commonpath((str(path), str(root))) == str(root)
    except (OSError, ValueError):
        return False


def _is_reparse_point(path: pathlib.Path) -> bool:
    """True for symlinks, Windows junctions, and other reparse points.

    ``Path.is_symlink`` misses junctions on Windows (Python 3.11), so junction
    directories were silently walked into and only rejected later as the
    generic ``unsafe_path``.  Classify them explicitly instead.
    """
    try:
        if path.is_symlink():
            return True
        info = path.lstat()
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes and attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return True
    return bool(getattr(info, "st_reparse_tag", 0))


def _apply_cross_root_precedence(
    found: list[SkillRecord], roots: Mapping[str, os.PathLike[str] | str], diagnostics: list[Diagnostic]
) -> list[SkillRecord]:
    """Resolve duplicate skill names across roots by configured root order.

    The first configured root that indexes a name wins.  Cross-root twins that
    are byte-identical collapse as ``alias_skipped`` (a junction facade plus its
    physical store); divergent copies of the same name are reported as
    ``shadowed_by_root`` so the winner stays auditable.  Same-name records
    INSIDE one root remain ambiguous ``duplicate_name`` (fail closed).
    """
    priority = {str(root_id): index for index, root_id in enumerate(roots)}
    same_root_twins: set[str] = set()
    seen_per_root: dict[str, set[str]] = {}
    for skill in found:
        names_in_root = seen_per_root.setdefault(skill.root_id, set())
        if skill.normalized_name in names_in_root:
            same_root_twins.add(skill.normalized_name)
        names_in_root.add(skill.normalized_name)
    ordered = sorted(
        found,
        key=lambda skill: (
            priority.get(skill.root_id, len(priority)),
            skill.normalized_name,
            skill.root_id,
            skill.relative_path,
        ),
    )
    winners: dict[str, SkillRecord] = {}
    survivors: list[SkillRecord] = []
    for skill in ordered:
        if skill.normalized_name in same_root_twins:
            survivors.append(skill)
            continue
        current = winners.get(skill.normalized_name)
        if current is None:
            winners[skill.normalized_name] = skill
            survivors.append(skill)
            continue
        identical = (
            skill.source_sha256 == current.source_sha256 and skill.source_bytes == current.source_bytes
        )
        diagnostics.append(
            Diagnostic(
                "alias_skipped" if identical else "shadowed_by_root",
                skill.root_id,
                skill.relative_path,
                skill.name,
            )
        )
    return survivors


_HUB_LOCK_MAX_BYTES = 8 * 1024 * 1024


_HUB_BUNDLE_FILE_MAX_BYTES = 4 * 1024 * 1024


_HUB_BUNDLE_TOTAL_MAX_BYTES = 16 * 1024 * 1024


_BUNDLE_SHA_CACHE: dict[tuple[str, tuple[str, ...], int], Optional[str]] = {}


def _bundle_mtime_signature(folder: pathlib.Path, files: Sequence[str]) -> Optional[int]:
    """Newest mtime (ns) across the bundle files; None when any stat fails."""
    newest = 0
    try:
        for name in files:
            clean = str(name).replace("\\", "/")
            parts = pathlib.PurePosixPath(clean).parts
            if not clean or clean.startswith("/") or ".." in parts:
                return None
            candidate = folder.joinpath(*parts)
            if candidate.is_symlink() or not candidate.is_file():
                return None
            newest = max(newest, candidate.stat().st_mtime_ns)
    except OSError:
        return None
    return newest


def _bundle_sha256(folder: pathlib.Path, files: Sequence[str]) -> Optional[str]:
    """Hub-compatible bundle hash: sha256 over sorted ``name\\0content`` pairs.

    Mirrors the Hermes hub's skills-guard bundle hash (verified against live
    lock entries) so local bytes can be compared with recorded provenance.
    An unchanged newest-mtime signature reuses the previous digest (plan 3.7).
    """
    names = tuple(sorted(str(item) for item in files))
    signature = _bundle_mtime_signature(folder, names) if names else None
    cache_key = (str(folder), names, signature if signature is not None else -1)
    if signature is not None and cache_key in _BUNDLE_SHA_CACHE:
        return _BUNDLE_SHA_CACHE[cache_key]
    digest = hashlib.sha256()
    total = 0
    for name in names:
        clean = name.replace("\\", "/")
        parts = pathlib.PurePosixPath(clean).parts
        if not clean or clean.startswith("/") or ".." in parts:
            return None
        candidate = folder.joinpath(*parts)
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return None
            size = candidate.stat().st_size
            if size > _HUB_BUNDLE_FILE_MAX_BYTES:
                return None
            raw = candidate.read_bytes()
        except OSError:
            return None
        total += len(raw)
        if total > _HUB_BUNDLE_TOTAL_MAX_BYTES:
            return None
        digest.update(clean.encode("utf-8") + b"\0" + raw)
    result = digest.hexdigest()
    if signature is not None:
        _BUNDLE_SHA_CACHE[cache_key] = result
    return result


def default_hermes_home(base_home: Optional[pathlib.Path] = None) -> pathlib.Path:
    """Canonical path to the Hermes data directory."""
    configured = os.environ.get("HERMES_HOME", "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if os.name == "nt" and local_app_data:
        return pathlib.Path(local_app_data) / "hermes"
    home = base_home if base_home is not None else pathlib.Path.home()
    return home / ".hermes"


# ponytail: mtime-based cache cuts repeated config.yaml parses from 40ms to 0.001ms
_DISABLED_SKILLS_CACHE: list[Any] = [None, None, frozenset()]


def load_disabled_skills(hermes_home: Optional[os.PathLike[str] | str] = None) -> frozenset[str]:
    """Normalized disabled skill names from Hermes config.yaml (cached by mtime)."""
    global _DISABLED_SKILLS_CACHE
    h_home = pathlib.Path(hermes_home).expanduser() if hermes_home else default_hermes_home()
    cfg_path = h_home / "config.yaml"
    if not cfg_path.is_file():
        return frozenset()
    mtime_ns = None
    try:
        mtime_ns = cfg_path.stat().st_mtime_ns
        if _DISABLED_SKILLS_CACHE[0] == str(cfg_path) and _DISABLED_SKILLS_CACHE[1] == mtime_ns:
            return _DISABLED_SKILLS_CACHE[2]
    except OSError:
        pass
    res: frozenset[str] = frozenset()
    # Linear scan of the two keys we need instead of a full safe_load: the
    # 150 KB config costs ~175 ms to parse and we want one short list. A regex
    # over the whole file backtracks badly, so this walks lines once.
    scanned = False
    try:
        names: set[str] = set()
        in_skills = False
        in_disabled = False
        for line in cfg_path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                in_skills = line.rstrip() == "skills:"
                in_disabled = False
                continue
            if not in_skills:
                continue
            stripped = line.strip()
            if in_disabled:
                if stripped.startswith("-"):
                    val = stripped[1:].strip().strip("\"'")
                    if val:
                        names.add(normalize_identifier(val))
                else:
                    in_disabled = False
            elif stripped.startswith("disabled:"):
                in_disabled = True
                inline = stripped[len("disabled:"):].strip()
                if inline.startswith("[") and inline.endswith("]"):
                    for val in inline[1:-1].split(","):
                        val = val.strip().strip("\"'")
                        if val:
                            names.add(normalize_identifier(val))
        res = frozenset(names) - {normalize_identifier("hermes-agent")}
        scanned = True
    except Exception:
        scanned = False
    if not scanned:
        try:
            import yaml
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            disabled = data.get("skills", {}).get("disabled", []) or []
            res = frozenset(normalize_identifier(x) for x in disabled if x) - {normalize_identifier("hermes-agent")}
        except Exception:
            res = frozenset()
    if mtime_ns is not None:
        _DISABLED_SKILLS_CACHE = [str(cfg_path), mtime_ns, res]
    return res


_STUB_INLINE_BACKTICK_RE = re.compile(r"`[^`\n]+`")
_PERSISTED_STUB_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[tt:prose\s+(?:L\d+-L\d+\s+\(\d+L\)|~?\d+w)\b[^\]]*\]"),
    re.compile(r"\[tt:body\s+L\d+-L\d+\s+\(\d+L\s+of\s+[^)\]]+\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]"),
    re.compile(r"\[tt:folded\s+(?:L\d+-L\d+\s+\(\d+L\)|\d+\s+chars\s+#[0-9A-Za-z]+)[^\]]*\]"),
    re.compile(r"\[tt:(?:file_delta|file_large|file_unchanged|lockfile)\b[^\]]*(?:#[0-9A-Za-z]+|path=)[^\]]*\]"),
    re.compile(r"\[tt:(?:pointer_large|timeout_bounded)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]"),
    re.compile(r"\[tt:stashed\s+\d+\s+chars\b[^\]]*\]"),
    re.compile(r"\[\.\.\.\s*(?:implementation body folded|L\d+-L\d+\s+\(\d+\s+unchanged lines in #[\w]+\)|[\d,]+\s+lines in CCR)[^\]]*\]"),
    re.compile(r"\[@#c[0-9A-Za-z]+(?:x\d+)?\]"),
)


def find_stub_markers(text: str) -> list[str]:
    """Return concrete persisted compression stub markers outside inline backticks."""
    if not text or ("[tt:" not in text and "[@#" not in text and "[..." not in text):
        return []
    hits: list[str] = []
    for line in text.splitlines():
        if "[tt:" not in line and "[@#" not in line and "[..." not in line:
            continue
        cleaned = _STUB_INLINE_BACKTICK_RE.sub("", line)
        for rx in _PERSISTED_STUB_PATTERNS:
            m = rx.search(cleaned)
            if m:
                hits.append(m.group(0)[:140])
                break
    return hits


def _canonical_vault_root(base_home: Optional[pathlib.Path] = None) -> pathlib.Path:
    """One hub for every host: ``~/.agents/skills`` wins when it exists.

    Respects `SKILL_PROOF_VAULT` env var dynamically on every call unless an
    explicit non-default ``base_home`` directory was supplied (e.g. isolated tests).
    """
    if base_home is None:
        configured = os.environ.get("SKILL_PROOF_VAULT", "").strip()
        if configured:
            return pathlib.Path(configured).expanduser()
        home = pathlib.Path.home()
    else:
        home = base_home
    agents_root = home / ".agents" / "skills"
    if agents_root.exists():
        return agents_root
    return home / ".skill-proof" / "skills"


def _candidate_agent_roots(
    base_home: pathlib.Path,
    base_cwd: pathlib.Path,
    hermes_home: Optional[os.PathLike[str] | str] = None,
    profile: Optional[str] = None,
    include_env_vault: bool = True,
) -> list[tuple[str, pathlib.Path]]:
    try:
        same_home_cwd = base_cwd.resolve() == base_home.resolve()
    except OSError:
        same_home_cwd = False
    if same_home_cwd:
        candidates: list[tuple[str, pathlib.Path]] = [
            ("agents", base_home / ".agents" / "skills"),
            ("project-agents", base_cwd / ".agents" / "skills"),
            ("project-claude", base_cwd / ".claude" / "skills"),
        ]
    else:
        candidates = [
            ("project-agents", base_cwd / ".agents" / "skills"),
            ("project-claude", base_cwd / ".claude" / "skills"),
            ("agents", base_home / ".agents" / "skills"),
        ]
    if profile:
        profile_candidates: list[pathlib.Path] = []
        if hermes_home is not None:
            if str(hermes_home).strip():
                profile_candidates.append(pathlib.Path(hermes_home).expanduser() / "profiles" / profile / "skills")
        else:
            profile_candidates.append(default_hermes_home(base_home) / "profiles" / profile / "skills")
            if default_hermes_home(base_home) != base_home / ".hermes":
                profile_candidates.append(base_home / ".hermes" / "profiles" / profile / "skills")
        for p_cand in profile_candidates:
            candidates.insert(0, (f"profile-{profile}", p_cand))
    if hermes_home is not None:  # explicit override; empty string disables detection
        if str(hermes_home).strip():
            candidates.append(("hermes", pathlib.Path(hermes_home).expanduser() / "skills"))
    else:
        h_home = default_hermes_home(base_home)
        candidates.append(("hermes", h_home / "skills"))
        if h_home != base_home / ".hermes":
            candidates.append(("hermes-home", base_home / ".hermes" / "skills"))
    candidates.extend(
        [
            ("claude", base_home / ".claude" / "skills"),
            ("codex", base_home / ".codex" / "skills"),
            ("gemini", base_home / ".gemini" / "skills"),
            ("gemini-config", base_home / ".gemini" / "config" / "skills"),
            ("antigravity", base_home / ".gemini" / "antigravity" / "skills"),
            ("antigravity-cli", base_home / ".gemini" / "antigravity-cli" / "skills"),
            ("opencode", base_home / ".config" / "opencode" / "skills"),
            ("copilot", base_home / ".copilot" / "skills"),
            ("cursor", base_home / ".cursor" / "skills"),
            ("windsurf", base_home / ".codeium" / "windsurf" / "skills"),
            ("kilo", base_home / ".kilo" / "skills"),
            ("qwen", base_home / ".qwen" / "skills"),
            ("trae", base_home / ".trae" / "skills"),
            ("void", base_home / ".void" / "skills"),
            ("continue", base_home / ".continue" / "skills"),
        ]
    )
    candidates.append(("vault", _canonical_vault_root(None if include_env_vault else base_home)))
    return candidates


def detect_agent_roots(
    home: Optional[os.PathLike[str] | str] = None,
    cwd: Optional[os.PathLike[str] | str] = None,
    hermes_home: Optional[os.PathLike[str] | str] = None,
    profile: Optional[str] = None,
) -> dict[str, pathlib.Path]:
    """Existing skill roots across common agent ecosystems (id -> path)."""
    base_home = pathlib.Path(home).expanduser() if home else pathlib.Path.home()
    base_cwd = pathlib.Path(cwd).expanduser() if cwd else pathlib.Path.cwd()
    candidates = _candidate_agent_roots(
        base_home,
        base_cwd,
        hermes_home=hermes_home,
        profile=profile,
        include_env_vault=(home is None),
    )
    detected: dict[str, pathlib.Path] = {}
    seen_paths: set[str] = set()
    for root_id, path in candidates:
        try:
            if not path.is_dir() or path.is_symlink():
                continue
            resolved = str(path.resolve())
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            detected[root_id] = path
        except OSError:
            continue
    return detected


def detect_linked_aliases(
    home: Optional[os.PathLike[str] | str] = None,
    cwd: Optional[os.PathLike[str] | str] = None,
    hermes_home: Optional[os.PathLike[str] | str] = None,
    profile: Optional[str] = None,
) -> dict[str, dict[str, str]]:
    """Return client skill roots that resolve to an already-detected primary root (e.g. junctions)."""
    base_home = pathlib.Path(home).expanduser() if home else pathlib.Path.home()
    base_cwd = pathlib.Path(cwd).expanduser() if cwd else pathlib.Path.cwd()
    candidates = _candidate_agent_roots(base_home, base_cwd, hermes_home=hermes_home, profile=profile)
    seen_paths: dict[str, str] = {}
    aliases: dict[str, dict[str, str]] = {}
    for root_id, path in candidates:
        try:
            if not path.is_dir():
                continue
            resolved = str(path.resolve())
            if resolved not in seen_paths:
                if not path.is_symlink():
                    seen_paths[resolved] = root_id
            else:
                aliases[root_id] = {
                    "path": str(path),
                    "target": resolved,
                    "primary_root_id": seen_paths[resolved],
                }
        except OSError:
            continue
    return aliases


def _is_ignored_dirname(dirname: str) -> bool:
    return dirname in _EXCLUDED_DIRS or dirname.startswith((".", "_"))


def suggest_roots(
    roots: Optional[Mapping[str, os.PathLike[str] | str]] = None, *, limit: int = 3
) -> list[dict[str, Any]]:
    """Recommend canonical root directories behind reparse-point facades.

    Read-only walk over the configured roots: junction/symlink directories that
    directly own a SKILL.md are resolved and their target parents grouped.
    """
    if not roots:
        return []
    configured: set[str] = set()
    counts: Counter[str] = Counter()
    for _root_id, raw_root in sorted(roots.items(), key=lambda item: str(item[0])):
        root = pathlib.Path(raw_root).expanduser()
        try:
            resolved_root = root.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        configured.add(str(resolved_root))
        for current, dirs, files in os.walk(resolved_root, topdown=True, followlinks=False):
            current_path = pathlib.Path(current)
            keep: list[str] = []
            for dirname in sorted(dirs):
                child = current_path / dirname
                if _is_ignored_dirname(dirname):
                    continue
                if child.is_symlink():
                    continue
                if _is_reparse_point(child):
                    try:
                        target = child.resolve(strict=True)
                    except (OSError, RuntimeError):
                        continue
                    if (target / "SKILL.md").is_file():
                        counts[str(target.parent)] += 1
                    continue
                keep.append(dirname)
            dirs[:] = keep
            if "SKILL.md" in files:
                dirs[:] = []
    suggestions: list[dict[str, Any]] = []
    for parent, count in counts.most_common():
        if parent in configured:
            continue
        suggestions.append({"path": parent, "skills": count})
        if len(suggestions) >= max(1, int(limit)):
            break
    return suggestions


def _tree_fingerprint(
    roots,
    max_skill_bytes,
):
    """Cheap whole-tree snapshot across nested skill dirs and SKILL.md mtimes."""
    try:
        parts: list[Any] = []
        for raw_root_id, raw_root in sorted(roots.items(), key=lambda item: str(item[0])):
            root = pathlib.Path(raw_root).expanduser()
            try:
                resolved = root.resolve(strict=True)
            except (OSError, RuntimeError):
                return None
            if not resolved.is_dir():
                return None
            root_items: list[Any] = []
            for current, dirs, files in os.walk(resolved, topdown=True, followlinks=False):
                cpath = pathlib.Path(current)
                keep = []
                for dname in sorted(dirs):
                    if _is_ignored_dirname(dname):
                        continue
                    child = cpath / dname
                    if child.is_symlink() or _is_reparse_point(child):
                        try:
                            rst = (child.resolve(strict=True) / "SKILL.md").stat()
                            root_items.append((dname, rst.st_mtime_ns, rst.st_size))
                        except (OSError, RuntimeError):
                            root_items.append((dname, None))
                        continue
                    keep.append(dname)
                dirs[:] = keep
                if "SKILL.md" in files:
                    dirs[:] = []
                    skill_file = cpath / "SKILL.md"
                    try:
                        st = skill_file.stat()
                        rel = str(skill_file.relative_to(resolved))
                        root_items.append((rel, st.st_mtime_ns, st.st_size))
                    except OSError:
                        root_items.append((str(cpath.relative_to(resolved)), None))
            root_items.sort()
            parts.append((str(raw_root_id).strip(), len(root_items), tuple(root_items)))
        return (max_skill_bytes, tuple(parts))
    except Exception:
        return None


def scan_catalog(
    roots: Mapping[str, os.PathLike[str] | str],
    *,
    max_skill_bytes: int = 256 * 1024,
    cache: Optional[dict] = None,
    metrics: Optional[dict] = None,
    disabled: Optional[Iterable[str]] = None,
) -> Catalog:
    """Discover safe `SKILL.md` files with deterministic ordering."""
    if isinstance(max_skill_bytes, bool) or max_skill_bytes < 1:
        raise ValueError("max_skill_bytes must be a positive integer")
    found: list[SkillRecord] = []
    diagnostics: list[Diagnostic] = []
    live_cache_keys = set()
    if metrics is not None:
        metrics.update(cache_hits=0, cache_misses=0)
    disabled_set = load_disabled_skills() if disabled is None else normalize_identifiers(disabled)
    # Fast path: unchanged tree (by cheap scandir fingerprint) reuses the last
    # Catalog object as-is. Security posture unchanged: any add/remove/edit
    # changes the fingerprint and runs the full secure scan below.
    if cache is not None:
        fp = _tree_fingerprint(roots, max_skill_bytes)
        # disabled_set participates: same tree + different exclusions is a miss.
        fp = (fp, tuple(sorted(disabled_set))) if fp is not None else None
        if fp is not None and cache.get("__tree_fp__") == fp and "__catalog__" in cache:
            if metrics is not None:
                metrics.update(cache_hits=len(cache.get("__live_keys__", ())), cache_misses=0, tree_cache_hit=True)
            return cache["__catalog__"]
        cache["__tree_fp__"] = fp

    all_resolved_roots: list[pathlib.Path] = []
    for raw_r in roots.values():
        try:
            rr = pathlib.Path(raw_r).expanduser().resolve(strict=True)
            if rr.is_dir():
                all_resolved_roots.append(rr)
        except (OSError, RuntimeError):
            pass

    for raw_root_id, raw_root in sorted(roots.items(), key=lambda item: str(item[0])):
        root_id = str(raw_root_id).strip()
        root = pathlib.Path(raw_root).expanduser()
        if not root_id:
            raise ValueError("root id must not be empty")
        if root.is_symlink():
            diagnostics.append(Diagnostic("unsafe_root", root_id))
            continue
        try:
            resolved_root = root.resolve(strict=True)
        except (OSError, RuntimeError):
            diagnostics.append(Diagnostic("missing_root", root_id))
            continue
        if not resolved_root.is_dir():
            diagnostics.append(Diagnostic("invalid_root", root_id))
            continue

        for current, dirs, files in os.walk(resolved_root, topdown=True, followlinks=False):
            current_path = pathlib.Path(current)
            safe_dirs = []
            for dirname in sorted(dirs):
                child = current_path / dirname
                relative = child.relative_to(resolved_root).as_posix()
                if _is_ignored_dirname(dirname):
                    continue
                if child.is_symlink():
                    diagnostics.append(Diagnostic("unsafe_symlink", root_id, relative))
                    continue
                if _is_reparse_point(child):
                    try:
                        resolved_child = child.resolve(strict=True)
                        if any(_is_within(resolved_child, r) for r in all_resolved_roots):
                            continue
                    except (OSError, RuntimeError):
                        pass
                    diagnostics.append(Diagnostic("unsafe_reparse", root_id, relative))
                    continue
                safe_dirs.append(dirname)
            dirs[:] = safe_dirs

            if "SKILL.md" not in files:
                continue
            dirs[:] = []  # a skill directory owns all nested support files
            skill_path = current_path / "SKILL.md"
            relative_path = skill_path.relative_to(resolved_root).as_posix()
            if skill_path.is_symlink():
                diagnostics.append(Diagnostic("unsafe_symlink", root_id, relative_path))
                continue
            try:
                resolved_skill = skill_path.resolve(strict=True)
            except (OSError, RuntimeError):
                diagnostics.append(Diagnostic("unreadable_skill", root_id, relative_path))
                continue
            if not _is_within(resolved_skill, resolved_root) or not resolved_skill.is_file():
                diagnostics.append(Diagnostic("unsafe_path", root_id, relative_path))
                continue
            try:
                stat = resolved_skill.stat()
                cache_key = (root_id, str(resolved_skill), max_skill_bytes)
                fingerprint = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
                live_cache_keys.add(cache_key)
                cached = cache.get(cache_key) if cache is not None else None
                if cached is not None and cached[0] == fingerprint:
                    if metrics is not None:
                        metrics['cache_hits'] += 1
                    found.append(cached[1])
                    continue
                if metrics is not None:
                    metrics['cache_misses'] += 1
                with resolved_skill.open("rb") as handle:
                    raw = handle.read(max_skill_bytes + 1)
            except OSError:
                diagnostics.append(Diagnostic("unreadable_skill", root_id, relative_path))
                continue
            if len(raw) > max_skill_bytes:
                diagnostics.append(Diagnostic("skill_too_large", root_id, relative_path))
                continue
            try:
                parsed = _parse_skill(
                    raw,
                    root_id=root_id,
                    relative_path=relative_path,
                    root_path=resolved_root,
                    source_path=skill_path,
                )
                found.append(parsed)
                if parsed.proof_contract_error:
                    diagnostics.append(
                        Diagnostic("contract_parse_failed", parsed.root_id, parsed.relative_path, parsed.proof_contract_error)
                    )
                if find_stub_markers(raw.decode("utf-8", errors="replace")):
                    diagnostics.append(Diagnostic("stub_corrupted", root_id, relative_path, parsed.name))
                if cache is not None:
                    cache[cache_key] = (fingerprint, found[-1])
            except _FrontmatterError as exc:
                diagnostics.append(Diagnostic(exc.code, root_id, relative_path, exc.detail))

    if cache is not None:
        for key in set(cache) - live_cache_keys:
            if isinstance(key, str) and key.startswith("__"):
                continue
            del cache[key]
    found = _apply_cross_root_precedence(found, roots, diagnostics)
    if disabled_set:
        found = [skill for skill in found if skill.normalized_name not in disabled_set]
    found.sort(key=lambda skill: (skill.normalized_name, skill.root_id, skill.relative_path))
    name_counts: dict[str, int] = {}
    for skill in found:
        name_counts[skill.normalized_name] = name_counts.get(skill.normalized_name, 0) + 1
    for skill in found:
        if name_counts[skill.normalized_name] > 1:
            diagnostics.append(Diagnostic("duplicate_name", skill.root_id, skill.relative_path, skill.name))
    diagnostics.sort(key=lambda item: (item.code, item.root_id, item.relative_path, item.detail))
    catalog_payload = [
        {
            "id": skill.skill_id,
            "name": skill.normalized_name,
            "description": skill.description,
            "tags": list(skill.tags),
            "aliases": list(skill.aliases),
            "root": skill.root_id,
            "path": skill.relative_path,
            "sha256": skill.source_sha256,
        }
        for skill in found
    ]
    catalog_hash = hashlib.sha256(
        json.dumps(catalog_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    catalog = Catalog(tuple(found), tuple(diagnostics), catalog_hash)
    if cache is not None:
        cache["__catalog__"] = catalog
        cache["__live_keys__"] = frozenset(live_cache_keys)
    return catalog


def extract_explicit_skill_names(query: str, *, known_names=None) -> tuple[str, ...]:
    """Extract only unambiguous, explicit skill syntax from a user query."""
    text = unicodedata.normalize("NFKC", str(query or ""))
    known = None if known_names is None else normalize_identifiers(known_names)
    identifier = r"([A-Za-z0-9][A-Za-z0-9._:-]{0,127})"
    patterns = (
        re.compile(r"\$" + identifier),
        re.compile(r"(?i)\b(?:use|using|load)\s+(?:the\s+)?skills?\s+[`\"']?" + identifier),
        re.compile(r"(?:ใช้|โหลด)\s*(?:skill|สกิล)\s*[`\"']?" + identifier, re.IGNORECASE),
        re.compile(r"(?:skill|สกิล)\s*[:=]\s*[`\"']?" + identifier, re.IGNORECASE),
    )
    seen: set[str] = set()
    names: list[str] = []
    continuation = re.compile(
        r"\s*[`\"']?\s*(?:,|\band\b|กับ|และ)\s*(?:skills?\s+|สกิล\s*)?[`\"']?" + identifier,
        re.IGNORECASE,
    )
    for index, pattern in enumerate(patterns):
        for match in pattern.finditer(text):
            # Natural-language plugin references are not requests to load a skill.
            # Strong $name / skill:name syntax remains authoritative, even unknown.
            if index in (1, 2) and re.match(r"\s+plugin\b", text[match.end():], re.IGNORECASE):
                continue
            matches = [match]
            tail = match.end()
            while index != 0:
                extra = continuation.match(text, tail)
                if extra is None:
                    break
                # In a real turn, 'and summarize it' is an action, not a second
                # skill. Unknown skills remain explicit via $name / skill:name.
                if known is not None and normalize_identifier(extra.group(1).rstrip('.,;:!?)]}')) not in known:
                    break
                matches.append(extra)
                tail = extra.end()
            for item in matches:
                name = item.group(1).rstrip(".,;:!?)]}")
                normalized = normalize_identifier(name)
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    names.append(name)
    return tuple(names)


# Single source of truth (zero-spaghetti law 1): every spaceless-script
# range lives in _SPACELESS_RANGES below; these predicates only slice it.
_SEA_RANGE_COUNT = 4  # Thai, Lao, Myanmar, Khmer: first entries of the table


def _is_sea_spaceless_character(character: str) -> bool:
    code = ord(character)
    return any(lo <= code <= hi for lo, hi in _SPACELESS_RANGES[:_SEA_RANGE_COUNT])


@lru_cache(maxsize=2048)
def _identifier_pattern(normalized_identifier: str) -> "re.Pattern[str]":
    # Hyphen is a boundary too: "frontend-design" must not match inside
    # "frontend-design-pro". The negation patterns already refuse it.
    return re.compile(rf"(?<![\w-]){re.escape(normalized_identifier)}(?![\w-])")


def _identifier_in_query(
    identifier: str, query: str, norm_query: Optional[str] = None
) -> bool:
    norm_id = normalize_identifier(identifier)
    norm_q = norm_query if norm_query is not None else normalize_identifier(query)
    if not norm_id or norm_id not in norm_q:
        return False
    return bool(_identifier_pattern(norm_id).search(norm_q))


# Scripts that do not separate words with spaces: raw substring matching is the
# only workable rule for them, and it is language-agnostic (no dictionary).
_SPACELESS_RANGES = (
    (0x0E00, 0x0E7F),  # Thai
    (0x0E80, 0x0EFF),  # Lao
    (0x1000, 0x109F),  # Myanmar
    (0x1780, 0x17FF),  # Khmer
    (0x3040, 0x30FF),  # Hiragana + Katakana
    (0x3400, 0x4DBF),  # CJK Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0x1100, 0x11FF),  # Hangul Jamo
)


def _is_spaceless_character(character: str) -> bool:
    code = ord(character)
    return any(lo <= code <= hi for lo, hi in _SPACELESS_RANGES)


# One compiled class beats a Python loop per character: the catalog scan calls
# this for every name and description token, which measured 13k calls per turn.
_SPACELESS_RE = re.compile(
    "[" + "".join("\\U%08X-\\U%08X" % (lo, hi) for lo, hi in _SPACELESS_RANGES) + "]"
)
_SEA_SPACELESS_RE = re.compile(
    "[" + "".join(
        "\\U%08X-\\U%08X" % (lo, hi) for lo, hi in _SPACELESS_RANGES[:_SEA_RANGE_COUNT]
    ) + "]"
)


def spaceless_only(value: str) -> str:
    """Keep only spaceless-script characters, in order (one C-level pass)."""
    text = str(value or "")
    if text.isascii():
        return ""
    return "".join(_SPACELESS_RE.findall(text))


def has_sea_spaceless(value: str) -> bool:
    """True when the text contains a Thai/Lao/Myanmar/Khmer character."""
    text = str(value or "")
    if text.isascii():
        return False
    return _SEA_SPACELESS_RE.search(text) is not None


@lru_cache(maxsize=4096)
def _contains_spaceless_script(value: str) -> bool:
    text = str(value or "")
    if text.isascii():
        return False
    return _SPACELESS_RE.search(text) is not None


@lru_cache(maxsize=2048)
def _phrase_boundary_pattern(shorter: str) -> "re.Pattern[str]":
    return re.compile(rf"(?<!\w){re.escape(shorter)}(?!\w)")


def _phrase_present(shorter: str, longer: str) -> bool:
    """True when *shorter* occurs in *longer* as a complete token span.

    Spaceless scripts (Thai, CJK, ...) keep raw substring matching:
    there are no word boundaries to split on. Anything else must match on
    token boundaries so "ui" never fires inside "build".
    """
    if not shorter or shorter not in longer:
        return False
    if " " not in shorter and " " not in longer and _contains_spaceless_script(longer):
        return True
    return bool(_phrase_boundary_pattern(shorter).search(longer))


def check_prerequisites(
    skill: SkillRecord,
    available_tools: Iterable[str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Check if all prerequisites (binaries, tools) are satisfied before execution.

    Returns (is_satisfied, missing_list).
    Checks required_binaries using shutil.which (respects PATH and Windows PATHEXT).
    Checks required_tools against available_tools if provided.
    """
    import shutil

    missing: list[str] = []
    for binary in skill.invariants.required_binaries:
        if not shutil.which(binary):
            missing.append(f"binary:{binary}")
    if available_tools is not None:
        avail_norm = {normalize_identifier(t) for t in available_tools}
        for tool in skill.invariants.required_tools:
            if normalize_identifier(tool) not in avail_norm:
                missing.append(f"tool:{tool}")
    return len(missing) == 0, tuple(missing)


def prioritize_diagnostics(diagnostics: Sequence[Diagnostic]) -> list[Diagnostic]:
    """Order diagnostics so critical errors and drift appear before benign aliases."""
    def _rank(item: Diagnostic) -> tuple[int, str, str, str]:
        if item.code == "stub_corrupted":
            prio = 0
        elif item.code == "shadowed_by_root":
            prio = 1
        elif item.code in (
            "invalid_utf8",
            "unreadable_file",
            "unreadable_skill",
            "invalid_frontmatter",
            "contract_parse_failed",
            "unsafe_symlink",
            "unsafe_reparse",
            "skill_too_large",
        ):
            prio = 2
        elif item.code == "alias_skipped":
            prio = 9
        else:
            prio = 5
        return (prio, item.code, item.root_id, item.relative_path)

    return sorted(diagnostics, key=_rank)


def read_hermes_plugin_setting(
    cfg_path: os.PathLike[str] | str,
    plugin_name: str,
    key: str,
) -> Optional[str]:
    """Read a scalar key scoped under ``plugins -> entries -> <plugin> -> settings``."""
    p = pathlib.Path(cfg_path).expanduser()
    if not p.is_file():
        return None
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None

    path_keys = ("plugins", "entries", str(plugin_name), "settings")
    depth = 0
    parent_indents: list[int] = [-1]

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        while depth > 0 and indent <= parent_indents[depth]:
            depth -= 1
            parent_indents.pop()

        if depth < len(path_keys):
            target_prefix = f"{path_keys[depth]}:"
            if stripped.startswith(target_prefix) and (
                len(stripped) == len(target_prefix) or stripped[len(target_prefix)].isspace()
            ):
                if indent > parent_indents[-1]:
                    depth += 1
                    parent_indents.append(indent)
            continue

        # Inside plugins -> entries -> plugin_name -> settings
        if ":" in stripped:
            k_part, _, v_part = stripped.partition(":")
            if k_part.strip() == key:
                val = v_part.split("#", 1)[0].strip().strip('"\'')
                return val
    return None
