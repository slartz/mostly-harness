"""Canonical Codex harness model mapping and rendered configuration."""

from dataclasses import dataclass
import json
from typing import Dict, Mapping, Optional


@dataclass(frozen=True)
class RoleModel:
    model: str
    reasoning_effort: str


ROLE_MODELS: Mapping[str, RoleModel] = {
    "planner": RoleModel("gpt-6.2-astra", "high"),
    "executor": RoleModel("gpt-6.2-sol", "high"),
    "summarizer": RoleModel("gpt-6.1-terra", "high"),
}

DEFAULT_MODEL = ROLE_MODELS["planner"].model
DEFAULT_REASONING_EFFORT = ROLE_MODELS["planner"].reasoning_effort

_ROLE_FILES = {
    "planner": {
        "filename": "harness-planner.toml",
        "name": "harness-planner",
        "description": (
            "Bounded architecture, difficult diagnosis, or independent judgment of "
            "other agents' work."
        ),
        "sandbox_mode": "read-only",
        "developer_instructions": """Follow the applicable harness instructions and the parent's self-contained brief.
Return evidence, alternatives, uncertainties and a concrete recommendation.
Do not implement, commit, deploy, or edit project records. Treat review as independent
judgment; verify claims against the actual artifacts. End with a rough context-health
estimate and identify stale inputs. Report adjacent problems without expanding scope.
""",
    },
    "executor": {
        "filename": "harness-builder.toml",
        "name": "harness-builder",
        "description": (
            "Execute a bounded approved specification, normal fix, test task, or "
            "research sweep."
        ),
        "sandbox_mode": None,
        "developer_instructions": """Follow the applicable harness instructions and the parent's self-contained brief.
Work only on the named owned files and agreed contract. Report missing contracts
and adjacent issues. Do not install, change permissions, commit, push, deploy,
or edit JOURNAL/BACKLOG. Inherit the parent's sandbox; this role grants no extra access.
Return changed files, exact validation commands and outcomes, remaining risks,
and a rough context-health estimate. Do not claim your own acceptance is independent review.
""",
    },
    "summarizer": {
        "filename": "harness-summarizer.toml",
        "name": "harness-summarizer",
        "description": (
            "Produce nuanced summaries and synthesize supplied evidence with source "
            "references."
        ),
        "sandbox_mode": "read-only",
        "developer_instructions": """Follow the applicable harness instructions and the parent's self-contained brief.
Summarize only the authorized inputs; preserve constraints, decisions and uncertainty.
Distinguish source facts from inference. Do not invent missing context or perform
implementation. Reconcile related evidence, preserve important nuance and flag
unresolved conflicts or missing evidence instead of guessing. Return source
references, omitted/unclear material and a rough context-health estimate.
""",
    },
}


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_role_file(role: str) -> str:
    metadata = _ROLE_FILES[role]
    model = ROLE_MODELS[role]
    sandbox_mode: Optional[str] = metadata["sandbox_mode"]
    lines = [
        "# Generated from codex/model_contract.py; do not edit by hand.",
        f"name = {_toml_string(metadata['name'])}",
        f"description = {_toml_string(metadata['description'])}",
        f"model = {_toml_string(model.model)}",
        f"model_reasoning_effort = {_toml_string(model.reasoning_effort)}",
    ]
    if sandbox_mode is not None:
        lines.append(f"sandbox_mode = {_toml_string(sandbox_mode)}")
    lines.extend(
        [
            'developer_instructions = """',
            metadata["developer_instructions"].rstrip("\n"),
            '"""',
        ]
    )
    return "\n".join(lines) + "\n"


def render_role_files() -> Dict[str, str]:
    """Render all reviewed role files, keyed by destination filename."""
    return {
        metadata["filename"]: _render_role_file(role)
        for role, metadata in _ROLE_FILES.items()
    }


def render_config_fragment() -> str:
    """Render the selected global config keys managed by the harness."""
    return f'''# Generated from codex/model_contract.py; do not edit by hand.
# Merge selected keys; never replace the existing config.toml.
model = {_toml_string(DEFAULT_MODEL)}
model_reasoning_effort = {_toml_string(DEFAULT_REASONING_EFFORT)}

[agents]
enabled = true
max_concurrent_threads_per_session = 3

# Concrete role model/effort defaults are rendered from the same reviewed mapping.
# Do not add permission globs, credentials, MCP env, or imported history.
'''
