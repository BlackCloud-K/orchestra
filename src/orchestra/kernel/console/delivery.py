"""Pure delivery package builder for personal Console V2 (architecture 13.4, T-129).

Implements :class:`orchestra.kernel.console.ports.DeliveryBuilder`. Pure function: no I/O, no
clock reads, no second copy of console state.
"""

from collections.abc import Collection, Mapping, Sequence

from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    USER_AUTHOR,
    DeliveryPackage,
    MemberId,
    MessageId,
    PublicMessage,
    Quote,
    UploadId,
)


def vendor_label(vendor: str) -> str:
    """The vendor's display name, the same words as the Console UI (agy shows as Gemini)."""
    return {"claude": "Claude", "codex": "Codex", "agy": "Gemini"}.get(vendor, vendor)


def author_label(author: str, names: Mapping[str, str] | None = None) -> str:
    """``name (id)`` in full-width parentheses for a member whose name is known, else the bare
    id; the user and the service keep their fixed labels."""
    if author == SERVICE_AUTHOR:
        return "Orchestra"
    if author == USER_AUTHOR:
        return "用户"
    name = names.get(author) if names else None
    return f"{name}（{author}）" if name else author  # noqa: RUF001 - full-width parentheses


def _format_quote(
    quote: Quote,
    names: Mapping[str, str] | None,
    *,
    by_id: dict[MessageId, PublicMessage],
    cursor: int,
    beyond_set: frozenset[MessageId],
    kept_ids: frozenset[MessageId],
    copied_sources: set[MessageId],
) -> list[str]:
    para = (
        f" 段落 {quote.start}-{quote.end}"
        if quote.start is not None and quote.end is not None
        else ""
    )
    excerpt = f" 片段: {quote.excerpt}" if quote.excerpt else ""
    author = author_label(quote.author, names)
    lines = [f"> 引用 {quote.message} ({author}, 第 {quote.round} 轮{para}){excerpt}"]
    src = by_id.get(quote.message)
    if (
        src is not None
        and not src.sealed
        and src.seq > cursor
        and src.id not in beyond_set
        and src.id not in kept_ids
        and src.id not in copied_sources
    ):
        copied_sources.add(src.id)
        lines.append(f"> 被引原文 ({src.id}):")
        lines.append(src.text)
    return lines


def _format_message(
    message: PublicMessage,
    names: Mapping[str, str] | None,
    *,
    is_resent: bool,
    by_id: dict[MessageId, PublicMessage],
    cursor: int,
    beyond_set: frozenset[MessageId],
    kept_ids: frozenset[MessageId],
    copied_sources: set[MessageId],
) -> str:
    tag = " · 可能已送达(重发)" if is_resent else ""
    lines = [f"[{author_label(message.author, names)} · 第 {message.round} 轮 · {message.id}{tag}]"]
    for quote in message.quotes:
        lines.extend(
            _format_quote(
                quote,
                names,
                by_id=by_id,
                cursor=cursor,
                beyond_set=beyond_set,
                kept_ids=kept_ids,
                copied_sources=copied_sources,
            )
        )
    lines.append(message.text)
    if message.attachments:
        lines.append("附件: " + ", ".join(message.attachments))
    return "\n".join(lines)


