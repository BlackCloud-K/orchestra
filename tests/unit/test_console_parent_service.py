"""T-135: Resolve the owner once at acceptance, without extending the caller's rights."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from ask_support import ask, fake, service
from console_support import ConsoleRun
from orchestra.kernel.personal_asks import AskError
from orchestra.kernel.reducers.console import parent_for
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import AskParent
from orchestra.schemas.events import EventDraft
from orchestra.schemas.personal import AskSource, AskSubmission


async def test_parent_is_bound_at_acceptance_and_never_transfers_visibility(tmp_path: Path) -> None:
    run = ConsoleRun()
    sources: list[AskSource] = []
    expected: list[AskParent] = []
    for session in ("one", "two"):
        conversation = run.conversation()
        member = run.member(conversation)
        run.post(conversation, [member])
        run.bind(member, session)
        turn = run.dispatch(member, 1)
        run.start(turn)
        sources.append(AskSource(entry="mcp", vendor=Vendor.CLAUDE, session=session))
        expected.append(AskParent(member=member, turn=turn))

    resolved: list[AskSource] = []

    def owner(source: AskSource) -> AskParent | None:
        resolved.append(source)
        return parent_for(kernel.state, source)

    drivers = {Vendor.CLAUDE: fake(Vendor.CLAUDE)}
    async with service(tmp_path, drivers, run=False, resolve_parent=owner) as (svc, kernel):
        for event in run.run.events:
            await kernel.emit(EventDraft(type=event.type, actor=event.actor, payload=event.payload))
        request = ask("claude", request_key="first")
        for source, parent in zip(sources, expected, strict=True):
            accepted = await svc.submit(request, source, host_cwd=str(tmp_path))
            key = accepted.ids[0]
            assert kernel.state.asks[key].parent == parent
            retry = await svc.submit(request, source, host_cwd=str(tmp_path))
            assert not retry.fresh and retry.ids == accepted.ids
            with pytest.raises(AskError) as err:
                await svc.item(key, sources[1] if source == sources[0] else sources[0])
            assert err.value.status == 404
            await svc.item(key, AskSource(entry="console"))
            assert kernel.state.asks[key].delivered_at is None
        assert resolved == sources
        anon = AskSource(entry="mcp", vendor=Vendor.CLAUDE)
        other = await svc.submit(request, anon, host_cwd=str(tmp_path))
        assert kernel.state.asks[other.ids[0]].parent is None


def test_ask_does_not_accept_a_client_supplied_parent() -> None:
    with pytest.raises(ValidationError, match="parent"):
        AskSubmission.model_validate(
            {"target": "claude", "prompt": "hello", "parent": {"member": "C-0001.m1"}}
        )
