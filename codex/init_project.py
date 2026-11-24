#!/usr/bin/env python3
"""Plan or create a project from the reviewed, read-only harness templates."""

import argparse
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple, Union


REPOSITORY_ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCE_ROOT = REPOSITORY_ROOT.parent

SOURCE_BY_OUTPUT = {
    "AGENTS.md": "templates/agents.md",
    "REQUIREMENTS.md": "templates/requirements.md",
    "DESIGN.md": "templates/design.md",
    "BACKLOG.md": "templates/backlog.md",
    "TESTS.md": "templates/tests.md",
    "SECURITY.md": "templates/security.md",
    "JOURNAL.md": "templates/journal.md",
}

OUTPUT_ORDER = (
    "AGENTS.md",
    "CLAUDE.md",
    "REQUIREMENTS.md",
    "DESIGN.md",
    "BACKLOG.md",
    "TESTS.md",
    "SECURITY.md",
    "JOURNAL.md",
    ".gitignore",
)

CLAUDE_STUB = "@AGENTS.md\n"

PLACEHOLDER_TOPICS = (
    "project structure and conventions",
    "build, test, and run commands",
    "goals and detailed requirements",
    "architecture, data model, and dependencies",
    "test suites and acceptance criteria",
    "project-specific security rules",
)

GITIGNORE = """# Local harness continuity and scratch data
cache/*

# Local secret files (examples remain shareable)
.env
.env.*
!.env.example

# Common local artifacts
__pycache__/
*.py[cod]
.DS_Store
"""


class ScaffoldError(Exception):
    """Raised when a project cannot be safely planned or created."""


@dataclass(frozen=True)
class ScaffoldPlan:
    """A validated, fully rendered project plan."""

    target: Path
    source_root: Path
    source_commit: str
    files: Mapping[str, str]
    sources: Mapping[str, Path]
    source_hashes: Mapping[str, str]
    target_state: Mapping[str, object]
    inputs: Mapping[str, str]
    placeholders: Tuple[str, ...]
    preview_token: str


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_regular_source(path: Path) -> bytes:
    for component in _path_components(path):
        if component.is_symlink():
            raise ScaffoldError("Refusing symlinked template path component: {}".format(component))
    try:
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode):
            raise ScaffoldError("Template is not a regular file: {}".format(path))
        return path.read_bytes()
    except OSError as exc:
        raise ScaffoldError("Cannot read template {}: {}".format(path, exc))


def _load_sources(
    source_root: Optional[Union[Path, str]],
) -> Tuple[Path, Dict[str, str], Dict[str, Path], Dict[str, str]]:
    unresolved_root = _absolute_path(source_root or DEFAULT_SOURCE_ROOT)
    for component in _path_components(unresolved_root):
        if component.is_symlink():
            raise ScaffoldError("Refusing symlinked template root component: {}".format(component))
    root = unresolved_root.resolve()
    if not root.is_dir():
        raise ScaffoldError("Template root is not a directory: {}".format(root))

    contents: Dict[str, str] = {}
    sources: Dict[str, Path] = {}
    hashes: Dict[str, str] = {}
    for output_name, relative_source in SOURCE_BY_OUTPUT.items():
        source = root / relative_source
        data = _read_regular_source(source)
        try:
            contents[output_name] = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScaffoldError("Template is not UTF-8 text {}: {}".format(source, exc))
        sources[output_name] = source
        hashes[output_name] = _sha256(data)
    return root, contents, sources, hashes


def _git_source_commit(root: Path) -> str:
    try:
        top_level = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ScaffoldError("Cannot identify the template source commit for {}: {}".format(root, exc))
    if Path(top_level).resolve() != root or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
        raise ScaffoldError("Template root is not a Git worktree root with a valid commit: {}".format(root))
    return commit


def _fact(value: str, label: str, single_line: bool = False) -> str:
    value = value.strip()
    if not value:
        raise ScaffoldError("{} must not be empty.".format(label))
    if "\x00" in value:
        raise ScaffoldError("{} must not contain a NUL byte.".format(label))
    if single_line and ("\n" in value or "\r" in value):
        raise ScaffoldError("{} must be a single line.".format(label))
    return value


def _normalized_inputs(name: str, purpose: str, stack: str) -> Dict[str, str]:
    return {
        "name": _fact(name, "Project name", single_line=True),
        "purpose": _fact(purpose, "Project purpose"),
        "stack": _fact(stack, "Project stack"),
    }


def _replace_required(text: str, old: str, new: str, source: str) -> str:
    if old not in text:
        raise ScaffoldError("Expected placeholder {!r} is absent from {}.".format(old, source))
    return text.replace(old, new, 1)


