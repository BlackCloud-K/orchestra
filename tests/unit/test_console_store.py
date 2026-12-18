"""T-130 (W2): the private file store of the Console V2."""

from pathlib import Path

import pytest

from orchestra.kernel.console.store import (
    CONSOLE_DIR,
    ConsoleStoreError,
    FileConsoleStore,
    StoredMember,
    UploadTooLargeError,
    console_store,
    safe_file_name,
)
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalPrompt,
    DeliveryPackage,
    Quote,
    StoredConversation,
    StoredMessage,
    StoredPartial,
    StoredProject,
)


def _store(tmp_path: Path, max_upload_bytes: int = 1024) -> FileConsoleStore:
    ids = iter(f"{n:016x}" for n in range(1, 100))
    return FileConsoleStore(
        tmp_path / "console", new_upload_id=lambda: next(ids), max_upload_bytes=max_upload_bytes
    )


def test_every_body_reads_back_as_written(tmp_path: Path) -> None:
    store = _store(tmp_path)
    project = StoredProject(title="工程", path="D:/work/工程")
    conversation = StoredConversation(title="讨论", cwd="D:/work/工程")
    message = StoredMessage(
        text="第一行\n第二行",
        quotes=(Quote(message="C-0001.n1", author="user", round=1, excerpt="片段"),),
        attachments=("U-0000000000000001",),
    )
    partial = StoredPartial(text="写到一半", steps=3)
    package = DeliveryPackage(
        member="C-0001.m1", generation=1, round=2, upto_seq=9, messages=("C-0001.n1",), text="t"
    )
    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="运行命令",
        detail="git status",
        options=(
            ApprovalOption(id="yes", label="允许", allow=True),
            ApprovalOption(id="no", label="拒绝", allow=False),
        ),
    )
    store.write_project("P-0001", project)
    store.write_conversation("C-0001", conversation)
    store.write_member("C-0001.m1", StoredMember(name="审稿人"))
    store.write_message("C-0001.n2", message)
    store.write_partial("C-0001.t1", partial)
    store.write_package("C-0001.t1", package)
    store.write_approval("C-0001.a1", prompt)

    assert store.read_project("P-0001") == project
    assert store.read_conversation("C-0001") == conversation
    assert store.read_member("C-0001.m1") == StoredMember(name="审稿人")
    assert store.read_message("C-0001.n2") == message
    assert store.read_partial("C-0001.t1") == partial
    assert store.read_package("C-0001.t1") == package
    assert store.read_approval("C-0001.a1") == prompt
    assert (tmp_path / "console" / "messages" / "C-0001" / "C-0001.n2.json").is_file()
    assert (tmp_path / "console" / "turns" / "C-0001.t1.partial.json").is_file()
    # Atomic writes leave no temporary files behind; text is UTF-8 with LF only.
    files = [p for p in (tmp_path / "console").rglob("*") if p.is_file()]
    assert not [p for p in files if p.name.endswith(".tmp")]
    assert all(b"\r\n" not in p.read_bytes() for p in files)
    assert "第一行" in (tmp_path / "console/messages/C-0001/C-0001.n2.json").read_text("utf-8")


def test_a_rewrite_replaces_the_body(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_conversation("C-0001", StoredConversation(title="a", cwd="x"))
    store.write_conversation("C-0001", StoredConversation(title="b", cwd="x"))
    assert store.read_conversation("C-0001") == StoredConversation(title="b", cwd="x")


def test_missing_bodies_read_as_none(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.read_project("P-0001") is None
    assert store.read_conversation("C-0001") is None
    assert store.read_member("C-0001.m1") is None
    assert store.read_message("C-0001.n1") is None
    assert store.read_partial("C-0001.t1") is None
    assert store.read_package("C-0001.t1") is None
    assert store.read_approval("C-0001.a1") is None


def test_a_damaged_body_names_the_file_and_what_to_do(tmp_path: Path) -> None:
    store = _store(tmp_path)
    path = tmp_path / "console" / "conversations" / "C-0001.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"title": 3}', encoding="utf-8")
    with pytest.raises(ConsoleStoreError, match=r"damaged.*restore it"):
        store.read_conversation("C-0001")


def test_an_unreadable_path_is_a_store_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # A directory where the file should be: reading it fails with an OS error.
    (tmp_path / "console" / "projects" / "P-0001.json").mkdir(parents=True)
    with pytest.raises(ConsoleStoreError, match="cannot read"):
        store.read_project("P-0001")


@pytest.mark.parametrize(
    "bad", ["../C-0001", "C-0001/../../x", "C-1", "P-0001", "C-0001.m1\\..", ""]
)
def test_a_malformed_id_never_becomes_a_path(tmp_path: Path, bad: str) -> None:
    store = _store(tmp_path)
    with pytest.raises(ConsoleStoreError, match="is not a conversation id"):
        store.write_conversation(bad, StoredConversation(title="t", cwd="c"))
    with pytest.raises(ConsoleStoreError, match="is not a message id"):
        store.read_message(bad)
    assert not (tmp_path / "x").exists()


def test_an_upload_is_stored_under_a_new_id_with_a_clean_name(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.save_upload("..\\..\\evil:name?.txt", b"hello")
    second = store.save_upload("报告.pdf", b"%PDF")
    assert first == "U-0000000000000001"
    assert second == "U-0000000000000002"
    path = store.upload_path(first)
    assert path is not None
    assert path.name == "evil_name_.txt"
    assert path.read_bytes() == b"hello"
    assert path.is_relative_to(tmp_path / "console" / "uploads")
    second_path = store.upload_path(second)
    assert second_path is not None
    assert second_path.name == "报告.pdf"


def test_an_unknown_or_malformed_upload_has_no_path(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.upload_path("U-00000000000000ff") is None
    assert store.upload_path("../../secret") is None
    (tmp_path / "console" / "uploads" / "U-00000000000000aa").mkdir(parents=True)
    assert store.upload_path("U-00000000000000aa") is None


def test_an_upload_over_the_limit_is_refused_and_leaves_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path, max_upload_bytes=4)
    with pytest.raises(UploadTooLargeError, match="over the limit"):
        store.save_upload("big.bin", b"12345")
    assert not (tmp_path / "console" / "uploads").exists()


def test_a_taken_upload_id_is_skipped(tmp_path: Path) -> None:
    store = _store(tmp_path)
    (tmp_path / "console" / "uploads" / "U-0000000000000001").mkdir(parents=True)
    assert store.save_upload("a.txt", b"a") == "U-0000000000000002"


def test_no_free_upload_id_is_an_error(tmp_path: Path) -> None:
    store = FileConsoleStore(tmp_path / "console", new_upload_id=lambda: "0" * 16)
    store.save_upload("a.txt", b"a")
    with pytest.raises(ConsoleStoreError, match="free upload id"):
        store.save_upload("b.txt", b"b")


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("a/b/c.txt", "c.txt"),
        ("C:\\Users\\x\\d.md", "d.md"),
        ("con.txt", "_con.txt"),
        ("LPT1", "_LPT1"),
        ("...", "file"),
        ("", "file"),
        ("x" * 200 + ".png", "x" * 116 + ".png"),
        ("y" * 200, "y" * 120),
    ],
)
def test_file_names_are_safe_on_windows(raw: str, clean: str) -> None:
    assert safe_file_name(raw) == clean


def test_the_store_lives_under_the_state_directory(tmp_path: Path) -> None:
    store = console_store(tmp_path, max_upload_bytes=10)
    assert store.root == tmp_path / CONSOLE_DIR
