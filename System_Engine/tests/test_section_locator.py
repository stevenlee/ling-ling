"""Section-addressed Q&A: "§2.1 of <doc>" loads the Parts that hold §2.1."""

import os

os.environ.setdefault("LLM_PROVIDER", "vllm")

from unittest.mock import MagicMock

import pytest

from services import section_locator
from services.section_locator import heading_label, locate_section_parts, parse_section_refs

DOC = "Proving Things About JEPA Representations"

# Raw source as archived at ingestion. "  " mirrors the real paper's
# heading spacing. §2.2 is short enough to start and end inside one Part.
RAW = (
    f"## {DOC}\n\nPreamble text.\n\n"
    "## 1  Introduction\n\nIntro body.\n\n"
    "## 2  Shared Positives\n\nChapter two lead.\n\n"
    "### 2.1  The Theorem\n\nTheorem setup.\n\n"
    "#### World and pairs.\n\nMore theorem detail.\n\n"
    "```python\n# 2.1 not a heading inside a fence\n```\n\n"
    "Theorem conclusion.\n\n"
    "### 2.2  When Positives Differ\n\nShort section.\n\n"
    "### 2.3  Views\n\nViews body text that goes on.\n\n"
    "## 12  Later Chapter\n\nTwelve body.\n\n"
    "## Appendix A Proofs\n\nProof lead.\n\n"
    "### A.1  Notation\n\nNotation body.\n"
)


def _cut(marker: str) -> int:
    return RAW.index(marker)


# Part boundaries (char offsets into RAW) and the END-boundary section_path the
# splitter records for each Part.
_BOUNDS = [
    (0, _cut("## 2 "), ["Intro", "1  Introduction"]),
    (
        _cut("## 2 "),
        _cut("#### World"),
        ["Intro", "2  Shared Positives", "2.1  The Theorem"],
    ),
    (
        _cut("#### World"),
        _cut("Theorem conclusion."),
        ["Intro", "2  Shared Positives", "2.1  The Theorem", "World and pairs."],
    ),
    (
        _cut("Theorem conclusion."),
        _cut("Views body"),
        ["Intro", "2  Shared Positives", "2.3  Views"],
    ),
    (_cut("Views body"), _cut("## 12"), ["Intro", "2  Shared Positives", "2.3  Views"]),
    (_cut("## 12"), _cut("## Appendix"), ["Intro", "12  Later Chapter"]),
    (_cut("## Appendix"), len(RAW), ["Intro", "Appendix A Proofs", "A.1  Notation"]),
]


def _write_part(folder, n, start, end, section_path, *, spans=True):
    lines = ["---", f"title: {DOC} (Part {n})", f"part: {n}"]
    if spans:
        lines += [f"source_start_char: {start}", f"source_end_char: {end}"]
    lines.append("section_path:")
    lines += [f"- '{level}'" for level in section_path]
    lines += ["---", "", f"# Part {n} body", "", f"PART-{n}-TEXT"]
    (folder / f"{DOC} (Part {n}).md").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def vault(tmp_path, monkeypatch):
    pages, raw = tmp_path / "pages", tmp_path / "raw"
    folder = pages / DOC
    folder.mkdir(parents=True)
    raw.mkdir()
    (raw / f"{DOC}.md").write_text(RAW, encoding="utf-8")
    for n, (start, end, path) in enumerate(_BOUNDS, start=1):
        _write_part(folder, n, start, end, path)
    (pages / "Unrelated Short").mkdir()
    monkeypatch.setattr(section_locator, "PAGES_DIR", pages)
    monkeypatch.setattr(section_locator, "RAW_CONSOLIDATE_DIR", raw)
    monkeypatch.setattr(section_locator.settings, "SECTION_LOCATE_MAX_PARTS", 4)
    return {"pages": pages, "raw": raw, "folder": folder}


def _parts(question, explicit=None, **kw):
    parts, total = locate_section_parts(question, explicit or [], **kw)
    return [p.part for p in parts], total


