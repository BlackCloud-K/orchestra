"""PRJ-06: bind a mission-wide review to the exact requirements file bytes."""

import asyncio
from hashlib import sha256
from pathlib import Path

from orchestra.kernel.reducers.state import ApprovalStatus, KernelState
from orchestra.schemas.common import MissionId
from orchestra.schemas.mission import Profile
from orchestra.schemas.payloads import ApprovalKind
from orchestra.schemas.spec import KINDS_NEEDING_CHECKS, TaskSpec

REVIEW_HINT = (
    "Ask approval_request(kind=requirements_review, requirements=<full text of "
    "requirements.md>) for the mission: the kernel writes "
    ".orchestra/missions/<mission>/requirements.md and binds the review to it. Then have "
    "the user review and approve it (card or conversation). Do not write the file yourself."
)


async def write_requirements(root: Path, mission: MissionId, text: str) -> str:
    """Write the mission's requirements file (UTF-8, LF) and return the digest of its bytes.
    An earlier file is replaced, so a review of the old text no longer matches (PRJ-06)."""
    data = (text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n").encode("utf-8")
    path = root / "missions" / mission / "requirements.md"

    def put() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name("requirements.md.part")
        part.write_bytes(data)
        part.replace(path)

    await asyncio.to_thread(put)
    return sha256(data).hexdigest()


async def requirements_digest(root: Path, mission: MissionId) -> str | None:
    path = root / "missions" / mission / "requirements.md"
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        return None
    return sha256(data).hexdigest() if data.strip() else None


async def requirements_text(root: Path, mission: MissionId, digest: str) -> str | None:
    """The requirements file as the user is asked to review it: ``None`` once its bytes no
    longer match ``digest`` (the file was rewritten) or it cannot be read."""
    path = root / "missions" / mission / "requirements.md"
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace") if sha256(data).hexdigest() == digest else None


def engineering_mission(state: KernelState, mission: MissionId) -> bool:
    return Profile.ENGINEERING in state.missions[mission].spec.profile


def needs_review(state: KernelState, spec: TaskSpec) -> bool:
    return spec.kind in KINDS_NEEDING_CHECKS and engineering_mission(state, spec.mission)


def review_block(state: KernelState, mission: MissionId, digest: str | None) -> str | None:
    if digest is None:
        return f"mission {mission} has no readable, non-empty requirements.md"
    if any(
        approval.mission == mission
        and approval.kind is ApprovalKind.REQUIREMENTS_REVIEW
        and approval.status is ApprovalStatus.APPROVED
        and approval.requirements_sha256 == digest
        for approval in state.approvals.values()
    ):
        return None
    return f"user review is required for the current requirements of engineering mission {mission}"
