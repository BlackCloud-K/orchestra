"""Vendor quota projections: snapshots, pauses and the booked-token tally (3.7, 5.3).

Quota events are global: they carry no mission or branch. All three handlers are pure and
only read the event, never the clock; every time they store comes from the payload.
"""

from datetime import UTC, datetime

from orchestra.kernel.reducers.context import Ctx
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState, TallyBucket, TokenTally, VendorState
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    ConversionSample,
    QuotaSnapshot,
    TaskCostAttributed,
    VendorPaused,
    VendorResumed,
)

MAX_SAMPLES = 12
"""Conversion observations kept per window: the sliding estimation window."""
BUCKET_MINUTES = 15
"""Width of a ledger bucket (QTA-09)."""
MAX_BUCKETS = 96
"""Buckets kept (one day); older ones are folded into ``VendorState.folded``."""


def _put(state: KernelState, vendor: Vendor, vendor_state: VendorState) -> KernelState:
    return state.model_copy(update={"vendors": {**state.vendors, vendor: vendor_state}})


def _add(a: TokenTally, b: TokenTally) -> TokenTally:
    return TokenTally(
        input_tokens=a.input_tokens + b.input_tokens,
        cached_tokens=a.cached_tokens + b.cached_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
    )


def bucket_start(at: datetime) -> datetime:
    """The start of the 15-minute bucket containing ``at`` (UTC)."""
    utc = at.astimezone(UTC)
    return utc.replace(minute=utc.minute - utc.minute % BUCKET_MINUTES, second=0, microsecond=0)


def snapshot(state: KernelState, ctx: Ctx, p: QuotaSnapshot) -> KernelState:
    current = state.vendors.get(p.vendor, VendorState())
    if p.estimated:
        return _put(
            state, p.vendor, current.model_copy(update={"windows": p.windows, "estimated": True})
        )
    samples = dict(current.samples)
    added: dict[str, list[ConversionSample]] = {}
    for sample in p.samples:
        added.setdefault(sample.window, []).append(sample)
    for window, new in added.items():
        samples[window] = (*samples.get(window, ()), *new)[-MAX_SAMPLES:]
    update: dict[str, object] = {
        "windows": p.windows,
        "estimated": False,
        "real_windows": p.windows,
        "read_at": p.read_at,
        "read_seq": ctx.seq,
        "samples": samples,
    }
    if not p.carry_tokens:
        update |= {"folded": TokenTally(), "buckets": ()}
    return _put(state, p.vendor, current.model_copy(update=update))


def paused(state: KernelState, ctx: Ctx, p: VendorPaused) -> KernelState:
    current = state.vendors.get(p.vendor, VendorState())
    if current.resume_at is not None and p.resume_at <= current.resume_at:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"{p.vendor} is already paused with a resume at {current.resume_at.isoformat()}; "
            f"this pause would resume at {p.resume_at.isoformat()}",
            "Pause again only for a later reset time",
        )
    return _put(
        state,
        p.vendor,
        current.model_copy(update={"paused_until": p.until, "resume_at": p.resume_at}),
    )


def resumed(state: KernelState, ctx: Ctx, p: VendorResumed) -> KernelState:
    current = state.vendors.get(p.vendor, VendorState())
    if current.paused_until is None:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"{p.vendor} is not paused, so it cannot resume",
            "Resume only a vendor that vendor.paused stopped",
        )
    return _put(
        state, p.vendor, current.model_copy(update={"paused_until": None, "resume_at": None})
    )


def tally(state: KernelState, p: TaskCostAttributed) -> KernelState:
    """Book a task's tokens in the vendor's ledger bucket (a payload without ``at`` is folded)."""
    current = state.vendors.get(p.vendor, VendorState())
    amount = TokenTally(
        input_tokens=p.input_tokens, cached_tokens=p.cached_tokens, output_tokens=p.output_tokens
    )
    folded = current.folded
    buckets = list(current.buckets)
    if p.at is None:
        folded = _add(folded, amount)
    else:
        start = bucket_start(p.at)
        for index, bucket in enumerate(buckets):
            if bucket.start == start:
                buckets[index] = TallyBucket(start=start, tally=_add(bucket.tally, amount))
                break
        else:
            buckets.append(TallyBucket(start=start, tally=amount))
            buckets.sort(key=lambda bucket: bucket.start)
    while len(buckets) > MAX_BUCKETS:
        folded = _add(folded, buckets.pop(0).tally)
    return _put(
        state, p.vendor, current.model_copy(update={"folded": folded, "buckets": tuple(buckets)})
    )