# ── parsing ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "question, labels",
    [
        ("請解釋 §2.1 的定理", ["2.1"]),
        ("see § 3.2.1 please", ["3.2.1"]),
        ("What does Section 2 claim?", ["2"]),
        ("in sec. 4 they show", ["4"]),
        ("第 2.1 節講什麼", ["2.1"]),
        ("第3章的重點", ["3"]),
        ("Appendix A proofs", ["a"]),
        ("附錄 B 的推導", ["b"]),
        ("§A.1 notation", ["a.1"]),
        ("§2.1 and §2.1 again, plus §2.2", ["2.1", "2.2"]),
    ],
)
def test_parse_section_refs(question, labels):
    assert parse_section_refs(question) == labels


@pytest.mark.parametrize(
    "question",
    ["upgrade to version 2.1", "Python 3.12 改了什麼", "這份檔案 2.1 GB", "the A team", ""],
)
def test_parse_ignores_numbers_without_a_section_marker(question):
    assert parse_section_refs(question) == []


@pytest.mark.parametrize(
    "heading, label",
    [
        ("2.1  The Platonic Representation Theorem", "2.1"),
        ("Appendix A Proofs", "a"),
        ("A.1  Notation and Objectives", "a.1"),
        ("Section 4 Results", "4"),
        ("第 3 章 結論", "3"),
        ("12.1 Foo", "12.1"),
        ("A Framework for Frontier AI", None),
        ("Objectives of the form ().", None),
    ],
)
def test_heading_label(heading, label):
    assert heading_label(heading) == label


# ── locating ──────────────────────────────────────────────────────────────


def test_replayed_question_locates_the_section_not_the_appendix(vault):
    # Live 2026-11-06: the title was typed with different spacing and no link,
    # and similarity retrieval returned the appendix Part instead of §2.1.
    question = "根據 Proving Things About JEPA  Representations 的 §2.1，在哪些假設下成立？請引用。"

    parts, total = _parts(question)

    assert parts == [2, 3, 4]
    assert total == 3
    assert 7 not in parts


def test_short_section_inside_one_part_is_found_from_raw_spans(vault):
    # §2.2 starts and ends inside Part 4, whose END-boundary section_path says
    # 2.3 — the section_path alone cannot see it.
    assert _parts(f"§2.2 of [[{DOC}]]") == ([4], 1)
    assert (
        section_locator._locate_by_section_path(
            section_locator._part_pages(vault["folder"]), ["2.2"]
        )
        == []
    )


def test_chapter_label_does_not_match_a_longer_number(vault):
    parts, _ = _parts(f"Section 2 of [[{DOC}]]")
    assert 6 not in parts  # chapter 12
    assert parts == [2, 3, 4, 5]


def test_fenced_code_comment_is_not_a_heading(vault):
    spans = section_locator._section_spans(RAW, ["2.1"])
    assert [label for _, _, label, _ in spans] == ["2.1"]


def test_appendix_and_lettered_subsection(vault):
    assert _parts(f"[[{DOC}]] Appendix A") == ([7], 1)
    assert _parts(f"[[{DOC}]] §A.1") == ([7], 1)


def test_part_link_resolves_to_its_document(vault):
    assert _parts(f"[[{DOC} (Part 9)]] 的 §2.1")[0] == [2, 3, 4]


def test_cap_reports_total_before_truncation(vault):
    parts, total = _parts(f"Section 2 of [[{DOC}]]", max_parts=2)
    assert parts == [2, 3]
    assert total == 4


def test_falls_back_to_section_path_without_raw_source(vault):
    (vault["raw"] / f"{DOC}.md").unlink()
    # END-boundary paths: Parts 2 and 3 end inside 2.1.
    assert _parts(f"§2.1 of [[{DOC}]]") == ([2, 3], 2)


def test_falls_back_when_parts_lack_char_spans(vault):
    for n, (start, end, path) in enumerate(_BOUNDS, start=1):
        _write_part(vault["folder"], n, start, end, path, spans=False)
    assert _parts(f"§2.1 of [[{DOC}]]") == ([2, 3], 2)


@pytest.mark.parametrize(
    "question",
    [
        f"§9.9 of [[{DOC}]]",  # no such section
        "§2.1 of a document nobody ingested",  # no identifiable document
        "這篇 JEPA 論文的主要貢獻是什麼？",  # no section marker
    ],
)
def test_returns_nothing_when_section_or_document_is_unknown(vault, question):
    assert _parts(question) == ([], 0)


