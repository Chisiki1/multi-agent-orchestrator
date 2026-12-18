"""Time accounting and efficiency measurement for one work unit.

This module turns a unit's stage events into mechanical aggregates that a
closure record can carry verbatim.  It is pure standard library and has no
side effects: every function takes plain dictionaries and returns plain
dictionaries, so the caller decides where the results are recorded.

Event form (the general form used by this implementation's state and
records).  Each event is a dict with:

- ``stage``: the stage the event belongs to (required);
- ``seat``: the seat that owned the stage for this event (optional; the
  stage name is used as the seat key when absent);
- ``kind``: one of ``start``, ``end``, ``rejection`` (a remand back to the
  stage), ``fallback`` (the seat chain advanced to a fallback route),
  ``resume`` (the stage was resumed), or ``unchanged`` (a round trip that
  produced no change).  The aliases ``event`` / ``type`` are accepted for
  the kind field, and the graph's timeline spellings ``stage_start`` /
  ``stage_end`` are normalized to ``start`` / ``end``;
- ``at``: a numeric timestamp (the alias ``t`` is accepted).  A stage's
  duration is measured from a ``start`` event to its matching ``end``
  event; an ``end`` event (or a bare cost event) may instead carry an
  explicit ``seconds`` value, which wins over the timestamp difference;
- ``reason``: for a rejection, its reason class or category (the aliases
  ``reason_class`` / ``reason_category`` are accepted);
- ``changed``: for an ``end`` event, ``False`` marks the completed segment
  as a round trip that produced no change.

A bare event with ``seconds`` and no kind is treated as one completed
segment (the per-stage cost entries of a closure record have this shape).

Aggregates produced here:

- :func:`summarize_time_accounting` -- per-stage durations, rejection
  counts broken down by reason, and the rework ratio (the share of the
  total duration spent re-doing a stage after it was rejected);
- :func:`detect_efficiency` -- a verdict (``ok`` / ``capture``) over an
  accounting summary, with capture records shaped so the caller can feed
  them to the self-improvement capture flow;
- :func:`summarize_seat_performance` -- per-seat measured performance
  (assignments, rejections received, unchanged round trips, fallbacks),
  with capture records for seats whose measured performance shows a
  repeated no-change pattern.
"""
from __future__ import annotations

_KIND_ALIASES = {
    "stage_start": "start",
    "stage_end": "end",
    "remand": "rejection",
    "rejected": "rejection",
    "unchanged_roundtrip": "unchanged",
    "no_change": "unchanged",
}

_KINDS = {"start", "end", "rejection", "fallback", "resume", "unchanged"}


def _kind(event: dict) -> str | None:
    raw = event.get("kind") or event.get("event") or event.get("type")
    if raw is None:
        return None
    kind = _KIND_ALIASES.get(str(raw), str(raw))
    return kind if kind in _KINDS else None


def _at(event: dict):
    for key in ("at", "t"):
        value = event.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _seconds(event: dict):
    value = event.get("seconds")
    return float(value) if isinstance(value, (int, float)) else None


def _reason(event: dict):
    for key in ("reason", "reason_class", "reason_category"):
        value = event.get(key)
        if value:
            return str(value)
    return None


def _segments(events: list) -> list[dict]:
    """Fold raw events into completed stage segments plus event tallies.

    Returns one dict per completed segment:
    ``{"stage", "seat", "seconds", "after_rejection", "unchanged"}``.
    A segment is *after rejection* when a rejection for its stage was seen
    before the segment started; its duration is then rework.
    """
    segments: list[dict] = []
    open_starts: dict[str, list[dict]] = {}
    rejected_stages: set[str] = set()
    for event in events or []:
        if not isinstance(event, dict):
            continue
        stage = event.get("stage")
        if not stage:
            continue
        stage = str(stage)
        seat = str(event.get("seat") or stage)
        kind = _kind(event)
        if kind == "rejection":
            rejected_stages.add(stage)
            continue
        if kind == "start":
            open_starts.setdefault(stage, []).append(
                {"seat": seat, "at": _at(event),
                 "after_rejection": stage in rejected_stages})
            continue
        if kind == "end" or (kind is None and _seconds(event) is not None):
            seconds = _seconds(event)
            started = None
            if open_starts.get(stage):
                started = open_starts[stage].pop(0)
            if seconds is None:
                if started is not None and started["at"] is not None \
                        and _at(event) is not None:
                    seconds = max(0.0, _at(event) - started["at"])
                else:
                    seconds = 0.0
            segments.append({
                "stage": stage,
                "seat": (started or {}).get("seat", seat),
                "seconds": round(float(seconds), 3),
                "after_rejection": bool(
                    (started or {}).get("after_rejection",
                                        stage in rejected_stages)),
                "unchanged": event.get("changed") is False,
            })
            continue
        # Other kinds (fallback / resume / unchanged) carry no duration;
        # they are tallied by the callers that need them.
    return segments


