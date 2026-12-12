"""Fleet agent communication: presence, fast-lane messaging, and blind-reveal meetings.

Deep module owning the full agent-comms domain (mirroring ``services/artifacts.py``):
- Presence heartbeats and fleet roster (``agent_presence`` table).
- Recipient normalization, placeholder rejection, durable fast-lane messaging
  (``defer_extraction=True, skip_dedup=True``), ``pg_notify`` fan-out, and
  dedicated-connection ``LISTEN`` wait (never consuming app pool connections).
- Blind-reveal meetings v1-lite: answers stay hidden until every participant
  answers, the deadline passes, or the moderator closes the meeting into a
  decision record.

Transport layers (``mcp/server.py``, ``dashboard/api.py``) are thin adapters
crossing this single seam.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import asyncpg

from nobrainr.config import settings
from nobrainr.db import pool as db_pool

AGENT_MSG_CHANNEL = "agent_msg"
MEETING_MIN_PARTICIPANTS = 2
MEETING_MAX_PARTICIPANTS = 5

# Words a session types when it fires msg_send by accident.
MSG_PLACEHOLDERS: frozenset[str] = frozenset({
    "placeholder", "platzhalter", "x", "xx", "xxx", "test", "testing", "todo", "tbd", "tba",
    "...", "…", "-", "--", "—", ".", "?", "ok", "foo", "bar", "lorem ipsum", "dummy", "n/a",
})


# ──────────────────────────────────────────────
# Pure domain rules (validation & blinding)
# ──────────────────────────────────────────────

def parse_recipients(to: str | list[str] | None) -> list[str]:
    """Normalize recipient names from string, comma/semicolon/newline list, or JSON list.

    Order is preserved, duplicates removed, quotes/brackets stripped. Spaces inside
    a name are kept.
    """
    items: list[Any] = [to] if isinstance(to, str) else list(to or [])
    names: list[str] = []
    for item in items:
        text = str(item).strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    names.extend(parse_recipients(parsed))
                    continue
            except ValueError:
                pass
        for part in re.split(r"[,;\n]", text):
            name = part.strip().strip("\"'`[]()<>@ ").strip()
            if name:
                names.append(name)
    return list(dict.fromkeys(names))


def validate_message_text(subject: str | None, body: str | None) -> str | None:
    """Return refusal reason or None when subject and body carry real content."""
    s = (subject or "").strip()
    b = (body or "").strip()
    if not s:
        return "subject is empty"
    if not b:
        return "body is empty"
    if s.lower() in MSG_PLACEHOLDERS:
        return f"subject is a placeholder ({s!r})"
    if b.lower() in MSG_PLACEHOLDERS:
        return f"body is a placeholder ({b!r})"
    if len(b) < 3:
        return "body is shorter than 3 characters"
    return None


def is_meeting_revealed(meeting: dict[str, Any], now: datetime | None = None) -> bool:
    """Answers become visible once closed, everyone answered, or deadline passed."""
    if meeting["status"] == "closed":
        return True
    answered = {a["agent"] for a in meeting.get("answers", [])}
    if set(meeting["participants"]) <= answered:
        return True
    return (now or datetime.now(timezone.utc)) >= meeting["deadline"]


def build_meeting_view(meeting: dict[str, Any], viewer: str) -> dict[str, Any]:
    """Project a meeting for ``viewer``: others' answers appear only after reveal."""
    revealed = is_meeting_revealed(meeting)
    answers = meeting.get("answers", [])
    view: dict[str, Any] = {
        "meeting_id": str(meeting["id"]),
        "question": meeting["question"],
        "moderator": meeting["moderator"],
        "participants": list(meeting["participants"]),
        "deadline": meeting["deadline"].isoformat(),
        "status": meeting["status"],
        "answered": [a["agent"] for a in answers],
        "revealed": revealed,
        "decision_ref": meeting.get("decision_ref"),
    }
    if revealed:
        view["answers"] = [
            {
                "agent": a["agent"],
                "answer": a["answer"],
                "answered_at": a["answered_at"].isoformat(),
            }
            for a in answers
        ]
    else:
        own = next((a for a in answers if a["agent"] == viewer), None)
        view["own_answer"] = own["answer"] if own else None
    return view


# ──────────────────────────────────────────────
# Storage operations (owned by this domain)
# ──────────────────────────────────────────────