def test_question_without_section_never_touches_the_filesystem(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("filesystem touched for an ordinary question")

    monkeypatch.setattr(section_locator, "_document_dirs", boom)
    assert locate_section_parts("What is a JEPA?", ["Some Doc"]) == ([], 0)


# ── default Q&A integration ───────────────────────────────────────────────


def _run_chat(monkeypatch, tmp_path, question, *, resolve=None, relevant=None):
    from watchers.prompt_watcher import PromptWatcher

    llm = MagicMock()
    llm.answer_query.return_value = "answer"
    llm.current_trace_ids.return_value = []
    llm.current_run_id.return_value = None
    rag = MagicMock()
    rag.query_similar_notes.return_value = (
        relevant if relevant is not None else ["RAG-SIMILAR-NOTE"]
    )
    resolve = resolve or MagicMock(return_value=[])
    monkeypatch.setattr("services.command_dispatcher._resolve_source_paths", resolve)
    out = tmp_path / "from_llm"
    out.mkdir(exist_ok=True)
    monkeypatch.setattr("services.command_dispatcher.FROM_LLM_DIR", out)

    prompt = tmp_path / "ask.md"
    prompt.write_text(question, encoding="utf-8")
    watcher = PromptWatcher(llm, rag)
    monkeypatch.setattr(watcher, "_archive_raw", MagicMock())
    watcher.process_prompt(prompt)
    _, context = llm.answer_query.call_args[0]
    return context, resolve


def test_chat_loads_located_parts_instead_of_the_whole_document(vault, monkeypatch, tmp_path):
    context, resolve = _run_chat(monkeypatch, tmp_path, f"[[{DOC}]] 的 §2.1 在說什麼？")

    assert [c.args[0] for c in resolve.call_args_list] == []  # whole doc not loaded
    for n in (2, 3, 4):
        assert f"PART-{n}-TEXT" in context
    assert "PART-7-TEXT" not in context
    assert "章節定位：§2.1" in context
    assert "source_start_char" not in context  # frontmatter stripped
    assert context.index("PART-2-TEXT") < context.index("PART-3-TEXT")
    assert "RAG-SIMILAR-NOTE" in context


def test_chat_keeps_explicit_part_links_and_says_when_capped(vault, monkeypatch, tmp_path):
    monkeypatch.setattr(section_locator.settings, "SECTION_LOCATE_MAX_PARTS", 2)
    part_path = MagicMock()
    part_path.read_text.return_value = "EXPLICIT-PART-9"
    resolve = MagicMock(return_value=[(part_path, "direct")])

    context, resolve = _run_chat(
        monkeypatch,
        tmp_path,
        f"Section 2 of [[{DOC}]] and [[{DOC} (Part 9)]]",
        resolve=resolve,
    )

    assert [c.args[0] for c in resolve.call_args_list] == [f"{DOC} (Part 9)"]
    assert "EXPLICIT-PART-9" in context
    assert "共涵蓋 4 個 Part" in context and "只載入前 2 個" in context


def test_chat_still_answers_when_section_lookup_fails(vault, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise RuntimeError("frontmatter exploded")

    monkeypatch.setattr("services.command_dispatcher.locate_section_parts", boom)
    doc_path = MagicMock()
    doc_path.read_text.return_value = "WHOLE-DOC-TEXT"
    context, resolve = _run_chat(
        monkeypatch,
        tmp_path,
        f"[[{DOC}]] 的 §2.1",
        resolve=MagicMock(return_value=[(doc_path, "stitched")]),
    )

    assert "WHOLE-DOC-TEXT" in context  # falls back to the plain link load
    assert "RAG-SIMILAR-NOTE" in context


def test_locates_using_prepared_coordinates_after_removing_contents(vault):
    from services.source_prep import prepare_source

    archived = (
        "## Contents\n\n"
        + "Entry\n" * 50
        + "\n## 1 Introduction\n\nIntro text.\n\n"
        + "## 2 Evidence\n\nThe requested evidence.\n"
    )
    (vault["raw"] / f"{DOC}.md").write_text(archived, encoding="utf-8")
    prepared, _ = prepare_source(archived)
    for path in vault["folder"].glob("*.md"):
        path.unlink()
    boundary = prepared.index("## 2")
    for n, (start, end) in enumerate(((0, boundary), (boundary, len(prepared))), start=1):
        _write_part(vault["folder"], n, start, end, [])
        path = vault["folder"] / f"{DOC} (Part {n}).md"
        text = path.read_text(encoding="utf-8")
        lines = (
            f"source_start_line: {prepared.count(chr(10), 0, start) + 1}\n"
            f"source_end_line: {prepared.count(chr(10), 0, end) + 1}\n"
        )
        path.write_text(text.replace("section_path:", lines + "section_path:", 1), encoding="utf-8")

    assert _parts(f"[[{DOC}]] §2") == ([2], 1)


def test_unreadable_located_part_allows_whole_document_fallback(vault, monkeypatch):
    from pathlib import Path

    from services.command_dispatcher import load_section_sources

    part = section_locator.SectionPart(
        f"{DOC} (Part 2)", vault["folder"] / "vanished.md", 2, "2.1", "The Theorem"
    )
    monkeypatch.setattr(
        "services.command_dispatcher.locate_section_parts", lambda *args: ([part], 1)
    )
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        if path == part.path:
            raise PermissionError("injected read failure")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    sources, located_docs = load_section_sources(f"[[{DOC}]] §2.1", [DOC])

    assert located_docs == set()
    assert "1 個 Part 無法讀取" in sources[0]


def test_chat_caps_oversized_retrieval_snippet_after_section_sources(vault, monkeypatch, tmp_path):
    snippet = "### [來自筆記: Oversized]\n" + "x" * 25_000 + "LATE-TEXT"
    context, _ = _run_chat(
        monkeypatch,
        tmp_path,
        f"[[{DOC}]] 的 §2.1",
        relevant=[snippet, "NEXT-RESULT"],
    )

    assert context.index("PART-2-TEXT") < context.index("Oversized")
    assert snippet[:20_000] in context and snippet[:20_001] not in context
    assert "LATE-TEXT" not in context
    assert "此檢索片段僅提供開頭" in context
    assert "NEXT-RESULT" in context


def test_chat_preserves_both_linked_sources_when_they_fill_the_context_budget(
    monkeypatch, tmp_path
):
    first, second = tmp_path / "First.md", tmp_path / "Second.md"
    first.write_text("a" * 20_000, encoding="utf-8")
    second.write_text("b" * 20_000, encoding="utf-8")
    resolve = MagicMock(side_effect=[[(first, "direct")], [(second, "direct")]])
    context, _ = _run_chat(
        monkeypatch,
        tmp_path,
        "比較 [[First]] 和 [[Second]]",
        resolve=resolve,
        relevant=["SUPPLEMENTAL RESULT"],
    )

    assert first.read_text(encoding="utf-8") in context
    assert second.read_text(encoding="utf-8") in context
    assert "SUPPLEMENTAL RESULT" not in context


def test_chat_keeps_retrieval_when_linked_sources_are_only_openings(monkeypatch, tmp_path):
    first, second = tmp_path / "First.md", tmp_path / "Second.md"
    first.write_text("a" * 30_000, encoding="utf-8")
    second.write_text("b" * 30_000, encoding="utf-8")
    resolve = MagicMock(side_effect=[[(first, "direct")], [(second, "direct")]])
    context, _ = _run_chat(
        monkeypatch,
        tmp_path,
        "比較 [[First]] 和 [[Second]]",
        resolve=resolve,
        relevant=["LATE-PASSAGE-A" + "x" * 8_000, "LATE-PASSAGE-B", "z" * 50_000],
    )

    assert "LATE-PASSAGE-A" in context and "LATE-PASSAGE-B" in context
    # The room comes out of the openings: adding it on top overflowed the
    # model's context and dropped the question itself (2026-12-22, live).
    assert len(context) < 40_000 + 1_000
    assert abs(context.count("a" * 100) - context.count("b" * 100)) <= 1


def test_openings_stay_full_when_there_is_nothing_to_retrieve():
    from services.command_dispatcher import _LINKED_SOURCE_TRUNCATED, make_room_for_retrieval

    opening = "a" * 20_000 + _LINKED_SOURCE_TRUNCATED
    assert make_room_for_retrieval([opening], 0) == [opening]


def test_making_room_never_shortens_complete_sources():
    from services.command_dispatcher import _LINKED_SOURCE_TRUNCATED, make_room_for_retrieval

    complete, opening = "c" * 20_000, "a" * 20_000 + _LINKED_SOURCE_TRUNCATED
    kept, cut = make_room_for_retrieval([complete, opening], 16_000)
    assert kept == complete
    assert cut.endswith(_LINKED_SOURCE_TRUNCATED)
    assert len(kept) + len(cut) + 16_000 <= 40_000

    # Even with no room left, an opening keeps a readable minimum.
    *_, tiny = make_room_for_retrieval([complete, complete, opening], 16_000)
    assert 1_900 <= len(tiny) <= 2_000


def _record_lines(vault, n, *, shift=0):
    """Add recorded line numbers to a Part, optionally from another version."""
    path = vault["folder"] / f"{DOC} (Part {n}).md"
    start, end, _ = _BOUNDS[n - 1]
    lines = (
        f"source_start_line: {RAW.count(chr(10), 0, start) + 1 + shift}\n"
        f"source_end_line: {RAW.count(chr(10), 0, end) + 1 + shift}\n"
    )
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("section_path:", lines + "section_path:", 1), encoding="utf-8")


def test_one_mismatched_part_does_not_disable_raw_lookup(vault):
    for n in range(1, len(_BOUNDS) + 1):
        _record_lines(vault, n, shift=2 if n == 1 else 0)

    # §2.2 sits inside Part 4 and is absent from every section_path.
    parts, total = locate_section_parts(f"[[{DOC}]] §2.2", [])
    assert [p.part for p in parts] == [4] and total == 1
    assert not parts[0].approximate


def test_mismatched_part_fills_a_gap_as_approximate(vault):
    for n in range(1, len(_BOUNDS) + 1):
        _record_lines(vault, n, shift=2 if n == 4 else 0)

    parts, total = locate_section_parts(f"[[{DOC}]] §2.2", [])
    assert [p.part for p in parts] == [4] and total == 1
    assert parts[0].approximate


def test_leftover_part_from_an_older_ingest_is_not_matched_by_offset(vault):
    for n in range(1, len(_BOUNDS) + 1):
        _record_lines(vault, n)
    start, end = _BOUNDS[3][:2]
    _write_part(vault["folder"], 8, start, end, ["Unrelated"])
    path = vault["folder"] / f"{DOC} (Part 8).md"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("section_path:", "source_start_line: 999\nsection_path:", 1), encoding="utf-8"
    )

    assert _parts(f"[[{DOC}]] §2.2") == ([4], 1)


