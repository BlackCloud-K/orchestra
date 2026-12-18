"""Files the commander API leaves in the project after an event is committed (ADR-04).

* ``decision.recorded`` / ``decision.superseded``: ``missions/<M>/decisions/D-xxxx.md`` (DEC-01),
  the latest version of a decision. An older version of the same decision moves to
  ``D-xxxx.v<N>.md`` and is marked as superseded.
* ``knowledge.written``: ``knowledge/K-<seq>-<slug>.md`` with author, time and sources (PRJ-07).
* ``plan.updated``: ``missions/<M>/branches/<B>/plan.md`` (AUT-05).

All paths are under ``.orchestra/`` (architecture.md 4.1). Every write is atomic (temporary file,
then replace), UTF-8 with LF line ends. The files are derived from the log, so
:meth:`CommanderFiles.sync` writes the ones a crash between commit and write left out.
"""

import asyncio
import logging
import re
from collections.abc import Iterable
from pathlib import Path

from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import BranchId, DecisionId, MissionId
from orchestra.schemas.decision import DecisionRecord, render_markdown
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import (
    DecisionRecorded,
    DecisionSuperseded,
    KnowledgeWritten,
    PlanUpdated,
    parse_payload,
)

log = logging.getLogger(__name__)

ORCHESTRA_DIR = ".orchestra"
_SLUG = re.compile(r"[^a-z0-9]+")
_FILE_TYPES = frozenset(
    {
        EventType.DECISION_RECORDED,
        EventType.DECISION_SUPERSEDED,
        EventType.KNOWLEDGE_WRITTEN,
        EventType.PLAN_UPDATED,
    }
)


def slugify(title: str) -> str:
    """A short file-name part from a title (ASCII; ``entry`` if nothing is left)."""
    slug = _SLUG.sub("-", title.casefold()).strip("-")[:48].strip("-")
    return slug or "entry"


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def render_knowledge(event: Event, payload: KnowledgeWritten) -> str:
    """The text of a knowledge file: who wrote it, when, from what, then the entry."""
    lines = [
        f"# {payload.title}",
        "",
        f"- Author: {payload.author}",
        f"- Time: {event.ts.isoformat()}",
        f"- Mission: {event.mission}",
    ]
    if payload.source_task is not None:
        lines.append(f"- Source task: {payload.source_task}")
    if payload.source_decision is not None:
        lines.append(f"- Source decision: {payload.source_decision}")
    return "\n".join([*lines, "", payload.body.rstrip(), ""])


class CommanderFiles:
    """Writes the files above. Use :meth:`on_event` as a kernel listener."""

    def __init__(self, project: Path) -> None:
        self._root = project / ORCHESTRA_DIR

    # ------------------------------------------------------------------ paths

    def decision_path(
        self, mission: MissionId, decision: DecisionId, version: int | None = None
    ) -> Path:
        name = f"{decision}.md" if version is None else f"{decision}.v{version}.md"
        return self._root / "missions" / mission / "decisions" / name

    def knowledge_path(self, event: Event, title: str) -> Path:
        return self._root / "knowledge" / f"K-{event.seq:06d}-{slugify(title)}.md"

    def plan_path(self, mission: MissionId, branch: BranchId) -> Path:
        return self._root / "missions" / mission / "branches" / branch / "plan.md"

    # ------------------------------------------------------------------ writing

    def _write_decision(self, state: KernelState, record: DecisionRecord) -> None:
        decision = state.decisions.get(record.id)
        if decision is not None:
            for version in decision.versions[: record.version - 1]:
                if version.superseded_by is None:
                    continue
                archived = version.record
                note = f"\n> Superseded by {version.superseded_by}.\n"
                write_text_atomic(
                    self.decision_path(archived.mission, archived.id, archived.version),
                    render_markdown(archived) + note,
                )
        write_text_atomic(self.decision_path(record.mission, record.id), render_markdown(record))
        old = record.supersedes
        if old is not None and old.id != record.id:
            previous = state.decisions.get(old.id)
            version = previous.get(old.version) if previous is not None else None
            if version is not None:
                note = f"\n> Superseded by {record.ref}.\n"
                write_text_atomic(
                    self.decision_path(version.record.mission, old.id),
                    render_markdown(version.record) + note,
                )

    def write_for(self, event: Event, state: KernelState) -> None:
        """Write the file(s) ``event`` calls for (blocking; run it in a thread)."""
        payload = parse_payload(event.type, event.payload)
        match payload:
            case DecisionRecorded(record=record) | DecisionSuperseded(record=record):
                self._write_decision(state, record)
            case KnowledgeWritten():
                write_text_atomic(
                    self.knowledge_path(event, payload.title), render_knowledge(event, payload)
                )
            case PlanUpdated() if event.mission is not None and event.branch is not None:
                write_text_atomic(self.plan_path(event.mission, event.branch), payload.text)
            case _:
                return

    async def on_event(self, event: Event, state: KernelState) -> None:
        if event.type not in _FILE_TYPES:
            return
        await asyncio.to_thread(self.write_for, event, state)

    # ------------------------------------------------------------------ catching up

    def sync(self, events: Iterable[Event], state: KernelState) -> int:
        """Write the files of logged events that are missing (a crash can fall between the
        commit and the write); return how many were written. Blocking."""
        written = 0
        plans: dict[tuple[MissionId, BranchId], Event] = {}
        for event in events:
            if event.type not in _FILE_TYPES:
                continue
            payload = parse_payload(event.type, event.payload)
            match payload:
                case DecisionRecorded(record=record) | DecisionSuperseded(record=record):
                    if not self.decision_path(record.mission, record.id).is_file():
                        self._write_decision(state, record)
                        written += 1
                case KnowledgeWritten():
                    if not self.knowledge_path(event, payload.title).is_file():
                        self.write_for(event, state)
                        written += 1
                case PlanUpdated() if event.mission is not None and event.branch is not None:
                    plans[(event.mission, event.branch)] = event
                case _:
                    pass
        for (mission, branch), event in plans.items():  # only the latest text of a plan counts
            if not self.plan_path(mission, branch).is_file():
                self.write_for(event, state)
                written += 1
        if written:
            log.info("wrote %d commander file(s) that the log called for", written)
        return written
