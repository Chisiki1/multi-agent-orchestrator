"""Interrupt plumbing between the graph and the layer that talks to a human.

The graph stops in exactly two ways: an **approval** interrupt (an external
send needs a yes/no) and an **adjudication** interrupt (a seat's structured
objection, or an escalated recurring failure, needs a ruling). The graph
itself never talks to the human; this module owns everything around the
stop:

* the persisted representation of a pending stop on a session entry
  (``pending``, ``pending_kind``, the payload, and the pending id);
* reading the pending interrupt back out of the checkpoint database
  (read-only) when the session record and the graph disagree;
* formatting the question for the human, with the id they must quote;
* parsing the human's reply — strictly: an ``APPROVE <id>`` / ``DENY <id>``
  token or an ``ADJUDICATE <id> <decision>`` token whose id matches the
  pending one. A reply that names a different id, or no id, never resumes
  anything. Adjudications additionally accept a free-text ruling that
  starts with the configured marker and unambiguously names one decision
  through the configured phrase table;
* extracting the user's actual message from host prompt wrappers, so
  history text (which may contain old APPROVE lines) is never matched
  against a pending stop.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from config import get_config

TOKEN_RE = re.compile(r"(?i)\b(APPROVE|DENY)\s+(APR-[0-9A-Za-z-]+)\b")
ADJ_TOKEN_RE = re.compile(
    r"(?i)\bADJUDICATE\s+(RUL-[0-9A-Za-z-]+)\s+(continue|design|organize|abort)\b")
ADJ_ID_RE = re.compile(r"\bRUL-[0-9A-Za-z-]+\b")


def log(msg: str) -> None:
    import sys
    import time
    sys.stderr.write(f"[interrupts {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------
# host prompt wrappers
# --------------------------------------------------------------------------

#: The preferred wrapper: hosts that embed the user's request in a tagged
#: block get exactly that block back. Everything else is stripped by the
#: fallback rules in :func:`extract_user_text`.
_USER_REQUEST_RE = re.compile(r"<user_request>(.*?)</user_request>", re.S)
_INSTRUCTIONS_RE = re.compile(
    r"<host_instructions>.*?</host_instructions>", re.S)
# Example wrapper formats a host might inject around the user's text.
# These are illustrative: adapt the tag names to your own host.
_WRAPPER_RES = (
    re.compile(r"<runtime_context>.*?</runtime_context>", re.S),
    re.compile(r"<link_context>.*?</link_context>", re.S),
)


def extract_user_text(raw: str) -> str:
    """Strip host prompt wrappers; plain text passes through unchanged.

    Preferred: a ``<user_request>...</user_request>`` block. Fallback:
    remove the injected ``<host_instructions>`` block and the runtime /
    linking wrappers.
    """
    match = _USER_REQUEST_RE.search(raw or "")
    if match:
        text = match.group(1)
    else:
        text = _INSTRUCTIONS_RE.sub("", raw or "")
        if "<host_instructions>" in text:
            parts = text.split("</host_instructions>")
            if len(parts) > 1:
                text = parts[-1]
    for wrapper_re in _WRAPPER_RES:
        text = wrapper_re.sub("", text)
    return text.strip()


def extract_text(prompt) -> str:
    """Flatten an ACP-style prompt (content blocks) to the user's text."""
    chunks = []
    for block in prompt or []:
        t = getattr(block, "text", None)
        if t is None and isinstance(block, dict):
            t = block.get("text")
        if t:
            chunks.append(t)
    return extract_user_text("\n".join(chunks))


def actual_user_message(text: str) -> str:
    """Return the user's actual utterance from a context-handoff document.

    Some hosts restart a session with a long handoff document that ends
    with a marker line (configured as ``handoff_marker``) followed by the
    real message. The history may contain old APPROVE/DENY lines, so only
    this trailing part is used for reply matching.
    """
    marker = get_config().handoff_marker
    ms = list(re.finditer(re.escape(marker), text or "", re.I))
    if ms:
        return text[ms[-1].end():].strip()
    return (text or "").strip()