def test_mostly_mismatched_parts_still_fall_back_to_section_path(vault):
    for n in range(1, len(_BOUNDS) + 1):
        _record_lines(vault, n, shift=2 if n <= 4 else 0)

    parts, _ = locate_section_parts(f"[[{DOC}]] §2.1", [])
    assert parts and all(p.approximate for p in parts)


# ── retrieval per truncated document ──────────────────────────────────────


def _long_document(tmp_path, name, parts=2):
    folder = tmp_path / name
    folder.mkdir()
    stitched = folder / f"{name} (Stitched).md"
    stitched.write_text("o" * 30_000, encoding="utf-8")
    for n in range(1, parts + 1):
        (folder / f"{name} (Part {n}).md").write_text("p", encoding="utf-8")
    return stitched


def test_each_truncated_document_is_searched_on_its_own(monkeypatch, tmp_path):
    from services.command_dispatcher import load_linked_sources, retrieve_from_truncated

    alpha, beta = _long_document(tmp_path, "Alpha"), _long_document(tmp_path, "Beta")
    short = tmp_path / "Short.md"
    short.write_text("complete", encoding="utf-8")
    paths = {"Alpha": (alpha, "stitched"), "Beta": (beta, "stitched"), "Short": (short, "direct")}
    monkeypatch.setattr(
        "services.command_dispatcher._resolve_source_paths", lambda title: [paths[title]]
    )
    sources, truncated = load_linked_sources(["Alpha", "Beta", "Short"])
    assert len(sources) == 3
    # Complete sources need no search; long ones are searched by Part.
    assert truncated == [
        ["Alpha (Part 1).md", "Alpha (Part 2).md"],
        ["Beta (Part 1).md", "Beta (Part 2).md"],
    ]

    rag = MagicMock()
    rag.query_similar_notes.side_effect = lambda query, top_k, sources: [f"HIT {sources[0]}"]
    found = retrieve_from_truncated(rag, "比較 [[Alpha]] 和 [[Beta]] 的參數", truncated)
    assert found == ["HIT Alpha (Part 1).md", "HIT Beta (Part 1).md"]
    # Titles would pull results toward each introduction.
    for call in rag.query_similar_notes.call_args_list:
        assert "Alpha" not in call.args[0] and "參數" in call.args[0]


