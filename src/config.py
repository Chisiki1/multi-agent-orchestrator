"""Configuration layer for the reference orchestrator.

Everything environment-specific in a real deployment -- base directories,
seat commands, vocabularies, approval markers, forbidden environment
variables, lesson-template signatures -- is read through this module so the
mechanism code never hard-codes a machine, an account, or a product.

A config is a JSON (or YAML, if PyYAML is present) file.  Every field has a
neutral default, so the code runs with no config file at all (the examples
do exactly that, with mock seats).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SeatConfig:
    """One seat: a role name plus how to drive it.

    ``kind`` is ``"acp"`` (an external agent process speaking the Agent
    Client Protocol), ``"command"`` (any CLI invoked with a prompt), or
    ``"mock"`` (in-process scripted seat, used by the examples/tests).
    """
    name: str
    kind: str = "mock"
    command: list[str] = field(default_factory=list)
    env_allowlist: list[str] = field(default_factory=list)
    env_denylist: list[str] = field(default_factory=list)


@dataclass
class OrchestratorConfig:
    # -- directories ------------------------------------------------------
    base_dir: Path = field(default_factory=lambda: Path.cwd() / "orchestrator-data")
    # -- seats ------------------------------------------------------------
    seats: dict[str, SeatConfig] = field(default_factory=dict)
    # stage -> seat name.  The stage vocabulary itself is fixed by the graph.
    # The shipped assignment below is a fictional example: which stages
    # share a seat is a deployment decision, so set it in your own config.
    stage_seat: dict[str, str] = field(default_factory=lambda: {
        "organize": "organizer", "design": "designer",
        "implement": "implementer", "review": "reviewer",
        "design_view_1": "designer", "design_view_2": "reviewer",
        "coverage_note": "designer",
    })
    # -- vocabularies -------------------------------------------------------
    unit_types: tuple[str, ...] = ("research", "feature", "bugfix", "smoke",
                                   "ops", "refactor")
    legacy_unit_type_map: dict[str, str] = field(default_factory=dict)
    # Markers that make an order an "external send" unit (approval stop).
    approval_markers: tuple[str, ...] = ("send", "publish", "post to",
                                         "dispatch", "outbox", "email")
    approve_words: tuple[str, ...] = ("ok", "okay", "yes", "approve", "go")
    deny_words: tuple[str, ...] = ("no", "deny", "reject", "stop", "cancel")
    # Environment variables never passed to a seat process, on top of the
    # allowlist: credential-shaped names of whatever tools you run.
    forbidden_env: tuple[str, ...] = ()
    # Known boilerplate lesson signatures for the proposer gate: the fixed
    # sentences the drafting gate must reject.  Ships empty; a deployment
    # registers its own signatures in its config.
    template_signatures: list[dict] = field(default_factory=list)
    # Implementation producer profiles: a stage plan picks one; the profile
    # decides which seat implements.  First entry is the default.
    producers: tuple[str, ...] = ("default", "deep-work")
    producer_seat: dict[str, str] = field(default_factory=lambda: {
        "default": "implementer", "deep-work": "reviewer"})
    # Order in which seats are tried when delegating external lookups.
    seat_priority: tuple[str, ...] = ("implementer", "designer", "organizer")
    # Name of the shared directory used by the deliverable fallback
    # (bare filenames next to this name resolve under base_dir).
    shared_dir_name: str = "shared"
    # Verbs that mark a mentioned path as a creation target.
    creation_hints: tuple[str, ...] = ("create", "write", "output", "save",
                                       "generate", "produce")
    # Tool names (or transcript title words) that count as web access when
    # grounding external-lookup records.  Tool names belong to the seats a
    # deployment actually runs, so this ships empty: register the names in
    # your config (the configuration example shows the shape).
    web_tool_names: tuple[str, ...] = ()
    # Banner line prefixes emitted by the hosting environment (stripped
    # before judging whether a message is pure resume boilerplate), and
    # the boilerplate template prefixes themselves.  Both are strings the
    # host emits, so they ship empty and are set per deployment.
    host_banner_prefixes: tuple[str, ...] = ()
    resume_boilerplate_prefixes: tuple[str, ...] = ()
    # Extra environment entries applied to every seat process (for example
    # a telemetry opt-out your seat tools honour).  Empty by default; the
    # mechanism code itself injects nothing beyond PATH/HOME/LANG, the
    # seat's allowlist, and explicit per-call extras.
    seat_env_defaults: dict[str, str] = field(default_factory=dict)
    # Trailing marker that separates a host handoff document from the
    # user's actual message at its end (matched case-insensitively).
    handoff_marker: str = "latest message:"
    # -- graph wiring -------------------------------------------------------
    # Per-stage seat-call timeout in seconds.
    stage_timeouts: dict[str, int] = field(default_factory=lambda: {
        "organize": 600, "design": 1200, "implement": 1800, "review": 900,
        "acceptance_check": 900,
    })
    # Changed-lines threshold above which a change plan (>= 2 steps) is
    # required and oversized single-shot changes are sent back to split.
    diff_split_threshold: int = 400
    # How many repair rounds a stage gets to fix an invalid handoff.
    handoff_max_attempts: int = 2
    # Local check command for fast_check / final_check, run in the
    # deliverable directory with "{test}" replaced by the test file name
    # and "{test_module}" by its module name. Empty means structural
    # checks only (files exist and are non-empty).
    fast_check_command: tuple[str, ...] = ("python3", "-m", "pytest", "-q",
                                            "{test}")
    # Optional extra acceptance command (acceptance_check stage), same
    # substitution rules. Empty disables the command part of that stage.
    acceptance_command: tuple[str, ...] = ()
    # Free-text adjudication rulings: a reply that starts with the marker
    # (e.g. "Ruling: send it back to design") is parsed by phrase matching.
    # Map each decision to the phrases that express it in your language.
    ruling_marker: str = "Ruling:"
    ruling_phrases: dict[str, tuple[str, ...]] = field(default_factory=lambda: {
        "continue": ("continue in implement", "back to implement",
                     "resume implementation"),
        "design": ("back to design", "return to design", "redo the design"),
        "organize": ("back to organize", "return to organize",
                     "redo the plan"),
        "abort": ("abort the unit", "cancel the unit", "stop the unit"),
    })
    # Category word that may appear in a free-text ruling to classify it as
    # a test-side defect.
    test_defect_marker: str = "test_defect"
    # Prompt template overrides per stage (str.format placeholders:
    # {work_dir}, {order_path}, {target_path}, {extra}, {lessons},
    # {handoff_block}, {feedback_block}). Empty = built-in English defaults.
    prompt_templates: dict[str, str] = field(default_factory=dict)
    # Unit-type keyword rules for provisional inference: (type, keywords).
    unit_type_keywords: list = field(default_factory=lambda: [
        ("smoke", ["smoke", "end-to-end check"]),
        ("bugfix", ["bug", "fix", "defect"]),
        ("ops", ["deploy", "ops", "maintenance", "rollout"]),
        ("refactor", ["refactor", "restructure"]),
        ("research", ["research", "survey", "compare"]),
    ])

    # -- loading ------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "OrchestratorConfig":
        raw: dict = {}
        if path is None:
            env_path = os.environ.get("ORCHESTRATOR_CONFIG")
            if env_path:
                path = env_path
        if path is not None:
            text = Path(path).read_text(encoding="utf-8")
            if str(path).endswith((".yaml", ".yml")):
                import yaml  # optional dependency, only for YAML configs
                raw = yaml.safe_load(text) or {}
            else:
                raw = json.loads(text)
        cfg = cls()
        if "base_dir" in raw:
            cfg.base_dir = Path(raw["base_dir"]).expanduser()
        for name, spec in (raw.get("seats") or {}).items():
            cfg.seats[name] = SeatConfig(name=name, **spec)
        for key in ("stage_seat", "legacy_unit_type_map"):
            if key in raw:
                setattr(cfg, key, raw[key])
        for key in ("unit_types", "approval_markers", "approve_words",
                    "deny_words", "forbidden_env", "producers",
                    "seat_priority", "creation_hints", "web_tool_names",
                    "host_banner_prefixes", "resume_boilerplate_prefixes",
                    "fast_check_command", "acceptance_command"):
            if key in raw:
                setattr(cfg, key, tuple(raw[key]))
        for key in ("producer_seat", "stage_timeouts", "prompt_templates",
                    "ruling_phrases", "seat_env_defaults"):
            if key in raw:
                setattr(cfg, key, raw[key])
        for key in ("ruling_marker", "test_defect_marker", "handoff_marker"):
            if key in raw:
                setattr(cfg, key, raw[key])
        for key in ("diff_split_threshold", "handoff_max_attempts"):
            if key in raw:
                setattr(cfg, key, int(raw[key]))
        if "shared_dir_name" in raw:
            cfg.shared_dir_name = raw["shared_dir_name"]
        for key in ("template_signatures", "unit_type_keywords"):
            if key in raw:
                setattr(cfg, key, raw[key])
        return cfg

    def seat_for_stage(self, stage: str) -> str:
        return self.stage_seat.get(stage, "")

    def seat(self, name: str) -> SeatConfig:
        return self.seats.get(name) or SeatConfig(name=name, kind="mock")


# Process-wide default, replaced by runner/agent entry points.
_CONFIG: OrchestratorConfig | None = None


def get_config() -> OrchestratorConfig:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = OrchestratorConfig.load()
    return _CONFIG


def set_config(cfg: OrchestratorConfig) -> OrchestratorConfig:
    global _CONFIG
    _CONFIG = cfg
    return cfg