def _tally(events: list, kind: str) -> list[dict]:
    return [e for e in events or []
            if isinstance(e, dict) and e.get("stage") and _kind(e) == kind]


def summarize_time_accounting(events: list) -> dict:
    """Aggregate a unit's stage events into a closure-ready summary.

    The result is a plain dict meant to be embedded in a closure record
    as-is (for example under an ``accounting`` key).
    """
    segments = _segments(events)
    rejections = _tally(events, "rejection")
    fallbacks = _tally(events, "fallback")
    resumes = _tally(events, "resume")
    unchanged = _tally(events, "unchanged")

    per_stage: dict[str, dict] = {}

    def row(stage: str, seat: str) -> dict:
        if stage not in per_stage:
            per_stage[stage] = {
                "stage": stage, "seat": seat, "seconds": 0.0,
                "segments": 0, "rejections": 0, "fallbacks": 0,
                "resumes": 0, "unchanged_roundtrips": 0,
                "rework_seconds": 0.0}
        return per_stage[stage]

    for seg in segments:
        r = row(seg["stage"], seg["seat"])
        r["seconds"] = round(r["seconds"] + seg["seconds"], 3)
        r["segments"] += 1
        if seg["after_rejection"]:
            r["rework_seconds"] = round(r["rework_seconds"] + seg["seconds"], 3)
        if seg["unchanged"]:
            r["unchanged_roundtrips"] += 1
    by_reason: dict[str, int] = {}
    for e in rejections:
        r = row(str(e["stage"]), str(e.get("seat") or e["stage"]))
        r["rejections"] += 1
        reason = _reason(e) or "unspecified"
        by_reason[reason] = by_reason.get(reason, 0) + 1
    for e in fallbacks:
        row(str(e["stage"]), str(e.get("seat") or e["stage"]))["fallbacks"] += 1
    for e in resumes:
        row(str(e["stage"]), str(e.get("seat") or e["stage"]))["resumes"] += 1
    for e in unchanged:
        row(str(e["stage"]), str(e.get("seat") or e["stage"]))[
            "unchanged_roundtrips"] += 1

    total_seconds = round(sum(s["seconds"] for s in segments), 3)
    rework_seconds = round(sum(s["seconds"] for s in segments
                               if s["after_rejection"]), 3)
    return {
        "per_stage": list(per_stage.values()),
        "total_seconds": total_seconds,
        "rejections": {
            "total": len(rejections),
            "by_reason": dict(sorted(by_reason.items())),
            "by_stage": {r["stage"]: r["rejections"]
                         for r in per_stage.values() if r["rejections"]},
        },
        "fallbacks": len(fallbacks),
        "resumes": len(resumes),
        "unchanged_roundtrips": sum(r["unchanged_roundtrips"]
                                    for r in per_stage.values()),
        "rework": {
            "seconds": rework_seconds,
            "ratio": round(rework_seconds / total_seconds, 6)
                     if total_seconds > 0 else 0.0,
        },
    }


#: Neutral default thresholds for :func:`detect_efficiency`.  A finding is
#: raised only when a measured value clearly exceeds its threshold; the
#: caller may pass any subset of these keys to tune the judgment.
DEFAULT_EFFICIENCY_THRESHOLDS = {
    "max_rework_ratio": 0.5,
    "max_unchanged_roundtrips": 1,
    "max_stage_share": 0.8,
}


def _capture_record(kind: str, condition: str, action: str, reason: str,
                    metrics: dict) -> dict:
    """A capture record in the shape the self-improvement flow consumes:
    a rule-form lesson candidate (condition / action / reason) plus the
    measured metrics that ground it.  The caller adds the unit source and
    unit types when it hands the record to the capture/proposal flow."""
    return {"kind": kind, "condition": condition, "action": action,
            "reason": reason, "metrics": metrics}


