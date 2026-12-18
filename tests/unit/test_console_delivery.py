"""Unit tests for personal Console V2 delivery package builder (W1, T-129)."""

from console_support import CONSOLE, ConsoleRun, MemoryBodies
from orchestra.kernel.console.delivery import author_label, build_delivery, vendor_label
from orchestra.kernel.console.ports import DeliveryBuilder
from orchestra.kernel.console.store import StoredMember
from orchestra.kernel.console.turns import member_names
from orchestra.kernel.reducers.console import delivery_bound
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    USER_AUTHOR,
    MemberId,
    MessageId,
    PublicMessage,
    Quote,
    RoundMode,
    UploadId,
)
from orchestra.schemas.payloads import ConsoleMemberRemoved

M1: MemberId = "C-0001.m1"
M2: MemberId = "C-0001.m2"
U1: UploadId = "U-0000000000000001"
U2: UploadId = "U-0000000000000002"
U3: UploadId = "U-0000000000000003"


def _msg(
    seq: int,
    num: int,
    *,
    author: str = USER_AUTHOR,
    round_number: int = 1,
    text: str = "hello",
    quotes: tuple[Quote, ...] = (),
    attachments: tuple[UploadId, ...] = (),
    sealed: bool = False,
) -> PublicMessage:
    mid: MessageId = f"C-0001.n{num}"
    return PublicMessage(
        seq=seq,
        id=mid,
        author=author,
        round=round_number,
        text=text,
        quotes=quotes,
        attachments=attachments,
        sealed=sealed,
    )


def test_conforms_to_delivery_builder_protocol() -> None:
    builder: DeliveryBuilder = build_delivery
    assert builder is build_delivery


def test_returns_none_when_nothing_new_to_send() -> None:
    msgs = [
        _msg(1, 1, text="r1"),
        _msg(2, 2, author=M1, round_number=1, text="m1 reply"),
        _msg(5, 3, round_number=2, text="r2"),
    ]
    assert (
        build_delivery(
            M1,
            1,
            cursor=2,
            round_number=1,
            messages=msgs,
            bound_seq=5,
            max_chars=10_000,
        )
        is None
    )
    assert (
        build_delivery(
            M1,
            1,
            cursor=0,
            round_number=1,
            messages=[],
            bound_seq=None,
            max_chars=10_000,
        )
        is None
    )


def test_skipped_member_and_first_join_receive_all_public_history_once() -> None:
    msgs = [
        _msg(1, 1, round_number=1, text="u1"),
        _msg(2, 2, author=M1, round_number=1, text="m1-r1"),
        _msg(3, 3, round_number=2, text="u2"),
        _msg(4, 4, author=M1, round_number=2, text="m1-r2"),
        _msg(5, 5, round_number=3, text="u3"),
        _msg(6, 6, author=M1, round_number=3, text="m1-r3"),
        _msg(7, 7, round_number=4, text="u4 for m2"),
    ]
    pkg = build_delivery(
        M2,
        1,
        cursor=0,
        round_number=4,
        messages=msgs,
        bound_seq=None,
        max_chars=100_000,
    )
    assert pkg is not None
    assert pkg.messages == (
        "C-0001.n1",
        "C-0001.n2",
        "C-0001.n3",
        "C-0001.n4",
        "C-0001.n5",
        "C-0001.n6",
        "C-0001.n7",
    )
    assert pkg.upto_seq == 7
    assert pkg.extra == ()
    assert (
        build_delivery(
            M2,
            1,
            cursor=pkg.upto_seq,
            round_number=4,
            messages=msgs,
            bound_seq=None,
            max_chars=100_000,
        )
        is None
    )


def test_own_messages_skipped_when_cursor_positive_but_restored_on_reset() -> None:
    msgs = [
        _msg(1, 1, round_number=1, text="u1"),
        _msg(2, 2, author=M1, round_number=1, text="m1-r1"),
        _msg(3, 3, round_number=2, text="u2"),
    ]
    normal = build_delivery(
        M1, 1, cursor=1, round_number=2, messages=msgs, bound_seq=None, max_chars=10_000
    )
    assert normal is not None
    assert normal.messages == ("C-0001.n3",)

    reset = build_delivery(
        M1, 2, cursor=0, round_number=2, messages=msgs, bound_seq=None, max_chars=10_000
    )
    assert reset is not None
    assert reset.messages == ("C-0001.n1", "C-0001.n2", "C-0001.n3")