# --------------------------------------------------------------------------
# pending representation on session entries
# --------------------------------------------------------------------------

def pending_kind(entry: dict) -> str | None:
    """Which kind of stop a session entry is waiting on, if any."""
    if not entry or not entry.get("pending"):
        return None
    kind = entry.get("pending_kind")
    if kind:
        return kind
    if entry.get("approval_payload"):
        return "approval"
    if entry.get("adjudication_payload"):
        return "adjudication"
    return None


def find_pending(sessions: dict, cid: str):
    """Find the session entry waiting on approval id ``cid``."""
    for sid, e in sessions.items():
        if e.get("pending") and str(e.get("pending_approval_id")) == str(cid):
            return sid, e
    return None, None


def find_pending_adjudication(sessions: dict, cid: str):
    """Find the session entry waiting on adjudication id ``cid``."""
    for sid, e in sessions.items():
        if not e.get("pending"):
            continue
        if pending_kind(e) != "adjudication":
            continue
        found = e.get("pending_adjudication_id") \
            or (e.get("adjudication_payload") or {}).get("adjudication_id")
        if str(found) == str(cid):
            return sid, e
    return None, None


def outcome_from_entry(e: dict) -> dict:
    """The outcome a finished-or-waiting session entry reports upward."""
    if e.get("pending"):
        kind = pending_kind(e)
        if kind == "adjudication":
            payload = e.get("adjudication_payload")
            if not payload:
                return {"status": "error",
                        "error": "adjudication payload missing for pending unit"}
            return {"status": "interrupted", "adjudication": payload,
                    "unit_id": e.get("unit_id")}
        payload = e.get("approval_payload")
        if not payload:
            return {"status": "error",
                    "error": "approval payload missing for pending unit"}
        return {"status": "interrupted", "approval": payload,
                "unit_id": e.get("unit_id")}
    return {"status": "completed", "result": e.get("last_result"),
            "unit_id": e.get("unit_id"),
            "approval_decision": e.get("approval_decision")}


# --------------------------------------------------------------------------
# reading the pending interrupt back from the checkpoint DB
# --------------------------------------------------------------------------

def load_pending_interrupt(db_path: Path, thread_id: str) -> dict | None:
    """Read the first pending ``__interrupt__`` value for a thread (read-only).

    Used to recover the payload of a stop whose session entry was written by
    an older process or lost its payload fields.
    """
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
        db_path = Path(db_path)
        if not db_path.exists() or not thread_id:
            return None
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                              check_same_thread=False)
        try:
            t = SqliteSaver(con).get_tuple(
                {"configurable": {"thread_id": thread_id}})
        finally:
            con.close()
        if t is None:
            return None
        for w in (getattr(t, "pending_writes", None) or []):
            if isinstance(w, (tuple, list)) and len(w) >= 3:
                channel, value = w[1], w[2]
            else:
                channel = getattr(w, "channel", None)
                value = getattr(w, "value", None)
            if channel != "__interrupt__":
                continue
            first = value[0] if isinstance(value, (tuple, list)) and value \
                else value
            first = getattr(first, "value", first)
            if isinstance(first, dict):
                return first
        return None
    except Exception as exc:  # noqa: BLE001
        log(f"load_pending_interrupt failed for {thread_id}: "
            f"{type(exc).__name__}: {exc}")
        return None


def checkpoint_state(db_path, thread: str) -> str:
    """Probe a checkpoint DB for a thread.

    Returns ``missing`` (no state), ``error`` (probe failed), ``terminal``
    (the unit closed or reported), or ``interrupted`` (state exists and the
    graph has a next step or a pending stop).
    """
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
        with SqliteSaver.from_conn_string(str(db_path)) as saver:
            st = saver.get_state({"configurable": {"thread_id": thread}})
    except Exception as exc:  # noqa: BLE001
        log(f"resume probe error: {type(exc).__name__}: {exc}")
        return "error"
    if st is None:
        return "missing"
    values = getattr(st, "values", None) or {}
    if not values:
        return "missing"
    if getattr(st, "next", None):
        return "interrupted"
    if values.get("final_result") or values.get("closure") or values.get("report"):
        return "terminal"
    return "interrupted"


