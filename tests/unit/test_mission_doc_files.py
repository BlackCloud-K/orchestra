"""T-071: the mission's documents, ``.orchestra/missions/<M>/docs/``: names, text, files."""

import asyncio
from hashlib import sha256
from pathlib import Path

import pytest

from orchestra.kernel import mission_docs as docs
from orchestra.kernel.mission_docs import DocError

M = "M-0001"


@pytest.mark.parametrize(
    "name",
    ["plan.md", "notes/api.md", "a", "A-b_c.1.txt", "x" * 100, "d/e", "v1.2/file-3.md"],
)
def test_simple_relative_names_are_accepted(name: str) -> None:
    assert docs.check_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "..",
        "../plan.md",
        "a/../b.md",
        "/etc/passwd",
        "C:/x.md",
        "C:\\x.md",
        "a\\b.md",
        "notes\\..\\x.md",
        "a/b/c.md",  # one level of folder at most
        ".hidden",
        "a/.hidden",
        "trailing.",
        "sp ace.md",
        "naïve.md",
        "x" * 101,
        "CON",
        "nul.txt",
        "dir/COM1.md",
        "a//b",
        "a/",
    ],
)
def test_names_that_could_leave_the_folder_or_confuse_windows_are_refused(name: str) -> None:
    with pytest.raises(DocError) as caught:
        docs.check_name(name)
    assert "Use a name like" in str(caught.value)  # the message says what to do next


def test_text_is_stored_as_utf8_with_lf_and_one_final_newline() -> None:
    assert docs.encode("a\r\nb\rc\n\n\n") == b"a\nb\nc\n"
    assert docs.encode("计划\n") == "计划\n".encode()


def test_text_with_a_nul_or_over_the_cap_is_refused() -> None:
    with pytest.raises(DocError, match="NUL"):
        docs.encode("a\x00b")
    with pytest.raises(DocError, match="Split it"):
        docs.encode("x" * docs.MAX_DOC_BYTES)
    assert len(docs.encode("x" * (docs.MAX_DOC_BYTES - 1))) == docs.MAX_DOC_BYTES


async def test_write_read_list_round_trip_with_digests(tmp_path: Path) -> None:
    root = tmp_path / ".orchestra"
    data = docs.encode("# Plan\n\nstep one\n")
    digest = await docs.write_doc(root, M, "plan.md", data)
    assert digest == sha256(data).hexdigest()
    await docs.write_doc(root, M, "notes/api.md", docs.encode("api"))
    assert (root / "missions" / M / "docs" / "plan.md").read_bytes() == data
    assert await docs.read_doc(root, M, "plan.md") == "# Plan\n\nstep one\n"
    assert await docs.read_doc(root, M, "missing.md") is None
    listed = await docs.list_docs(root, M)
    assert [d.name for d in listed] == ["notes/api.md", "plan.md"]
    assert listed[1].size == len(data) and listed[1].sha256 == digest


async def test_rewriting_replaces_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    root = tmp_path / ".orchestra"
    await docs.write_doc(root, M, "plan.md", docs.encode("one"))
    await docs.write_doc(root, M, "plan.md", docs.encode("two"))
    assert await docs.read_doc(root, M, "plan.md") == "two\n"
    folder = root / "missions" / M / "docs"
    assert sorted(p.name for p in folder.iterdir()) == ["plan.md"]


async def test_requirements_md_keeps_its_original_place_and_is_listed_first(
    tmp_path: Path,
) -> None:
    root = tmp_path / ".orchestra"
    await docs.write_doc(root, M, "plan.md", docs.encode("p"))
    await docs.write_doc(root, M, "requirements.md", docs.encode("r"))
    assert (root / "missions" / M / "requirements.md").read_text(encoding="utf-8") == "r\n"
    assert not (root / "missions" / M / "docs" / "requirements.md").exists()
    assert [d.name for d in await docs.list_docs(root, M)] == ["requirements.md", "plan.md"]
    assert await docs.read_doc(root, M, "requirements.md") == "r\n"


async def test_a_mission_keeps_a_bounded_number_of_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docs, "MAX_DOCS", 2)
    root = tmp_path / ".orchestra"
    await docs.write_doc(root, M, "a.md", b"a\n")
    await docs.write_doc(root, M, "b.md", b"b\n")
    await docs.write_doc(root, M, "a.md", b"again\n")  # a rewrite is not a new document
    with pytest.raises(DocError, match="already keeps 2 documents"):
        await docs.write_doc(root, M, "c.md", b"c\n")


async def test_a_bad_name_never_touches_the_disk(tmp_path: Path) -> None:
    root = tmp_path / ".orchestra"
    with pytest.raises(DocError):
        await docs.write_doc(root, M, "../escape.md", b"x\n")
    with pytest.raises(DocError):
        await docs.read_doc(root, M, "..\\escape.md")
    assert not root.exists()


def test_a_work_order_names_a_document_by_its_canonical_path() -> None:
    prefix = docs.docs_prefix(M)
    assert prefix == ".orchestra/missions/M-0001/docs/"
    assert docs.workspace_copy(M, prefix + "plan.md") == ".orchestra-task/docs/plan.md"
    assert docs.workspace_copy(M, prefix.replace("/", "\\") + "n\\a.md") == (
        ".orchestra-task/docs/n/a.md"
    )
    assert docs.workspace_copy(M, "src/loader.py") is None
    assert docs.workspace_copy("M-0002", prefix + "plan.md") is None  # another mission's


async def test_referenced_documents_are_copied_into_the_workspace(tmp_path: Path) -> None:
    root = tmp_path / ".orchestra"
    workspace = tmp_path / "wt"
    workspace.mkdir()
    await docs.write_doc(root, M, "plan.md", docs.encode("the plan"))
    await docs.write_doc(root, M, "notes/api.md", docs.encode("api notes"))
    prefix = docs.docs_prefix(M)
    missing = await docs.copy_inputs(
        root,
        M,
        ("src/loader.py", prefix + "plan.md", prefix + "notes/api.md", prefix + "gone.md"),
        workspace,
    )
    assert missing == (prefix + "gone.md",)
    assert (workspace / ".orchestra-task/docs/plan.md").read_text(encoding="utf-8") == "the plan\n"
    assert (workspace / ".orchestra-task/docs/notes/api.md").read_text(encoding="utf-8") == (
        "api notes\n"
    )
    assert not (workspace / "src").exists()  # ordinary input files are the checkout's business


async def test_a_reference_that_climbs_out_is_reported_not_copied(tmp_path: Path) -> None:
    root = tmp_path / ".orchestra"
    workspace = tmp_path / "wt"
    workspace.mkdir()
    (root / "missions" / M).mkdir(parents=True)
    (root / "secret.txt").write_text("no\n", encoding="utf-8")
    entry = docs.docs_prefix(M) + "../../../secret.txt"
    assert await asyncio.to_thread(docs.workspace_copy, M, entry) is not None
    assert await docs.copy_inputs(root, M, (entry,), workspace) == (entry,)
    assert not (workspace / ".orchestra-task").exists()