def test_blind_round_stops_before_sealed_and_delivers_after_reveal() -> None:
    sealed_msgs = [
        _msg(1, 1, round_number=1, text="blind prompt"),
        _msg(2, 2, author=M2, round_number=1, text="m2 secret", sealed=True),
        _msg(3, 3, author=M1, round_number=1, text="m1 secret", sealed=True),
        _msg(4, 4, round_number=2, text="follow up"),
    ]
    blocked = build_delivery(
        M1, 1, cursor=1, round_number=2, messages=sealed_msgs, bound_seq=None, max_chars=10_000
    )
    assert blocked is None

    # Own sealed answer alone does not block a subsequent public user message.
    own_sealed_only = [
        _msg(1, 1, round_number=1, text="blind prompt"),
        _msg(2, 2, author=M1, round_number=1, text="m1 secret", sealed=True),
        _msg(3, 3, round_number=2, text="follow up"),
    ]
    not_blocked = build_delivery(
        M1, 1, cursor=1, round_number=2, messages=own_sealed_only, bound_seq=None, max_chars=10_000
    )
    assert not_blocked is not None
    assert not_blocked.messages == ("C-0001.n3",)
    assert not_blocked.upto_seq == 3

    # After reveal, sealed becomes False while keeping original seq.
    revealed_msgs = [
        _msg(1, 1, round_number=1, text="blind prompt"),
        _msg(2, 2, author=M2, round_number=1, text="m2 secret", sealed=False),
        _msg(3, 3, author=M1, round_number=1, text="m1 secret", sealed=False),
        _msg(4, 4, round_number=2, text="follow up"),
    ]
    unblocked = build_delivery(
        M1, 1, cursor=1, round_number=2, messages=revealed_msgs, bound_seq=None, max_chars=10_000
    )
    assert unblocked is not None
    assert unblocked.messages == ("C-0001.n2", "C-0001.n4")
    assert unblocked.upto_seq == 4


def test_ordered_cross_round_late_answer_goes_as_extra_once_and_passes_reducer() -> None:
    run = ConsoleRun()
    conv = run.conversation()
    a = run.member(conv, Vendor.CLAUDE)
    b = run.member(conv, Vendor.CODEX)
    run.bind(a, "s-a")
    run.bind(b, "s-b")

    opener1 = run.post(conv, [a, b], RoundMode.ORDERED)
    ta = run.dispatch(a, 1)
    run.start(ta)
    opener2 = run.post(conv, [b])
    answer_a = run.end(ta)
    assert answer_a is not None

    c = run.state.console
    bound = delivery_bound(run.state, b, 1)
    assert bound == c.messages[opener2].seq

    msgs = [
        PublicMessage(
            seq=c.messages[opener1].seq, id=opener1, author=USER_AUTHOR, round=1, text="q1"
        ),
        PublicMessage(
            seq=c.messages[opener2].seq, id=opener2, author=USER_AUTHOR, round=2, text="q2"
        ),
        PublicMessage(seq=c.messages[answer_a].seq, id=answer_a, author=a, round=1, text="a1"),
    ]

    pkg1 = build_delivery(
        b,
        1,
        cursor=c.members[b].cursor,
        round_number=1,
        messages=msgs,
        bound_seq=bound,
        max_chars=10_000,
    )
    assert pkg1 is not None
    assert bound is not None
    assert pkg1.upto_seq < bound
    assert pkg1.messages == (opener1, answer_a)
    assert pkg1.extra == (answer_a,)
    assert "a1" in pkg1.text
    assert "q2" not in pkg1.text

    tb = run.dispatch(b, 1, upto=pkg1.upto_seq, extra=pkg1.extra)
    run.start(tb)
    run.end(tb)

    c = run.state.console
    assert c.members[b].beyond == (answer_a,)
    pkg2 = build_delivery(
        b,
        1,
        cursor=c.members[b].cursor,
        round_number=2,
        messages=msgs,
        bound_seq=delivery_bound(run.state, b, 2),
        max_chars=10_000,
        beyond=c.members[b].beyond,
    )
    assert pkg2 is not None
    assert pkg2.messages == (opener2,)
    assert pkg2.extra == ()


