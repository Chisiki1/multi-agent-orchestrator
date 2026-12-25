"""Deterministic intake classification.

This is intentionally NOT a model router.  It only selects a workflow template
(and how deep to run it) from the request text.  If the host supplies an
explicit work_kind/size, the host's structured value is validated and used.
"""
from __future__ import annotations

import re

from .models import TaskSize, WorkKind

_WORK_KIND_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    (WorkKind.INVESTIGATION.value, (
        "調査", "調べて", "調べる", "研究", "リサーチ", "分析", "比較して", "比較する",
        "なぜ", "原因を", "find out", "investigate", "research", "survey",
        "explore", "compare", "what is", "why is",
    )),
    (WorkKind.REVIEW.value, (
        "レビュー", "査読", "監査", "レビューして", "review", "audit",
        "点検", "評価して", "評価する",
    )),
    (WorkKind.OPERATION.value, (
        "デプロイ", "移行", "マイグレーション", "運用", "設定変更", "再起動",
        "deploy", "migrate", "migration", "operate", "runbook", "rollout",
    )),
    (WorkKind.DOCUMENT.value, (
        "文書", "記事", "ドキュメント", "レポートを書", "報告書", "書いて",
        "write a document", "write a report", "documentation", "draft a report",
    )),
    (WorkKind.IMPLEMENTATION.value, (
        "実装", "修正", "直して", "バグ", "機能追加", "リファクタ", "作って",
        "fix", "implement", "feature", "refactor", "bug", "patch",
        "build", "develop",
    )),
]

_LARGE_HINTS = ("大規模", "全体", "全面的", "リファクタ", "複数ファイル", "アーキテクチャ",
                "large", "whole repository", "architecture", "migration")
_SMALL_HINTS = ("小さな", "軽微", "一行", "タイポ", "small", "tiny", "one-line")


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in words)


def classify_work_kind(text: str) -> str:
    """Return one of WorkKind values using deterministic keyword rules.

    Investigation has priority only when an implementation verb is absent.
    A mixed request is classified as implementation; the planner is expected
    to split it into an investigation unit followed by an implementation unit.
    """
    lowered = text.lower()
    has_impl = _has_any(lowered, _WORK_KIND_PATTERNS[-1][1])
    for kind, words in _WORK_KIND_PATTERNS:
        if kind == WorkKind.IMPLEMENTATION.value:
            continue
        if _has_any(lowered, words):
            if kind == WorkKind.INVESTIGATION.value and has_impl:
                return WorkKind.IMPLEMENTATION.value
            return kind
    return WorkKind.IMPLEMENTATION.value


def classify_size(text: str, acceptance_criteria: list[str] | None = None,
                  allowed_paths: list[str] | None = None) -> str:
    lowered = text.lower()
    if _has_any(lowered, _LARGE_HINTS):
        return TaskSize.LARGE.value
    if _has_any(lowered, _SMALL_HINTS):
        return TaskSize.SMALL.value
    if allowed_paths and len(allowed_paths) > 4:
        return TaskSize.LARGE.value
    if acceptance_criteria and len(acceptance_criteria) > 6:
        return TaskSize.NORMAL.value
    return TaskSize.NORMAL.value


def classify_request(text: str, acceptance_criteria: list[str] | None = None,
                     allowed_paths: list[str] | None = None) -> dict:
    """Return the small typed TaskClass used by the workflow selector."""
    kind = classify_work_kind(text)
    size = classify_size(text, acceptance_criteria, allowed_paths)
    return {
        "work_kind": kind,
        "size": size,
        "method": "deterministic_rules",
    }