def _render_files(
    templates: Mapping[str, str],
    name: str,
    purpose: str,
    stack: str,
) -> Dict[str, str]:
    inputs = _normalized_inputs(name, purpose, stack)
    name = inputs["name"]
    purpose = inputs["purpose"]
    stack = inputs["stack"]

    rendered = {
        filename: _replace_required(text, "[Project Name]", name, filename)
        for filename, text in templates.items()
    }

    agents = rendered["AGENTS.md"]
    agents = _replace_required(
        agents,
        "[One paragraph: what this project does and who it's for]",
        purpose,
        "templates/agents.md",
    )
    agents = _replace_required(
        agents,
        "[Languages, frameworks, key dependencies]",
        stack,
        "templates/agents.md",
    )
    start_here = """## Start Here
At the start of a work session, read the documents relevant to the task:

- [REQUIREMENTS.md](REQUIREMENTS.md) — problem, scope, and success criteria
- [DESIGN.md](DESIGN.md) — architecture and design decisions
- [JOURNAL.md](JOURNAL.md) — prior decisions, problems, and lessons
- [BACKLOG.md](BACKLOG.md) — current work and later phases
- [TESTS.md](TESTS.md) — validation contract and exact checks
- [SECURITY.md](SECURITY.md) — project-specific security additions

Bracketed prompts remain where initialization did not receive project facts. Fill them in
when those facts are decided; do not guess them.

"""
    marker = "## Project Structure\n"
    if marker not in agents:
        raise ScaffoldError("Expected Project Structure section is absent from templates/agents.md.")
    rendered["AGENTS.md"] = agents.replace(marker, start_here + marker, 1)

    rendered["REQUIREMENTS.md"] = _replace_required(
        rendered["REQUIREMENTS.md"],
        "[What problem does this solve? For whom? Why does it matter?]",
        purpose,
        "templates/requirements.md",
    )

    rendered["BACKLOG.md"] = rendered["BACKLOG.md"].replace(
        "Claude flags in chat", "Agents flag in chat"
    )

    security_marker = "## Project-Specific Security\n"
    security = rendered["SECURITY.md"]
    if security_marker not in security:
        raise ScaffoldError(
            "Expected Project-Specific Security section is absent from templates/security.md."
        )
    project_specific = security.split(security_marker, 1)[1]
    rendered["SECURITY.md"] = (
        "# {} — Security\n\n".format(name)
        + "## Shared Security Baseline\n"
        + "Read and follow the Universal Defaults section of `templates/security.md` in the "
        + "harness repository. For secrets, the active Codex secret-handling overlay takes "
        + "precedence over the shared template's `.env` storage guidance. "
        + "This file records project-specific additions.\n\n"
        + security_marker
        + project_specific
    )

    rendered["CLAUDE.md"] = CLAUDE_STUB

    # The shared baseline is intentionally empty. The generated project needs these
    # portable local exclusions, especially cache/* so exceptions can be added later.
    rendered[".gitignore"] = GITIGNORE

    return {filename: rendered[filename] for filename in OUTPUT_ORDER}


def render_project_files(
    name: str,
    purpose: str,
    stack: str,
    source_root: Optional[Union[Path, str]] = None,
) -> Dict[str, str]:
    """Read the current sources and render all project files in memory."""

    _, templates, _, _ = _load_sources(source_root)
    return _render_files(templates, name, purpose, stack)


def _absolute_path(path: Union[Path, str]) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _path_components(path: Path) -> Sequence[Path]:
    components = []
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        components.append(current)
    return components


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _protected_roots(source_root: Path) -> Tuple[Path, ...]:
    home = Path.home().resolve()
    roots = [
        source_root.resolve(),
        DEFAULT_SOURCE_ROOT.resolve(),
        REPOSITORY_ROOT.resolve(),
        (home / ".claude").resolve(),
        (home / ".codex").resolve(),
        (home / ".agents").resolve(),
    ]
    # Preserve order in diagnostics while removing duplicates.
    return tuple(dict.fromkeys(roots))


def _validate_target(target: Path, source_root: Path) -> Mapping[str, object]:
    if not target.name or target == Path(target.anchor):
        raise ScaffoldError("Target must be a named project directory, not a filesystem root.")

    for component in _path_components(target):
        if component.is_symlink():
            raise ScaffoldError("Refusing symlinked target path component: {}".format(component))

    resolved_target = target.resolve(strict=False)
    for protected in _protected_roots(source_root):
        if _is_within(resolved_target, protected):
            raise ScaffoldError("Target is inside a protected source or global path: {}".format(protected))

    parent = target.parent
    if not parent.exists():
        raise ScaffoldError("Target parent does not exist: {}".format(parent))
    if not parent.is_dir():
        raise ScaffoldError("Target parent is not a directory: {}".format(parent))

    if target.exists():
        if not target.is_dir():
            raise ScaffoldError("Target exists and is not a directory: {}".format(target))
        try:
            first_entry = next(target.iterdir(), None)
        except OSError as exc:
            raise ScaffoldError("Cannot inspect target {}: {}".format(target, exc))
        if first_entry is not None:
            raise ScaffoldError("Target contains existing project contents: {}".format(target))
        try:
            target_stat = target.stat()
        except OSError as exc:
            raise ScaffoldError("Cannot inspect target {}: {}".format(target, exc))
        return {
            "kind": "empty-directory",
            "device": target_stat.st_dev,
            "inode": target_stat.st_ino,
            "mode": stat.S_IMODE(target_stat.st_mode),
            "mtime_ns": target_stat.st_mtime_ns,
            "ctime_ns": target_stat.st_ctime_ns,
        }
    return {"kind": "absent"}