def test_resent_marks_unconfirmed_upto_and_beyond_unconfirmed() -> None:
    msgs = [
        _msg(1, 1, round_number=1, text="first"),
        _msg(2, 2, round_number=1, text="second"),
        _msg(3, 3, round_number=2, text="opener2"),
        _msg(4, 4, author=M1, round_number=1, text="late"),
    ]
    pkg = build_delivery(
        M2,
        1,
        cursor=0,
        round_number=1,
        messages=msgs,
        bound_seq=3,
        max_chars=10_000,
        unconfirmed_upto=1,
        beyond_unconfirmed=("C-0001.n4",),
    )
    assert pkg is not None
    assert pkg.messages == ("C-0001.n1", "C-0001.n2", "C-0001.n4")
    assert pkg.extra == ("C-0001.n4",)
    assert pkg.resent == ("C-0001.n1", "C-0001.n4")
    assert "可能已送达(重发)" in pkg.text


def test_max_chars_omits_oldest_and_prepends_notice() -> None:
    msgs = [
        _msg(1, 1, round_number=1, text="A" * 80),
        _msg(2, 2, round_number=2, text="B" * 80),
        _msg(3, 3, round_number=3, text="C" * 30),
    ]
    pkg = build_delivery(
        M1, 1, cursor=0, round_number=3, messages=msgs, bound_seq=None, max_chars=160
    )
    assert pkg is not None
    assert pkg.messages == ("C-0001.n3",)
    assert pkg.omitted == ("C-0001.n1", "C-0001.n2")
    assert len(pkg.text) <= 160
    assert "C-0001.n1" in pkg.text
    assert "C-0001.n2" in pkg.text
    assert "C" * 30 in pkg.text

    # Single newest message larger than max_chars is still kept rather than dropped.
    huge = [_msg(1, 1, round_number=1, text="X" * 500)]
    kept_one = build_delivery(
        M1, 1, cursor=0, round_number=1, messages=huge, bound_seq=None, max_chars=50
    )
    assert kept_one is not None
    assert kept_one.messages == ("C-0001.n1",)
    assert kept_one.omitted == ()
    assert "X" * 500 in kept_one.text


def test_quotes_locate_source_and_copy_unseen_source_once() -> None:
    seen_below_cursor = _msg(1, 1, author=M2, round_number=1, text="UNIQUE_CURSOR_BODY")
    in_beyond = _msg(2, 2, author=M2, round_number=1, text="UNIQUE_BEYOND_BODY")
    omitted_source = _msg(
        3,
        3,
        author=M2,
        round_number=2,
        text="UNIQUE_OMITTED_BODY",
        attachments=(U1, U2, U3),
    )
    in_pkg_source = _msg(4, 4, author=M2, round_number=2, text="UNIQUE_INPKG_BODY")

    q_cursor = Quote(message="C-0001.n1", author=M2, round=1, start=0, end=1, excerpt="cursor ex")
    q_beyond = Quote(message="C-0001.n2", author=M2, round=1, excerpt="beyond ex")
    q_omitted = Quote(message="C-0001.n3", author=M2, round=2, start=2, end=3, excerpt="omitted ex")
    q_in_pkg = Quote(message="C-0001.n4", author=M2, round=2, excerpt="inpkg ex")

    u1 = _msg(
        5,
        5,
        round_number=3,
        text="ask1",
        quotes=(q_cursor, q_beyond, q_omitted, q_in_pkg),
    )
    u2 = _msg(
        6,
        6,
        round_number=3,
        text="ask2",
        quotes=(q_omitted,),
    )

    msgs = [seen_below_cursor, in_beyond, omitted_source, in_pkg_source, u1, u2]
    # Set max_chars so omitted_source (n3) is omitted, while n4, n5, n6 fit.
    # Let's first measure without limit, then pick a tight limit that drops n3.
    full = build_delivery(
        M1,
        1,
        cursor=1,
        round_number=3,
        messages=msgs,
        bound_seq=None,
        max_chars=100_000,
        beyond=("C-0001.n2",),
    )
    assert full is not None
    assert full.messages == ("C-0001.n3", "C-0001.n4", "C-0001.n5", "C-0001.n6")
    assert full.text.count("UNIQUE_CURSOR_BODY") == 0
    assert full.text.count("UNIQUE_BEYOND_BODY") == 0
    assert full.text.count("UNIQUE_INPKG_BODY") == 1
    assert "段落 0-1" in full.text
    assert "cursor ex" in full.text

    # Now tighten max_chars so n3 is omitted; its body is copied once for u1, not repeated for u2.
    tight = build_delivery(
        M1,
        1,
        cursor=1,
        round_number=3,
        messages=msgs,
        bound_seq=None,
        max_chars=len(full.text) - 10,
        beyond=("C-0001.n2",),
    )
    assert tight is not None
    assert tight.omitted == ("C-0001.n3",)
    assert tight.messages == ("C-0001.n4", "C-0001.n5", "C-0001.n6")
    assert tight.text.count("UNIQUE_OMITTED_BODY") == 1
    assert tight.text.count("UNIQUE_INPKG_BODY") == 1
    assert "段落 2-3" in tight.text