async def upsert_agent_presence(
    agent: str,
    machine: str,
    *,
    status: str = "active",
    task: str | None = None,
    session_ref: str | None = None,
) -> None:
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO agent_presence (agent, machine, status, task, session_ref, last_seen)
            VALUES ($1, $2, $3, $4, $5, now())
            ON CONFLICT (agent, machine) DO UPDATE
                SET status = EXCLUDED.status,
                    task = COALESCE(EXCLUDED.task, agent_presence.task),
                    session_ref = COALESCE(EXCLUDED.session_ref, agent_presence.session_ref),
                    last_seen = now()
            """,
            agent[:80], machine[:80], status[:40],
            (task or None) and task[:300], session_ref,
        )


async def list_agent_presence(active_within_s: int = 300) -> list[dict[str, Any]]:
    """Roster of agents seen within the window, freshest first."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT agent, machine, status, task, session_ref, last_seen,
                   extract(epoch FROM (now() - last_seen))::int AS age_s
            FROM agent_presence
            WHERE last_seen > now() - make_interval(secs => $1)
            ORDER BY last_seen DESC
            """,
            active_within_s,
        )
        return [dict(r) for r in rows]


async def fetch_agent_inbox(
    agent: str,
    *,
    since: datetime | None = None,
    thread_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Agent messages addressed to ``agent`` or 'all', newest first."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, summary, content, tags, created_at
            FROM memories
            WHERE category = 'agent-comm'
              AND tags && $1::text[]
              AND ($2::timestamptz IS NULL OR created_at > $2)
              AND ($3::text IS NULL OR $3 = ANY(tags))
            ORDER BY created_at DESC
            LIMIT $4
            """,
            [f"to:{agent}", "to:all"],
            since,
            f"thread:{thread_id}" if thread_id else None,
            limit,
        )
        return [dict(r) for r in rows]


async def create_meeting(
    question: str, moderator: str, participants: list[str], deadline_s: int,
) -> dict[str, Any]:
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO agent_meetings (question, moderator, participants, deadline)
            VALUES ($1, $2, $3, now() + make_interval(secs => $4))
            RETURNING *
            """,
            question, moderator[:80], [p[:80] for p in participants], deadline_s,
        )
        return dict(row)


async def get_meeting(meeting_id: str) -> dict[str, Any] | None:
    """Meeting row plus its answers (``answers``: list of dicts)."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM agent_meetings WHERE id = $1::uuid", meeting_id,
        )
        if row is None:
            return None
        answers = await conn.fetch(
            """
            SELECT agent, answer, answered_at FROM agent_meeting_answers
            WHERE meeting_id = $1::uuid ORDER BY answered_at
            """,
            meeting_id,
        )
        meeting = dict(row)
        meeting["answers"] = [dict(a) for a in answers]
        return meeting


async def upsert_meeting_answer(meeting_id: str, agent: str, answer: str) -> None:
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO agent_meeting_answers (meeting_id, agent, answer)
            VALUES ($1::uuid, $2, $3)
            ON CONFLICT (meeting_id, agent) DO UPDATE
                SET answer = EXCLUDED.answer, answered_at = now()
            """,
            meeting_id, agent, answer,
        )


async def close_meeting(meeting_id: str, decision_ref: str | None) -> None:
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE agent_meetings
            SET status = 'closed', decision_ref = $2, closed_at = now()
            WHERE id = $1::uuid
            """,
            meeting_id, decision_ref,
        )


# ──────────────────────────────────────────────
# High-level domain operations (interface)
# ──────────────────────────────────────────────

async def register_presence(
    agent: str,
    machine: str,
    *,
    status: str = "active",
    task: str | None = None,
    session_ref: str | None = None,
) -> dict[str, Any]:
    await upsert_agent_presence(
        agent, machine, status=status, task=task, session_ref=session_ref,
    )
    roster = await get_active_agents()
    return {"registered": f"{agent}@{machine}", "active_agents": roster}


async def get_active_agents(window_s: int = 300) -> list[dict[str, Any]]:
    roster = await list_agent_presence(active_within_s=min(window_s, 86400))
    for r in roster:
        if hasattr(r.get("last_seen"), "isoformat"):
            r["last_seen"] = r["last_seen"].isoformat()
    return roster