def _content_identity(data: bytes) -> Mapping[str, object]:
    return {"bytes": len(data), "sha256": _sha256(data)}


def _preview_token(
    target: Path,
    source_root: Path,
    source_commit: str,
    source_hashes: Mapping[str, str],
    files: Mapping[str, str],
    inputs: Mapping[str, str],
    target_state: Mapping[str, object],
) -> str:
    source_identities = [
        {
            "output": output_name,
            "source": relative_source,
            "sha256": source_hashes[output_name],
        }
        for output_name, relative_source in SOURCE_BY_OUTPUT.items()
    ]

    input_identities = {
        key: _content_identity(inputs[key].encode("utf-8"))
        for key in ("name", "purpose", "stack")
    }
    output_identities = {
        filename: _content_identity(files[filename].encode("utf-8"))
        for filename in OUTPUT_ORDER
    }
    payload = {
        "schema": 1,
        "target": str(target),
        "target_state": dict(target_state),
        "source_root": str(source_root),
        "source_commit": source_commit,
        "sources": source_identities,
        "inputs": input_identities,
        "outputs": output_identities,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256(encoded)


def _validate_plan_shape(plan: ScaffoldPlan) -> None:
    expected_outputs = set(OUTPUT_ORDER)
    expected_sources = set(SOURCE_BY_OUTPUT)
    if set(plan.files) != expected_outputs:
        raise ScaffoldError("Scaffold plan has missing or unexpected output files.")
    if set(plan.sources) != expected_sources or set(plan.source_hashes) != expected_sources:
        raise ScaffoldError("Scaffold plan has missing or unexpected template sources.")
    if set(plan.inputs) != {"name", "purpose", "stack"}:
        raise ScaffoldError("Scaffold plan has missing or unexpected project inputs.")


def _verify_source_snapshot(plan: ScaffoldPlan) -> None:
    current_commit = _git_source_commit(plan.source_root)
    if current_commit != plan.source_commit:
        raise ScaffoldError(
            "Template source commit changed since preview (expected {}, found {}).".format(
                plan.source_commit, current_commit
            )
        )
    for output_name in SOURCE_BY_OUTPUT:
        source = plan.sources[output_name]
        current_hash = _sha256(_read_regular_source(source))
        expected_hash = plan.source_hashes[output_name]
        if current_hash != expected_hash:
            raise ScaffoldError(
                "Template changed since preview: {} (expected {}, found {}).".format(
                    source, expected_hash, current_hash
                )
            )


def plan_project(
    target: Union[Path, str],
    name: str,
    purpose: str,
    stack: str,
    source_root: Optional[Union[Path, str]] = None,
) -> ScaffoldPlan:
    """Return a validated dry-run plan without changing the target."""

    root, templates, sources, source_hashes = _load_sources(source_root)
    source_commit = _git_source_commit(root)
    target_path = _absolute_path(target)
    target_state = _validate_target(target_path, root)
    inputs = _normalized_inputs(name, purpose, stack)
    files = _render_files(
        templates,
        inputs["name"],
        inputs["purpose"],
        inputs["stack"],
    )
    token = _preview_token(
        target_path,
        root,
        source_commit,
        source_hashes,
        files,
        inputs,
        target_state,
    )
    plan = ScaffoldPlan(
        target_path,
        root,
        source_commit,
        files,
        sources,
        source_hashes,
        target_state,
        inputs,
        PLACEHOLDER_TOPICS,
        token,
    )
    _verify_source_snapshot(plan)
    if _validate_target(target_path, root) != target_state:
        raise ScaffoldError("Target changed while preparing the preview.")
    return plan


def _remove_staging(staging: Path) -> None:
    if staging.exists():
        shutil.rmtree(str(staging))


def apply_project(
    target: Union[Path, str],
    name: str,
    purpose: str,
    stack: str,
    source_root: Optional[Union[Path, str]] = None,
    preview_token: Optional[str] = None,
) -> ScaffoldPlan:
    """Create a project only when the current plan matches a reviewed preview token."""

    if preview_token is None:
        raise ScaffoldError("A preview token is required. Run the dry-run command first.")
    if not re.fullmatch(r"[0-9a-f]{64}", preview_token):
        raise ScaffoldError("Preview token must be a 64-character lowercase SHA-256 digest.")
    plan = plan_project(target, name, purpose, stack, source_root)
    if not hmac.compare_digest(plan.preview_token, preview_token):
        raise ScaffoldError(
            "Preview token does not match the current source, inputs, output, or target state. "
            "Run the dry-run command again."
        )
    return apply_plan(plan)


def apply_plan(plan: ScaffoldPlan) -> ScaffoldPlan:
    """Transactionally install a previously prepared and still-current plan."""

    _validate_plan_shape(plan)
    _verify_source_snapshot(plan)
    expected_token = _preview_token(
        plan.target,
        plan.source_root,
        plan.source_commit,
        plan.source_hashes,
        plan.files,
        plan.inputs,
        plan.target_state,
    )
    if not hmac.compare_digest(expected_token, plan.preview_token):
        raise ScaffoldError("Scaffold plan contents do not match its preview token.")
    if _validate_target(plan.target, plan.source_root) != plan.target_state:
        raise ScaffoldError("Target changed since preview: {}".format(plan.target))
    try:
        staging = Path(
            tempfile.mkdtemp(
                prefix=".{}.init-".format(plan.target.name), dir=str(plan.target.parent)
            )
        )
    except OSError as exc:
        raise ScaffoldError("Cannot create project staging directory: {}".format(exc))
    removed_empty_target = False
    try:
        for filename in OUTPUT_ORDER:
            content = plan.files[filename]
            destination = staging / filename
            with destination.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)

        # Recheck after staging. Source or target drift invalidates the reviewed preview.
        _verify_source_snapshot(plan)
        target_state = _validate_target(plan.target, plan.source_root)
        if target_state != plan.target_state:
            raise ScaffoldError("Target changed since preview: {}".format(plan.target))
        if target_state["kind"] == "empty-directory":
            os.rmdir(str(plan.target))
            removed_empty_target = True
        os.rename(str(staging), str(plan.target))
    except (OSError, ScaffoldError) as exc:
        recovery_error = None
        try:
            _remove_staging(staging)
            if removed_empty_target and not plan.target.exists():
                plan.target.mkdir()
        except OSError as recovery_exc:
            recovery_error = recovery_exc
        message = "Project creation failed; no project files were installed: {}".format(exc)
        if recovery_error is not None:
            message += ". Empty-target recovery also failed: {}".format(recovery_error)
        raise ScaffoldError(message)
    return plan