def test_attachments_collected_deduplicated_and_filtered_by_kept() -> None:
    msgs = [
        _msg(1, 1, round_number=1, text="old " + ("A" * 100), attachments=(U1,)),
        _msg(2, 2, round_number=2, text="m2", attachments=(U2, U3)),
        _msg(3, 3, round_number=2, text="m3", attachments=(U2,)),
    ]
    pkg = build_delivery(
        M1, 1, cursor=0, round_number=2, messages=msgs, bound_seq=None, max_chars=180
    )
    assert pkg is not None
    assert pkg.omitted == ("C-0001.n1",)
    assert pkg.attachments == (U2, U3)
    assert U2 in pkg.text
    assert U3 in pkg.text


def test_unsorted_messages_are_ordered_by_seq() -> None:
    msgs = [
        _msg(3, 3, round_number=1, text="third"),
        _msg(1, 1, round_number=1, text="first"),
        _msg(2, 2, round_number=1, text="second"),
    ]
    pkg = build_delivery(
        M1, 1, cursor=0, round_number=1, messages=msgs, bound_seq=None, max_chars=10_000
    )
    assert pkg is not None
    assert pkg.messages == ("C-0001.n1", "C-0001.n2", "C-0001.n3")
    assert pkg.upto_seq == 3


# ---------------------------------------------------------------------------- T-195 names

NAMES = {M1: "Claude", M2: "审稿人"}


def test_header_and_quote_carry_name_and_id() -> None:
    quote = Quote(message="C-0001.n1", author=M2, round=1, excerpt="")
    msgs = [_msg(1, 1, author=M1, text="hi"), _msg(2, 2, quotes=(quote,), text="ask")]
    pkg = build_delivery("C-0001.m3", 1, 0, 1, msgs, bound_seq=None, max_chars=10_000, names=NAMES)
    assert pkg is not None
    assert "[Claude（C-0001.m1） · 第 1 轮 · C-0001.n1]" in pkg.text  # noqa: RUF001
    assert "[用户 · 第 1 轮 · C-0001.n2]" in pkg.text
    assert "> 引用 C-0001.n1 (审稿人（C-0001.m2）, 第 1 轮)" in pkg.text  # noqa: RUF001


def test_unknown_member_falls_back_to_the_id_and_service_stays_fixed() -> None:

    assert author_label("C-0001.m9", NAMES) == "C-0001.m9"
    assert author_label("C-0001.m9") == "C-0001.m9"
    assert author_label(SERVICE_AUTHOR, NAMES) == "Orchestra"
    assert author_label(USER_AUTHOR, NAMES) == "用户"


def test_vendor_labels_match_the_console_ui() -> None:

    assert [vendor_label(v) for v in ("claude", "codex", "agy")] == ["Claude", "Codex", "Gemini"]


def test_member_names_use_custom_name_else_vendor_and_keep_removed_members() -> None:

    run = ConsoleRun()
    conversation = run.conversation()
    named = run.member(conversation, Vendor.CLAUDE)
    gemini = run.member(conversation, Vendor.AGY)
    gone = run.member(conversation, Vendor.CODEX)
    bodies = MemoryBodies()
    bodies.write_member(named, StoredMember(name="  审稿人 "))
    run.do(ConsoleMemberRemoved(member=gone), CONSOLE)
    names = member_names(run.state, bodies, conversation)
    assert names == {named: "审稿人", gemini: "Gemini", gone: "Codex"}