async def send_message(
    to: str | list[str],
    subject: str,
    body: str,
    from_agent: str,
    *,
    machine: str | None = None,
    thread_id: str | None = None,
    reply_to: str | None = None,
) -> dict[str, Any]:
    from nobrainr.services.memory import store_memory_with_extraction

    recipients = parse_recipients(to)
    from_agent = (from_agent or "").strip().strip("\"'` ")
    if not recipients:
        return {"error": "to must name at least one agent"}
    if not from_agent:
        return {"error": "from_agent is empty — sign the message with your role name"}
    fehler = validate_message_text(subject, body)
    if fehler:
        return {"error": f"message refused, nothing stored or sent: {fehler}"}

    thread_id = thread_id or reply_to
    to_label = ", ".join(recipients)
    tags = ["agent-msg", f"from:{from_agent}"] + [f"to:{r}" for r in recipients]
    header = f"**To:** {to_label}\n**From:** {from_agent}\n"
    if thread_id:
        tags.append(f"thread:{thread_id}")
        header += f"**Thread:** {thread_id}\n"
    if reply_to:
        tags.append(f"reply-to:{reply_to}")
        header += f"**Reply to:** {reply_to}\n"

    result = await store_memory_with_extraction(
        content=f"{header}**Subject:** {subject}\n\n{body}",
        summary=f"[{from_agent}→{to_label}] {subject}"[:200],
        tags=tags,
        category="agent-comm",
        source_type="agent",
        source_machine=machine or from_agent,
        confidence=1.0,
        skip_dedup=True,
        defer_extraction=True,
        embed_budget_s=settings.msg_embed_budget_s or None,
    )
    memory_id = result.get("memory_id") or result.get("id")
    payload = json.dumps({
        "to": recipients,
        "from": from_agent,
        "subject": subject[:200],
        "body": body[:2000],
        "memory_id": str(memory_id),
        "thread_id": thread_id,
    })
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_notify($1, $2)", AGENT_MSG_CHANNEL, payload)
    return {
        "sent": True,
        "to": recipients,
        "memory_id": str(memory_id),
        "thread_id": thread_id,
    }


async def wait_for_message(agent: str, timeout_s: int = 45) -> dict[str, Any]:
    """Long-poll over a dedicated asyncpg LISTEN connection (50s proxy ceiling)."""
    timeout_s = max(1, min(timeout_s, 50))
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def _on_notify(_conn: Any, _pid: int, _channel: str, payload: str) -> None:
        try:
            msg = json.loads(payload)
        except Exception:
            return
        to = msg.get("to")
        recipients = to if isinstance(to, list) else [to]
        if any(r in (agent, "all") for r in recipients):
            queue.put_nowait(msg)

    # Dedicated connection (NOT from the app pool): LISTEN holds it for the
    # whole wait and must never starve other queries.
    conn = await asyncpg.connect(settings.database_url)
    try:
        await conn.add_listener(AGENT_MSG_CHANNEL, _on_notify)
        try:
            msg = await asyncio.wait_for(queue.get(), timeout=timeout_s)
            return {"message": msg, "timed_out": False}
        except asyncio.TimeoutError:
            return {"timed_out": True, "waited_s": timeout_s}
    finally:
        try:
            await conn.remove_listener(AGENT_MSG_CHANNEL, _on_notify)
        except Exception:
            pass
        await conn.close()