def _render_package(
    kept: Sequence[PublicMessage],
    names: Mapping[str, str] | None,
    omitted_ids: tuple[MessageId, ...],
    *,
    max_chars: int,
    unconfirmed_upto: int,
    beyond_unconfirmed_set: frozenset[MessageId],
    by_id: dict[MessageId, PublicMessage],
    cursor: int,
    beyond_set: frozenset[MessageId],
) -> tuple[str, tuple[MessageId, ...]]:
    kept_ids = frozenset(m.id for m in kept)
    resent_ids = tuple(
        m.id for m in kept if m.seq <= unconfirmed_upto or m.id in beyond_unconfirmed_set
    )
    resent_set = frozenset(resent_ids)
    copied_sources: set[MessageId] = set()

    parts: list[str] = []
    if omitted_ids:
        omitted_list = ", ".join(omitted_ids)
        parts.append(
            f"[提示: 因超过单次长度上限 ({max_chars} 字符), "
            f"已省略较早的 {len(omitted_ids)} 条消息: {omitted_list}]"
        )
    if resent_ids:
        parts.append(
            "[提示: 标有「可能已送达(重发)」的消息此前未收到送达确认, "
            "若你已处理过请勿重复执行工具调用。]"
        )
    for message in kept:
        parts.append(
            _format_message(
                message,
                names,
                is_resent=message.id in resent_set,
                by_id=by_id,
                cursor=cursor,
                beyond_set=beyond_set,
                kept_ids=kept_ids,
                copied_sources=copied_sources,
            )
        )
    return "\n\n".join(parts), resent_ids


def build_delivery(
    member: MemberId,
    generation: int,
    cursor: int,
    round_number: int,
    messages: Sequence[PublicMessage],
    *,
    bound_seq: int | None,
    max_chars: int,
    unconfirmed_upto: int = 0,
    beyond: Collection[MessageId] = (),
    beyond_unconfirmed: Collection[MessageId] = (),
    names: Mapping[str, str] | None = None,
) -> DeliveryPackage | None:
    """Build one member's delivery package for ``round_number`` (13.4, :class:`DeliveryBuilder`)."""
    ordered = sorted(messages, key=lambda m: m.seq)
    by_id: dict[MessageId, PublicMessage] = {m.id: m for m in ordered}
    beyond_set = frozenset(beyond)
    beyond_unconfirmed_set = frozenset(beyond_unconfirmed)

    in_range: list[PublicMessage] = []
    for message in ordered:
        if message.seq <= cursor:
            continue
        if bound_seq is not None and message.seq >= bound_seq:
            break
        if message.author != member and message.sealed:
            break
        if message.id in beyond_set or message.audience not in (None, member):
            continue  # beyond: sent already; audience: another member's delegation notice (T-181)
        if message.author == member and (cursor > 0 or message.sealed):
            continue
        in_range.append(message)

    upto_seq = in_range[-1].seq if in_range else cursor

    extra_msgs: list[PublicMessage] = []
    if bound_seq is not None:
        for message in ordered:
            if (
                message.seq >= bound_seq
                and message.round == round_number
                and not message.sealed
                and message.author != member
                and message.id not in beyond_set
                and message.audience in (None, member)
            ):
                extra_msgs.append(message)

    candidates = [*in_range, *extra_msgs]
    if not candidates:
        return None

    chosen_start = len(candidates) - 1
    chosen_text = ""
    chosen_resent: tuple[MessageId, ...] = ()
    for start in range(len(candidates)):
        omitted_ids = tuple(m.id for m in candidates[:start])
        kept = candidates[start:]
        text, resent_ids = _render_package(
            kept,
            names,
            omitted_ids,
            max_chars=max_chars,
            unconfirmed_upto=unconfirmed_upto,
            beyond_unconfirmed_set=beyond_unconfirmed_set,
            by_id=by_id,
            cursor=cursor,
            beyond_set=beyond_set,
        )
        chosen_start = start
        chosen_text = text
        chosen_resent = resent_ids
        if len(text) <= max_chars or start == len(candidates) - 1:
            break

    kept = candidates[chosen_start:]
    omitted = tuple(m.id for m in candidates[:chosen_start])
    extra = tuple(m.id for m in kept if bound_seq is not None and m.seq >= bound_seq)
    attachments: tuple[UploadId, ...] = tuple(
        dict.fromkeys(att for message in kept for att in message.attachments)
    )

    return DeliveryPackage(
        member=member,
        generation=generation,
        round=round_number,
        upto_seq=upto_seq,
        messages=tuple(m.id for m in kept),
        text=chosen_text,
        extra=extra,
        omitted=omitted,
        resent=chosen_resent,
        attachments=attachments,
    )