def detect_efficiency(summary: dict, thresholds: dict | None = None) -> dict:
    """Judge an accounting summary: ``ok`` or ``capture`` for improvement.

    ``thresholds`` overrides any subset of
    :data:`DEFAULT_EFFICIENCY_THRESHOLDS`.  Returns
    ``{"verdict", "findings", "captures"}`` where each finding names the
    measured value and the threshold it exceeded, and each capture is a
    record shaped for the self-improvement capture flow.
    """
    th = {**DEFAULT_EFFICIENCY_THRESHOLDS, **(thresholds or {})}
    findings: list[dict] = []
    captures: list[dict] = []

    rework = (summary or {}).get("rework") or {}
    ratio = float(rework.get("ratio") or 0.0)
    if ratio > float(th["max_rework_ratio"]):
        findings.append({"check": "rework_ratio", "value": ratio,
                         "threshold": th["max_rework_ratio"]})
        captures.append(_capture_record(
            "efficiency",
            "the rework ratio of a unit exceeds the configured threshold",
            "capture the unit's rejection pattern for improvement review",
            "measured rework dominates the unit's total duration",
            {"rework_ratio": ratio, "rework_seconds": rework.get("seconds"),
             "total_seconds": (summary or {}).get("total_seconds")}))

    unchanged = int((summary or {}).get("unchanged_roundtrips") or 0)
    if unchanged > int(th["max_unchanged_roundtrips"]):
        findings.append({"check": "unchanged_roundtrips", "value": unchanged,
                         "threshold": th["max_unchanged_roundtrips"]})
        captures.append(_capture_record(
            "efficiency",
            "a unit repeats round trips that produce no change",
            "capture the no-change pattern for improvement review",
            "unchanged round trips consume duration without progress",
            {"unchanged_roundtrips": unchanged}))

    total = float((summary or {}).get("total_seconds") or 0.0)
    if total > 0:
        for row in (summary or {}).get("per_stage") or []:
            share = float(row.get("seconds") or 0.0) / total
            if share > float(th["max_stage_share"]) and len(
                    (summary or {}).get("per_stage") or []) > 1:
                findings.append({"check": "stage_share",
                                 "stage": row.get("stage"),
                                 "value": round(share, 6),
                                 "threshold": th["max_stage_share"]})
                captures.append(_capture_record(
                    "efficiency",
                    "one stage dominates a unit's total duration",
                    "capture the skewed stage for improvement review",
                    "duration is concentrated in a single stage",
                    {"stage": row.get("stage"),
                     "stage_share": round(share, 6)}))

    return {"verdict": "capture" if findings else "ok",
            "findings": findings, "captures": captures}


#: Neutral default thresholds for the per-seat judgment in
#: :func:`summarize_seat_performance`.
DEFAULT_SEAT_THRESHOLDS = {
    "max_unchanged_roundtrips": 1,
}


def summarize_seat_performance(events: list,
                               thresholds: dict | None = None) -> dict:
    """Aggregate stage events per seat (a seat is keyed by its stage when
    an event names no seat).

    Returns ``{"by_seat": [...], "captures": [...]}``.  A seat whose
    unchanged round trips exceed the threshold is judged as not bringing
    its capability to bear on those round trips, and one capture record
    per such seat is returned in the same shape as
    :func:`detect_efficiency`'s captures.
    """
    th = {**DEFAULT_SEAT_THRESHOLDS, **(thresholds or {})}
    segments = _segments(events)
    by_seat: dict[str, dict] = {}

    def row(event: dict) -> dict:
        seat = str(event.get("seat") or event["stage"])
        if seat not in by_seat:
            by_seat[seat] = {"seat": seat, "stages": [], "assignments": 0,
                             "seconds": 0.0, "rejections_received": 0,
                             "unchanged_roundtrips": 0, "fallbacks": 0,
                             "resumes": 0}
        r = by_seat[seat]
        stage = str(event["stage"])
        if stage not in r["stages"]:
            r["stages"].append(stage)
        return r

    for seg in segments:
        r = row({"seat": seg["seat"], "stage": seg["stage"]})
        r["assignments"] += 1
        r["seconds"] = round(r["seconds"] + seg["seconds"], 3)
        if seg["unchanged"]:
            r["unchanged_roundtrips"] += 1
    for kind, field in (("rejection", "rejections_received"),
                        ("fallback", "fallbacks"),
                        ("resume", "resumes"),
                        ("unchanged", "unchanged_roundtrips")):
        for e in _tally(events, kind):
            row(e)[field] += 1

    captures: list[dict] = []
    for r in by_seat.values():
        if r["unchanged_roundtrips"] > int(th["max_unchanged_roundtrips"]):
            captures.append(_capture_record(
                "seat_performance",
                "a seat repeats round trips that produce no change",
                "capture the seat's no-change pattern for improvement review",
                "measured performance shows repeated unchanged round trips",
                {"seat": r["seat"], "stages": list(r["stages"]),
                 "unchanged_roundtrips": r["unchanged_roundtrips"],
                 "assignments": r["assignments"]}))
    return {"by_seat": list(by_seat.values()), "captures": captures}