def test_searchable_files_use_the_names_on_disk(tmp_path):
    from services.command_dispatcher import _searchable_files

    stitched = _long_document(tmp_path, "Broadly Beneficial", parts=1)
    # The index is case-sensitive; links and macOS paths are not.
    typed = stitched.with_name(stitched.name.upper())
    assert _searchable_files(typed, "synthesis") == [stitched.name]
    assert _searchable_files(stitched, "stitched") == ["Broadly Beneficial (Part 1).md"]
    # An explicit Part link stays limited to that Part.
    part = stitched.with_name("Broadly Beneficial (Part 1).md")
    assert _searchable_files(part, "part") == [part.name]


def test_truncated_documents_share_the_reserve(tmp_path):
    from services.command_dispatcher import _CHAT_RETRIEVAL_RESERVE, retrieve_from_truncated

    hits = {"a.md": "a" * 20_000, "b.md": "b" * 3_000}
    rag = MagicMock()
    rag.query_similar_notes.side_effect = lambda query, top_k, sources: [hits[sources[0]]]
    long_hit, short_hit = retrieve_from_truncated(rag, "[[A]]", [["a.md"], ["b.md"]])
    assert short_hit == hits["b.md"]
    assert long_hit.count("a") == _CHAT_RETRIEVAL_RESERVE - 3_000
    assert rag.query_similar_notes.call_args.args[0] == "[[A]]"  # nothing else to search for