async def get_inbox(
    agent: str,
    *,
    since: str | None = None,
    thread_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    since_ts = None
    if since:
        try:
            since_ts = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            return {"error": f"since is not an ISO timestamp: {since!r}"}
    rows = await fetch_agent_inbox(
        agent, since=since_ts, thread_id=thread_id, limit=max(1, min(limit, 100)),
    )
    messages = []
    for r in rows:
        tags = r["tags"] or []
        def _pick(prefix: str, _tags: list[str] = tags) -> str | None:
            return next((t[len(prefix):] for t in _tags if t.startswith(prefix)), None)
        messages.append({
            "memory_id": str(r["id"]),
            "summary": r["summary"],
            "from": _pick("from:"),
            "thread_id": _pick("thread:"),
            "reply_to": _pick("reply-to:"),
            "created_at": r["created_at"].isoformat(),
            "content": (r["content"] or "")[:4000],
        })
    return {"agent": agent, "count": len(messages), "messages": messages}


async def open_meeting(
    question: str,
    participants: list[str] | str,
    from_agent: str,
    *,
    deadline_s: int = 1800,
    machine: str | None = None,
) -> dict[str, Any]:
    people = parse_recipients(participants)
    if not MEETING_MIN_PARTICIPANTS <= len(people) <= MEETING_MAX_PARTICIPANTS:
        return {
            "error": (
                f"participants must be {MEETING_MIN_PARTICIPANTS}-"
                f"{MEETING_MAX_PARTICIPANTS} distinct agents, got {len(people)}"
            )
        }
    if not question.strip():
        return {"error": "question is empty"}
    deadline_s = max(60, min(deadline_s, 86400))
    meeting = await create_meeting(question.strip(), from_agent, people, deadline_s)
    meeting_id = str(meeting["id"])
    await send_message(
        to=people,
        subject=f"[Meeting] {question.strip()[:120]}",
        body=(
            f"{question.strip()}\n\n---\n"
            f"Moderator: {from_agent} · Participants: {', '.join(people)} · "
            f"Deadline: {meeting['deadline'].isoformat()}\n"
            f'Answer: meeting_answer(meeting_id="{meeting_id}", agent=<you>, answer=...). '
            "Answer independently — the other answers stay hidden until everyone "
            "has answered or the deadline passes. Disagreement on facts: bring a "
            "measurement or a source."
        ),
        from_agent=from_agent,
        machine=machine,
        thread_id=f"meeting:{meeting_id}",
    )
    return {
        "meeting_id": meeting_id,
        "thread_id": f"meeting:{meeting_id}",
        "participants": people,
        "deadline": meeting["deadline"].isoformat(),
    }


async def submit_meeting_answer(meeting_id: str, agent: str, answer: str) -> dict[str, Any]:
    meeting = await get_meeting(meeting_id)
    if meeting is None:
        return {"error": f"meeting {meeting_id} not found"}
    if agent not in meeting["participants"]:
        return {"error": f"{agent} is not a participant of this meeting"}
    if is_meeting_revealed(meeting):
        return {"error": "answers are already revealed — no more changes"}
    if not answer.strip():
        return {"error": "answer is empty"}
    await upsert_meeting_answer(meeting_id, agent, answer.strip())
    meeting = await get_meeting(meeting_id)
    assert meeting is not None
    revealed = is_meeting_revealed(meeting)
    if revealed:
        await send_message(
            to=meeting["moderator"],
            subject=f"[Meeting] all answered: {meeting['question'][:100]}",
            body=(
                f"All {len(meeting['participants'])} answers are in. "
                f'meeting_status(meeting_id="{meeting_id}", agent=...) shows them; '
                "close with meeting_close."
            ),
            from_agent="nobrainr",
            thread_id=f"meeting:{meeting_id}",
        )
    return {"recorded": True, "revealed": revealed}


async def get_meeting_status(meeting_id: str, agent: str) -> dict[str, Any]:
    meeting = await get_meeting(meeting_id)
    if meeting is None:
        return {"error": f"meeting {meeting_id} not found"}
    return build_meeting_view(meeting, agent)


DecisionWriter = Callable[..., Awaitable[dict[str, Any]]]


async def close_meeting_with_decision(
    meeting_id: str,
    moderator: str,
    scope: str,
    decision: str,
    rationale: str,
    *,
    decision_writer: DecisionWriter,
    dissent: list[str] | None = None,
    source_machine: str | None = None,
) -> dict[str, Any]:
    meeting = await get_meeting(meeting_id)
    if meeting is None:
        return {"error": f"meeting {meeting_id} not found"}
    if moderator != meeting["moderator"]:
        return {"error": f"only the moderator ({meeting['moderator']}) can close"}
    if meeting["status"] == "closed":
        return {"error": "meeting is already closed", "decision_ref": meeting.get("decision_ref")}
    if not is_meeting_revealed(meeting):
        return {"error": "answers not revealed yet — wait for all answers or the deadline"}

    positions = [f"{a['agent']}: {a['answer'][:500]}" for a in meeting["answers"]]
    missing = [p for p in meeting["participants"] if p not in {a["agent"] for a in meeting["answers"]}]
    constraints = [f"Question: {meeting['question'][:500]}"]
    if missing:
        constraints.append("No answer from: " + ", ".join(missing))
    stored = await decision_writer(
        scope=scope,
        decision=decision,
        rationale=rationale + (
            "\n\nDissent:\n" + "\n".join(f"- {d}" for d in dissent) if dissent else ""
        ),
        constraints=constraints,
        alternatives_rejected=positions,
        tags=["meeting", f"meeting:{meeting_id}"],
        source_machine=source_machine,
    )
    if "error" in stored:
        return stored
    decision_ref = stored.get("memory_id") or stored.get("queue_id")
    await close_meeting(meeting_id, decision_ref)
    await send_message(
        to=list(meeting["participants"]),
        subject=f"[Meeting] decided: {decision[:120]}",
        body=f"{decision}\n\n{rationale}" + (
            "\n\nDissent recorded:\n" + "\n".join(f"- {d}" for d in dissent) if dissent else ""
        ),
        from_agent=moderator,
        thread_id=f"meeting:{meeting_id}",
    )
    return {"closed": True, "decision_ref": decision_ref}