# --------------------------------------------------------------------------
# questions and reply parsing
# --------------------------------------------------------------------------

def format_question(p: dict) -> str:
    """The approval question as presented to the human (id included)."""
    aid = p.get("approval_id")
    return (
        "[Approval requested: external send]\n"
        f"Approval ID: {aid}\n"
        f"What: {p.get('what')}\n"
        f"Where: {p.get('where')}\n"
        f"Summary: {p.get('summary')}\n"
        f"Reply: APPROVE {aid} or DENY {aid}"
    )


def format_adjudication_question(p: dict) -> str:
    """The adjudication question as presented to the human (id included)."""
    aid = p.get("adjudication_id")
    objection = p.get("objection") or {}
    cfg = get_config()
    return (
        "[Adjudication requested]\n"
        f"Adjudication ID: {aid}\n"
        f"Objection target: {objection.get('target')}\n"
        f"Claim: {str(objection.get('claim') or '')[:300]}\n"
        f"Requested ruling: {objection.get('requested_ruling')}\n"
        f"Reply: ADJUDICATE {aid} continue|design|organize|abort\n"
        f"or a free-text ruling starting with \"{cfg.ruling_marker}\" "
        "(for example: send it back to design)."
    )


def parse_adjudication_reply(text: str, payload: dict,
                             allow_free_text: bool = True) -> dict | None:
    """Turn a human reply into an adjudication resume value, or None.

    Strict rules: an explicit token must name the pending id; a free-text
    ruling must start with the configured marker, must not name a *different*
    adjudication id, and must match exactly one decision's phrases.
    """
    if not isinstance(payload, dict):
        return None
    aid = payload.get("adjudication_id")
    if not aid:
        return None
    text = (text or "").strip()
    if not text:
        return None
    cfg = get_config()
    decision = None
    source = None
    token_matches = list(ADJ_TOKEN_RE.finditer(text))
    if token_matches:
        m = token_matches[-1]
        if str(m.group(1)) != str(aid):
            return None
        decision = m.group(2).lower()
        source = "token"
    elif allow_free_text:
        if cfg.ruling_marker not in text:
            return None
        ids = set(ADJ_ID_RE.findall(text))
        if ids and str(aid) not in ids:
            return None
        hits = [d for d, phrases in cfg.ruling_phrases.items()
                if any(phrase in text for phrase in phrases)]
        if len(hits) != 1:
            return None
        decision = hits[0]
        source = "free_text"
    else:
        return None
    category = "test_defect" if cfg.test_defect_marker in text else None
    return {
        "decision": decision,
        "adjudication_id": str(aid),
        "ruling_text": text[:4000],
        "category": category,
        "source": source,
    }


def reply_tokens(text: str) -> list[tuple[str, str]]:
    """All (APPROVE|DENY, approval-id) tokens in a reply, in order."""
    return [(m.group(1).upper(), m.group(2))
            for m in TOKEN_RE.finditer(text or "")]


def format_done(o: dict) -> str:
    """Render an outcome dict as the message shown to the human."""
    if o.get("status") == "error":
        return f"The unit run hit an error: {o.get('error')}"
    if o.get("status") == "refused":
        return o.get("message") or "The run was not resumed."
    if o.get("status") == "interrupted":
        if o.get("adjudication"):
            return format_adjudication_question(o["adjudication"])
        if o.get("approval"):
            return format_question(o["approval"])
    result = o.get("result")
    unit = o.get("unit_id")
    summary = o.get("summary") or ""
    return f"Unit {unit} finished: result={result}. {summary}".strip()