def test_chat_puts_document_passages_before_general_ones(monkeypatch, tmp_path):
    from watchers.prompt_watcher import PromptWatcher

    docs = {n: _long_document(tmp_path, n) for n in ("Alpha", "Beta")}
    monkeypatch.setattr(
        "services.command_dispatcher._resolve_source_paths", lambda t: [(docs[t], "stitched")]
    )
    monkeypatch.setattr("services.command_dispatcher.FROM_LLM_DIR", tmp_path)

    def search(query, top_k=3, sources=None):
        beta = "### [來自筆記: Beta (Part 1)]\n" + "B" * 7_000
        if sources is None:  # the whole-vault search only finds Beta
            return [beta, "### [來自筆記: Beta (Part 2)]\n" + "C" * 7_000]
        return [beta] if "Beta" in sources[0] else ["### [來自筆記: Alpha (Part 2)]\nALPHA-LATE"]

    rag, llm = MagicMock(), MagicMock()
    rag.query_similar_notes.side_effect = search
    llm.answer_query.return_value = "answer"
    llm.current_trace_ids.return_value = []
    llm.current_run_id.return_value = None
    prompt = tmp_path / "ask.md"
    prompt.write_text("比較 [[Alpha]] 和 [[Beta]]", encoding="utf-8")
    watcher = PromptWatcher(llm, rag)
    monkeypatch.setattr(watcher, "_archive_raw", MagicMock())
    watcher.process_prompt(prompt)
    _, context = llm.answer_query.call_args[0]

    assert "ALPHA-LATE" in context
    assert context.count("B" * 7_000) == 1  # found twice, sent once
    assert context.index("Beta (Part 1)") < context.index("Beta (Part 2)")
    assert len(context) < 40_000 + 1_000