def _print_plan(plan: ScaffoldPlan, applied: bool) -> None:
    heading = "Created project files:" if applied else "Proposed project file mapping (dry run):"
    print(heading)
    for filename in OUTPUT_ORDER:
        if filename in plan.sources:
            origin = str(plan.sources[filename])
        elif filename == "CLAUDE.md":
            origin = "generated one-line @AGENTS.md import"
        else:
            origin = "generated local safety exclusions"
        print("  {} <- {}".format(plan.target / filename, origin))
    print("Unfilled placeholders: {}.".format("; ".join(plan.placeholders)))
    if not applied:
        command = [
            "python3",
            str(Path(__file__).resolve()),
            str(plan.target),
            "--name",
            plan.inputs["name"],
            "--purpose",
            plan.inputs["purpose"],
            "--stack",
            plan.inputs["stack"],
            "--apply",
            "--preview-token",
            plan.preview_token,
        ]
        print("Source commit: {}".format(plan.source_commit))
        print("Preview token: {}".format(plan.preview_token))
        print("No files changed. Apply this exact reviewed preview with:")
        print("  {}".format(" ".join(shlex.quote(part) for part in command)))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="new or empty project directory")
    parser.add_argument("--name", required=True, help="project display name")
    parser.add_argument("--purpose", required=True, help="what the project does and who it serves")
    parser.add_argument("--stack", required=True, help="languages, frameworks, and key dependencies")
    parser.add_argument("--apply", action="store_true", help="create the planned files")
    parser.add_argument(
        "--preview-token",
        help="SHA-256 token printed by the matching dry run (required with --apply)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.apply:
            plan = apply_project(
                args.target,
                args.name,
                args.purpose,
                args.stack,
                preview_token=args.preview_token,
            )
            _print_plan(plan, applied=True)
        else:
            if args.preview_token is not None:
                raise ScaffoldError("--preview-token may only be used with --apply.")
            plan = plan_project(args.target, args.name, args.purpose, args.stack)
            _print_plan(plan, applied=False)
    except ScaffoldError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
