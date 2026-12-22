"""Tests for the LLM-free logic inside services.llm_client.

We don't mock the actual provider here — we only exercise the pure helpers
(YAML parsing, file caching, digest formatting, fallbacks) that run alongside
the LLM call but don't require one.
"""

import json
import os


# Set provider before importing so __init__ doesn't trip on unknown provider.
os.environ.setdefault("LLM_PROVIDER", "vllm")

import pytest

from core.utils import MtimeCache
from services.llm_client import LLMClient
from services.trace_store import TraceStore


# ── MtimeCache ──────────────────────────────────────────────────────


class TestMtimeCache:
    def test_caches_and_returns_content(self, tmp_path):
        p = tmp_path / "x.md"
        p.write_text("hello", encoding="utf-8")
        c = MtimeCache()
        assert c.read(p) == "hello"
        # Confirm we don't re-read by overwriting at the OS level but keeping
        # the same mtime → cached value should still come back.
        # (We test mtime invalidation separately.)
        assert c.read(p) == "hello"

    def test_invalidates_on_mtime_change(self, tmp_path):
        p = tmp_path / "x.md"
        p.write_text("v1", encoding="utf-8")
        c = MtimeCache()
        assert c.read(p) == "v1"

        # Bump mtime forward to force invalidation.
        new_mtime = p.stat().st_mtime + 10
        p.write_text("v2", encoding="utf-8")
        os.utime(p, (new_mtime, new_mtime))
        assert c.read(p) == "v2"

    def test_missing_file_returns_empty(self, tmp_path):
        p = tmp_path / "nope.md"
        c = MtimeCache()
        assert c.read(p) == ""

    def test_deletion_after_cache_returns_empty(self, tmp_path):
        p = tmp_path / "x.md"
        p.write_text("data", encoding="utf-8")
        c = MtimeCache()
        assert c.read(p) == "data"
        p.unlink()
        assert c.read(p) == ""


# ── _hybrid_parse ───────────────────────────────────────────────────


class TestHybridParse:
    def test_yaml_frontmatter(self):
        r = LLMClient._hybrid_parse(
            "---\ntitle: Hello\ntags: [a, b]\ntype: note\n---\n\nBody content"
        )
        assert r["title"] == "Hello"
        assert r["tags"] == ["a", "b"]
        assert r["type"] == "note"
        assert r["content"] == "Body content"

    def test_yaml_fenced(self):
        r = LLMClient._hybrid_parse("```yaml\ntitle: Wrapped\ntags: [x]\n```\n\nBody")
        assert r["title"] == "Wrapped"
        assert r["tags"] == ["x"]

    def test_h1_fallback_when_no_yaml(self):
        r = LLMClient._hybrid_parse("# Some Title\n\nBody")
        assert r["title"] == "Some Title"

    def test_default_when_no_signals(self):
        r = LLMClient._hybrid_parse("just prose")
        assert r["title"] == "Untitled"
        assert r["content"] == "just prose"

    def test_empty_input(self):
        r = LLMClient._hybrid_parse("")
        assert r["title"] == "Untitled"
        assert r["content"] == ""

    def test_yaml_with_pending_concepts(self):
        r = LLMClient._hybrid_parse("---\ntitle: T\npending_concepts: [unfinished]\n---\nBody")
        assert r.get("pending_concepts") == ["unfinished"]

    def test_yaml_with_structured_part_digest(self):
        r = LLMClient._hybrid_parse(
            "---\ntitle: T\npart_digest:\n  thesis: Core claim\n"
            "  key_points: [First point]\n---\nBody"
        )
        assert r["part_digest"] == {
            "thesis": "Core claim",
            "key_points": ["First point"],
        }

    def test_yaml_latex_backslashes_round_trip_without_parse_loss(self):
        formulas = [
            r"$\operatorname{Fmv}_{\langle\emptyset\rangle} = \emptyset$",
            r"$a \neq b$",
        ]
        text = (
            "```yaml\n---\ntitle: Math\ntags: [math]\npart_digest:\n"
            '  thesis: "A mathematical thesis"\n'
            '  key_points: ["One sufficiently detailed point"]\n'
            f'  evidence: ["{formulas[0]}", "{formulas[1]}"]\n'
            "---\n```\nBody"
        )

        result = LLMClient._hybrid_parse(text)

        assert result["title"] == "Math"
        assert result["part_digest"]["evidence"] == formulas
        assert not any(
            ord(char) < 32 and char not in "\n\t"
            for formula in result["part_digest"]["evidence"]
            for char in formula
        )

    def test_yaml_latex_sanitizer_is_idempotent_for_escaped_backslashes(self):
        text = (
            '---\ntitle: "Math"\npart_digest:\n  thesis: "Thesis"\n'
            '  key_points: ["Long enough point"]\n'
            '  evidence: ["$\\\\operatorname{Fmv} = \\\\emptyset$"]\n---\nBody'
        )

        result = LLMClient._hybrid_parse(text)

        assert result["part_digest"]["evidence"] == [r"$\operatorname{Fmv} = \emptyset$"]

    def test_outer_fence_wrap(self):
        text = "```markdown\n---\ntitle: Outer\ntags: [tag]\n---\nBody inside outer fence\n```"
        r = LLMClient._hybrid_parse(text)
        assert r["title"] == "Outer"
        assert r["tags"] == ["tag"]
        assert r["content"] == "Body inside outer fence"

    def test_inner_body_fence_wrap(self):
        text = "---\ntitle: Inner\ntags: [tag]\n---\n```markdown\nBody inside inner fence\n```"
        r = LLMClient._hybrid_parse(text)
        assert r["title"] == "Inner"
        assert r["tags"] == ["tag"]
        assert r["content"] == "Body inside inner fence"

    def test_strict_parse_salvages_standalone_fullwidth_punctuation(self):
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response(
            "---\ntitle: T\npart_digest:\n  thesis: Core\n"
            "  key_points:\n    - One point\n    ．\n---\nClean body"
        )

        assert result.status == "salvaged"
        assert result.value["content"] == "Clean body"
        assert "remove_standalone_punctuation" in result.salvage_actions

    def test_strict_parse_salvages_overindented_digest_list(self):
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response(
            "---\ntitle: T\npart_digest:\n  thesis: Core\n"
            "  key_points:\n        - One point\n  evidence: []\n---\nClean body"
        )

        assert result.status == "salvaged"
        assert result.value["part_digest"]["key_points"] == ["One point"]
        assert "normalize_digest_list_indentation" in result.salvage_actions

    def test_strict_parse_does_not_guess_broken_single_quote_semantics(self):
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response("---\ntitle: T\ntags: ['Bayes' Theorem']\n---\nClean body")

        assert result.status == "invalid"
        assert result.issues == ["yaml_parse_failed"]

    def test_strict_parse_rejects_missing_yaml_contract(self):
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response("Goal: plan\nConstraints: none\nDraft")

        assert result.status == "invalid"
        assert result.issues == ["missing_yaml_header"]

    def test_fenced_yaml_double_close_does_not_steal_mermaid_close(self):
        from services.ingest.entity_quality import assess_entity_body
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response(
            "```yaml\n---\ntitle: T\ntags: [math]\n---\n```\n\n"
            "# Body\n\n```mermaid\ngraph TD\n  A --> B\n```"
        )

        assert result.status == "salvaged"
        assert "strip_orphan_leading_fence" in result.salvage_actions
        assert result.value["content"].count("```") == 2
        assert assess_entity_body(result.value["content"]).clean

    def test_real_unclosed_mermaid_is_not_silently_closed(self):
        from services.ingest.entity_quality import assess_entity_body
        from services.llm.response_parsing import parse_entity_response

        result = parse_entity_response(
            "---\ntitle: T\ntags: [math]\n---\n# Body\n\n```mermaid\ngraph TD\n  A --> B"
        )

        assert "strip_orphan_leading_fence" not in result.salvage_actions
        assert assess_entity_body(result.value["content"]).hard_issues == ["unclosed_code_fence"]


# ── _strip_accidental_frontmatter ────────────────────────────────────


class TestStripAccidentalFrontmatter:
    def test_strips_markdown_fence(self):
        r = LLMClient._strip_accidental_frontmatter("```markdown\n# Hi\nbody\n```")
        assert r == "# Hi\nbody"

    def test_strips_md_fence(self):
        r = LLMClient._strip_accidental_frontmatter("```md\nx\n```")
        assert r == "x"

    def test_strips_body_frontmatter(self):
        r = LLMClient._strip_accidental_frontmatter("---\ntitle: x\n---\n\nBody")
        assert r == "Body"

    def test_empty_input(self):
        assert LLMClient._strip_accidental_frontmatter("") == ""
        assert LLMClient._strip_accidental_frontmatter(None) == ""

    def test_no_changes_when_clean(self):
        assert LLMClient._strip_accidental_frontmatter("# Clean") == "# Clean"


# ── Part digest helpers ─────────────────────────────────────────────


class TestPartDigest:
    def test_apply_defaults_fills_missing_keys(self):
        result = LLMClient._apply_part_digest_defaults({"thesis": "T"}, 3)
        assert result["part"] == 3
        assert result["title"] == "Part 3"
        assert result["thesis"] == "T"
        assert result["key_points"] == []
        assert result["evidence"] == []
        assert result["handoff"] == ""

    def test_apply_defaults_preserves_existing(self):
        given = {"part": 7, "title": "Custom", "key_points": ["a", "b"]}
        result = LLMClient._apply_part_digest_defaults(given, 99)
        assert result["part"] == 7
        assert result["title"] == "Custom"
        assert result["key_points"] == ["a", "b"]

    def test_format_string_passthrough(self):
        assert LLMClient.format_digest_for_prompt("raw text") == "raw text"

    def test_format_dict_emits_sections(self):
        digest = {
            "part": 2,
            "title": "Intro",
            "thesis": "Central claim.",
            "key_points": ["one", "two"],
            "evidence": ["e1"],
            "terms": [],
            "open_questions": [],
            "handoff": "next",
        }
        text = LLMClient.format_digest_for_prompt(digest)
        assert "### Part 2: Intro" in text
        assert "Thesis: Central claim." in text
        assert "- one" in text
        assert "- two" in text
        assert "- (none)" in text  # for the empty `terms`
        assert "next" in text

    def test_format_none_safe(self):
        assert "(empty digest)" in LLMClient.format_digest_for_prompt(None)
        assert "(empty digest)" not in LLMClient.format_digest_for_prompt("x")

    @staticmethod
    def _digest_client(monkeypatch, response, calls):
        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(client, "_get_lang_hint", lambda: "Traditional Chinese")

        def fake_complete_text(**kwargs):
            calls.append(kwargs)
            return response

        monkeypatch.setattr(client, "_complete_text", fake_complete_text)
        return client

    def test_digest_leaves_reasoning_models_thinking_room(self, monkeypatch):
        calls = []
        client = self._digest_client(
            monkeypatch, '{"part": 1, "thesis": "T", "key_points": ["a"]}', calls
        )

        digest = client.generate_part_digest("Doc", 1, 1, "raw chunk", "part note")

        assert digest["thesis"] == "T"
        assert "degraded" not in digest
        assert calls and all(call["max_tokens"] is None for call in calls)

    def test_reasoning_cut_off_before_json_degrades_digest(self, monkeypatch):
        truncated = (
            '*   Document Title: Doc\n    *   Part: 1/1\n    ```json\n{"part": 1, "thesis": "cut'
        )
        calls = []
        client = self._digest_client(monkeypatch, truncated, calls)

        digest = client.generate_part_digest(
            "Doc", 1, 1, "raw chunk", "# Heading\nA prose line long enough to keep."
        )

        assert digest["degraded"] is True
        assert digest["highlights"] == []


class TestPartDigestFallback:
    # Shape observed live on cloud_act Part 1: the old fallback shipped the
    # section headings 「摘要」/「翻譯內文」 as key_points and pending_concepts
    # as handoff.
    _NOTE = (
        "# 解析 CLOUD 法案：規範跨國數據存取與解決法律衝突之機制\n\n"
        "## 摘要\n\n"
        "本文件翻譯自《CLOUD Act》的第一部分。內容涵蓋了該法案的名稱與國會調查背景。\n\n"
        "## 翻譯內文\n\n"
        "# **第五部分—CLOUD 法案**\n\n"
        "| 2 | 第 101 條：簡稱。 |\n"
        "|---|---|\n\n"
        "- 本部分可引述為《澄清海外使用數據合法性法案》，簡稱《CLOUD 法案》。\n"
    )

    def _fallback(self):
        client = LLMClient.__new__(LLMClient)
        return client._part_digest_fallback("cloud_act", 1, self._NOTE, "Concept A; Concept B")

    def test_marks_degraded(self):
        assert self._fallback()["degraded"] is True

    def test_thesis_is_first_heading(self):
        assert self._fallback()["thesis"].startswith("解析 CLOUD 法案")

    def test_key_points_are_prose_not_scaffolding(self):
        key_points = self._fallback()["key_points"]
        assert any("翻譯自" in p for p in key_points)
        for point in key_points:
            assert point not in ("摘要", "翻譯內文")
            assert not point.startswith("|")

    def test_handoff_not_polluted_by_pending_concepts(self):
        assert self._fallback()["handoff"] == ""

    def test_empty_note_still_produces_thesis(self):
        client = LLMClient.__new__(LLMClient)
        digest = client._part_digest_fallback("doc", 2, "", "")
        assert digest["thesis"] == "doc part 2"
        assert digest["key_points"] == []
        assert digest["degraded"] is True


# ── Language hint ───────────────────────────────────────────────────


class TestLanguageHint:
    def test_traditional_chinese_hint_is_explicit(self, monkeypatch):
        import services.llm_client as llm_mod

        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Traditional Chinese")
        client = LLMClient.__new__(LLMClient)
        hint = client._get_lang_hint()
        assert "Traditional Chinese" in hint
        assert "MUST NOT use Simplified Chinese" in hint

    def test_simplified_chinese_hint_is_explicit(self, monkeypatch):
        import services.llm_client as llm_mod

        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Simplified Chinese")
        client = LLMClient.__new__(LLMClient)
        hint = client._get_lang_hint()
        assert "Simplified Chinese" in hint
        assert "MUST NOT use Traditional Chinese" in hint

    def test_generic_chinese_warns_against_mixing(self, monkeypatch):
        import services.llm_client as llm_mod

        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Chinese")
        client = LLMClient.__new__(LLMClient)
        hint = client._get_lang_hint()
        assert "do NOT mix" in hint

    def test_localized_suffix_maps_language(self, monkeypatch):
        import services.llm_client as llm_mod

        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Traditional Chinese")
        assert client._localized_suffix() == ".zh"
        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Japanese")
        assert client._localized_suffix() == ".ja"
        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "English")
        assert client._localized_suffix() == ""

    def test_field_labels_localized_not_english_fallback(self, monkeypatch):
        # Regression: labels used to fall back to English because the map was
        # keyed on _get_lang_hint()'s long string. Now keyed on the suffix.
        import services.llm_client as llm_mod

        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(llm_mod.settings, "OUTPUT_LANGUAGE", "Traditional Chinese")
        labels = llm_mod._LABELS_BY_SUFFIX.get(client._localized_suffix(), llm_mod._DEFAULT_LABELS)
        assert labels["file"] == "檔案名稱" and labels["content"] == "素材內容"


# ── answer_query prompt assembly ────────────────────────────────────


class TestAnswerQuery:
    def test_custom_instruction_includes_provided_context(self):
        client = LLMClient.__new__(LLMClient)
        client._build_system_prompt = lambda *a, **kw: ("system prompt", {})
        captured = {}

        def fake_complete(system_prompt, user_msg, **kwargs):
            captured["system_prompt"] = system_prompt
            captured["user_msg"] = user_msg
            captured["kwargs"] = kwargs
            return "answer"

        client._complete_text = fake_complete

        text = client.answer_query(
            query_content="compare the books",
            wiki_context="SOURCE BODY FROM VAULT",
            custom_instruction="answer from sources",
            operation="answer_from_sources",
            persona="none",
            forced_template="none",
        )

        assert text == "answer"
        assert "## User Directive\ncompare the books" in captured["user_msg"]
        assert "## Provided Source Text\nSOURCE BODY FROM VAULT" in captured["user_msg"]
        assert captured["kwargs"]["trace_context"]["operation"] == "answer_from_sources"

    def test_forced_template_routes_through_builder_without_custom_instruction(self):
        client = LLMClient.__new__(LLMClient)
        captured = {}

        def fake_build(instruction, **kwargs):
            captured["instruction"] = instruction
            captured["build_kwargs"] = kwargs
            return "system prompt", {"template": kwargs.get("forced_template")}

        client._build_system_prompt = fake_build
        client._complete_text = lambda system_prompt, user_msg, **kw: "answer"

        text = client.answer_query(
            query_content="fill in the disclosure",
            wiki_context="SOURCE BODY",
            forced_template="sw-inv-disclosure-rpt",
        )

        assert text == "answer"
        # No custom_instruction → builder is invoked with a generated task and
        # the template's own YAML schema is honored.
        assert captured["build_kwargs"]["forced_template"] == "sw-inv-disclosure-rpt"
        assert captured["build_kwargs"]["require_yaml_header"] is True

    def test_plain_qa_skips_builder(self):
        def _no_builder(*a, **kw):
            raise AssertionError("builder must not run for plain Q&A")

        client = LLMClient.__new__(LLMClient)
        client._build_system_prompt = _no_builder
        client._load_project_identity = lambda: "IDENTITY"
        client._get_lang_hint = lambda: "English"

        def complete(system_prompt, user_msg, **kwargs):
            assert "in the language explicitly requested by the user" in system_prompt
            assert "If the user does not specify an answer language, use English." in system_prompt
            assert "full document title and Part number" in system_prompt
            assert "same person, relationship, or claim" in system_prompt
            assert "quotation marks for verbatim excerpts" in system_prompt
            assert "請用繁體中文回答" in user_msg
            return "plain answer"

        client._complete_text = complete

        text = client.answer_query(
            query_content="what is ling-ling? 請用繁體中文回答",
            wiki_context="",
            forced_template="none",
        )
        assert text == "plain answer"

    def test_plain_qa_reports_truncated_reasoning_as_failure(self, tmp_path):
        client = LLMClient.__new__(LLMClient)
        client.provider = "ollama"
        client.model = "fake-model"
        client.trace_store = TraceStore(tmp_path / "trace.sqlite")
        client._load_project_identity = lambda: "IDENTITY"
        client._get_lang_hint = lambda: "English"

        def provider(*args, retry_meta, **kwargs):
            retry_meta.update(response_channel="reasoning", finish_reason="length")
            return "unfinished draft", 10, 5, 15

        client._complete_provider_text_with_retry = provider

        answer = client.answer_query("Compare these documents", "source material")
        assert "未能完成回答" in answer
        assert "unfinished draft" not in answer


# ── LLM tracing ─────────────────────────────────────────────────────


class _FakeUsage:
    prompt_tokens = 3
    completion_tokens = 5
    total_tokens = 8


class _FakeMessage:
    content = "traced response"


class _FakeChoice:
    message = _FakeMessage()


class _FakeCompletion:
    choices = [_FakeChoice()]
    usage = _FakeUsage()


class _FakeCompletions:
    def create(self, **kwargs):
        self.last_kwargs = kwargs
        return _FakeCompletion()


class _FakeChat:
    def __init__(self):
        self.completions = _FakeCompletions()


class _FakeOpenAIClient:
    def __init__(self):
        self.chat = _FakeChat()


class TestLLMTrace:
    def test_complete_text_records_call_inside_run(self, tmp_path):
        client = LLMClient.__new__(LLMClient)
        client.provider = "vllm"
        client.model = "fake-model"
        client.client = _FakeOpenAIClient()
        client.trace_store = TraceStore(tmp_path / "trace.sqlite")

        with client.trace_run(intent="test", agent="TestAgent") as run_id:
            text = client._complete_text(
                "system",
                "user",
                temperature=0.2,
                max_tokens=32,
                trace_context={"stage": "unit_stage", "operation": "critique"},
            )
            trace_ids = client.current_trace_ids()

        assert text == "traced response"
        assert len(trace_ids) == 1

        conn = client.trace_store._connect()
        try:
            call = conn.execute(
                "SELECT run_id, stage, operation, prompt_tokens, completion_tokens, total_tokens, status "
                "FROM llm_calls WHERE trace_id = ?",
                (trace_ids[0],),
            ).fetchone()
            run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        finally:
            conn.close()

        assert call["run_id"] == run_id
        assert call["stage"] == "unit_stage"
        assert call["operation"] == "critique"
        assert call["prompt_tokens"] == 3
        assert call["completion_tokens"] == 5
        assert call["total_tokens"] == 8
        assert call["status"] == "succeeded"
        assert run["status"] == "succeeded"


class TestAssessFalsifiability:
    def _client(self, monkeypatch, response):
        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(client, "_complete_text", lambda *a, **k: response)
        return client

    def test_parses_valid_json(self, monkeypatch):
        response = '```json\n{"score": 0.8, "falsifier": "find X"}\n```'
        res = self._client(monkeypatch, response).assess_falsifiability("claim")
        assert res["score"] == 0.8
        assert res["falsifier"] == "find X"

    def test_bilingual_falsifier_combined(self, monkeypatch):
        response = (
            '{"score": 1.0, "falsifier": "A documented counter-case.", '
            '"falsifier_zh": "一個有紀錄的反例。"}'
        )
        res = self._client(monkeypatch, response).assess_falsifiability("claim")
        assert res["falsifier"] == "A documented counter-case.（一個有紀錄的反例。）"

    def test_missing_zh_keeps_english_only(self, monkeypatch):
        response = '{"score": 0.5, "falsifier": "English only."}'
        res = self._client(monkeypatch, response).assess_falsifiability("claim")
        assert res["falsifier"] == "English only."

    def test_handles_missing_keys(self, monkeypatch):
        res = self._client(monkeypatch, "{}").assess_falsifiability("claim")
        assert res["score"] is None
        assert res["falsifier"] == ""

    def test_handles_invalid_json(self, monkeypatch):
        res = self._client(monkeypatch, "garbage").assess_falsifiability("claim")
        assert res["score"] is None
        assert res["falsifier"] == ""


class TestTranslateTags:
    """translate_tags routes through _complete_json, inheriting transport
    retry + centralized tracing (audit C1). These exercise that wiring."""

    def _client(self, monkeypatch, responses):
        # `responses` is a list consumed one per _complete_text call so we can
        # simulate a transient failure followed by a good reply (the re-roll).
        client = LLMClient.__new__(LLMClient)
        seq = list(responses)

        def fake(*a, **k):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(client, "_complete_text", fake)
        return client

    def test_parses_mapping(self, monkeypatch):
        c = self._client(monkeypatch, ['{"機器學習": "Machine Learning"}'])
        assert c.translate_tags(["機器學習"]) == {"機器學習": "Machine Learning"}

    def test_parses_fenced_json(self, monkeypatch):
        c = self._client(monkeypatch, ['```json\n{"深度學習": "Deep Learning"}\n```'])
        assert c.translate_tags(["深度學習"]) == {"深度學習": "Deep Learning"}

    def test_transient_failure_is_retried(self, monkeypatch):
        # First call raises (e.g. 429); _complete_json re-rolls and succeeds —
        # the old hand-rolled impl returned {} on the first transient error.
        c = self._client(monkeypatch, [RuntimeError("429"), '{"a": "b"}'])
        assert c.translate_tags(["a"]) == {"a": "b"}

    def test_parse_miss_fails_open(self, monkeypatch):
        c = self._client(monkeypatch, ["not json", "still not json"])
        assert c.translate_tags(["x"]) == {}

    def test_json_attempt_budget_can_disable_content_reroll(self, monkeypatch):
        c = self._client(monkeypatch, ["not json"])
        with pytest.raises(ValueError, match="after 1 attempts"):
            c._complete_json(
                kind="object",
                system_prompt="system",
                user_msg="user",
                json_attempts=1,
                raise_on_miss=True,
            )


class TestTranslateQuery:
    """translate_query widens the cross-lingual retrieval net; it routes through
    _complete_json (retry + trace) and caches per (text, langs)."""

    def _client(self, monkeypatch, responses):
        client = LLMClient.__new__(LLMClient)
        seq = list(responses)
        calls = {"n": 0}

        def fake(*a, **k):
            calls["n"] += 1
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(client, "_complete_text", fake)
        client._call_count = calls
        return client

    def test_returns_requested_langs_only(self, monkeypatch):
        c = self._client(monkeypatch, ['{"en": "weak solution existence", "fr": "junk"}'])
        out = c.translate_query("弱解存在性", ["en"])
        assert out == {"en": "weak solution existence"}

    def test_drops_empty_values(self, monkeypatch):
        c = self._client(monkeypatch, ['{"en": "  ", "zh": "弱解"}'])
        assert c.translate_query("x", ["en", "zh"]) == {"zh": "弱解"}

    def test_caches_repeat_calls(self, monkeypatch):
        c = self._client(monkeypatch, ['{"en": "cached"}'])
        first = c.translate_query("查詢", ["en"])
        second = c.translate_query("查詢", ["en"])
        assert first == second == {"en": "cached"}
        assert c._call_count["n"] == 1  # second served from cache, no LLM call

    def test_empty_inputs_short_circuit(self, monkeypatch):
        c = self._client(monkeypatch, [])
        assert c.translate_query("", ["en"]) == {}
        assert c.translate_query("x", []) == {}


class TestExtractClaimsAppliesWhen:
    def _client(self, monkeypatch, response):
        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(client, "_complete_text", lambda *a, **k: response)
        return client

    def test_parses_applies_when(self, monkeypatch):
        response = json.dumps(
            [
                {
                    "claim": "This claim is definitely long enough to pass.",
                    "summary": "s",
                    "applies_when": "condition A",
                }
            ]
        )
        res = self._client(monkeypatch, response).extract_claims("text")
        assert res[0]["applies_when"] == "condition A"

    def test_result_distinguishes_valid_empty_from_failure(self, monkeypatch):
        valid = self._client(monkeypatch, "[]").extract_claims_result("text")
        failed = self._client(monkeypatch, "not json").extract_claims_result("text")

        assert valid == {"valid": True, "claims": []}
        assert failed == {"valid": False, "claims": []}

    def test_nonempty_payload_fully_rejected_is_not_an_empty_verdict(self, monkeypatch):
        result = self._client(monkeypatch, '[{"claim": "tiny"}]').extract_claims_result("text")

        assert result == {"valid": False, "claims": []}

    def test_extraction_leaves_reasoning_models_thinking_room(self, monkeypatch):
        calls = []
        client = LLMClient.__new__(LLMClient)

        def fake_complete_text(**kwargs):
            calls.append(kwargs)
            return '[{"claim": "This claim is definitely long enough to pass."}]'

        monkeypatch.setattr(client, "_complete_text", fake_complete_text)
        result = client.extract_claims_result("text")

        assert result["valid"] is True
        assert calls and all(call["max_tokens"] is None for call in calls)

    def test_reasoning_cut_off_before_json_is_a_failure_not_a_verdict(self, monkeypatch):
        truncated = "*   Input: an insight report.\n    *   Goal: extract at most 3 claims.\n    *   Candidate 1: 對齊"
        result = self._client(monkeypatch, truncated).extract_claims_result("text")

        assert result == {"valid": False, "claims": []}


class TestGenerateStructured:
    _SCHEMA = {"type": "object", "properties": {"tags": {"type": "array"}}}

    def test_structured_output_leaves_reasoning_models_thinking_room(self, monkeypatch):
        calls = []
        client = LLMClient.__new__(LLMClient)

        def fake_complete_text(**kwargs):
            calls.append(kwargs)
            return '{"tags": ["topology"]}'

        monkeypatch.setattr(client, "_complete_text", fake_complete_text)
        result = client.generate_structured("Tag this note.", self._SCHEMA)

        assert result == {"tags": ["topology"]}
        # Finished replies take ~1,000 tokens; the full 16K cap would let one
        # runaway loop hold the GPU for minutes, twice per note.
        assert calls and all(2000 <= call["max_tokens"] <= 4096 for call in calls)

    def test_reasoning_cut_off_before_json_returns_empty(self, monkeypatch):
        truncated = "*   Document Title: Example (Synthesis)\n    *   Content Summary: The doc"
        client = LLMClient.__new__(LLMClient)
        monkeypatch.setattr(client, "_complete_text", lambda **k: truncated)

        assert client.generate_structured("Tag this note.", self._SCHEMA) == {}


class TestTruncatedReasoningRejected:
    """A length cut mid-reasoning is an unfinished draft, never an answer."""

    DRAFT = "*   Input: 11 structured part digests.\n    *   Goal: write the synthesis"

    @staticmethod
    def _client(tmp_path, replies, calls):
        client = LLMClient.__new__(LLMClient)
        client.provider = "ollama"
        client.model = "fake-model"
        client.trace_store = TraceStore(tmp_path / "trace.sqlite")
        client._get_lang_hint = lambda: "English"
        client._build_system_prompt = lambda *a, **k: ("SYS", {})
        client.format_digest_for_prompt = lambda d: str(d)
        replies = list(replies)

        def provider(system_prompt, user_msg, temperature, max_tokens, *, retry_meta, **kw):
            channel, finish, text = replies.pop(0)
            calls.append(temperature)
            retry_meta.update(response_channel=channel, finish_reason=finish)
            return text, 10, 5, 15

        client._complete_provider_text_with_retry = provider
        return client

    @staticmethod
    def _trace(tmp_path, stage):
        import sqlite3

        with sqlite3.connect(tmp_path / "trace.sqlite") as db:
            return db.execute(
                "SELECT status, json_extract(metadata_json, '$.finish_reason') "
                "FROM llm_calls WHERE stage = ? ORDER BY ts",
                (stage,),
            ).fetchall()

    def test_critique_rerolls_past_a_truncated_draft(self, tmp_path):
        calls = []
        client = self._client(
            tmp_path,
            [("reasoning", "length", self.DRAFT), ("content", "stop", "Verdict: keep")],
            calls,
        )

        assert client.critique_text("candidate", "sources") == "Verdict: keep"
        assert calls == [0.1, 0.4]
        assert self._trace(tmp_path, "critique_text") == [
            ("failed", "length"),
            ("succeeded", "stop"),
        ]

    def test_critique_exhausted_by_truncation_is_an_incomplete_review(self, tmp_path):
        from services.ingest.critique_loop import SynthesisCritiqueLoop

        calls = []
        client = self._client(tmp_path, [("reasoning", "length", self.DRAFT)] * 3, calls)

        result = SynthesisCritiqueLoop(client).critique_result(
            "Doc", "synthesis body", [{"part": 1}], enabled=True
        )

        assert len(calls) == 3
        assert result["critique_status"] == "error"
        assert result["verdict"] is None
        assert "Input:" not in result["section"]

    def test_critique_keeps_a_finished_reasoning_channel_answer(self, tmp_path):
        calls = []
        client = self._client(tmp_path, [("reasoning", "stop", "Verdict: revise")], calls)

        assert client.critique_text("candidate", "sources") == "Verdict: revise"
        assert len(calls) == 1

    def test_synthesis_rerolls_past_a_truncated_draft(self, tmp_path):
        calls = []
        client = self._client(
            tmp_path,
            [("reasoning", "length", self.DRAFT), ("content", "stop", "## Synthesis\n\nbody")],
            calls,
        )

        text = client.generate_synthesis("Doc", [{"part": 1}], "")

        assert text == "## Synthesis\n\nbody"
        assert calls == [0.25, 0.4]

    def test_synthesis_cut_twice_fails_without_the_draft(self, tmp_path):
        calls = []
        client = self._client(tmp_path, [("reasoning", "length", self.DRAFT)] * 2, calls)

        text = client.generate_synthesis("Doc", [{"part": 1}], "")

        assert len(calls) == 2
        assert text.startswith("Synthesis failed:")
        assert "Input:" not in text
        assert self._trace(tmp_path, "generate_synthesis") == [("failed", "length")] * 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ── _parse_json_array: salvage on truncation / malformed objects ─────


class TestParseJsonArraySalvage:
    def test_clean_array(self):
        rows = LLMClient._parse_json_array(
            '[{"idx":0,"relevance":"高"},{"idx":1,"relevance":"低"}]'
        )
        assert len(rows) == 2 and rows[0]["idx"] == 0

    def test_json_fenced(self):
        rows = LLMClient._parse_json_array('```json\n[{"idx":5,"relevance":"中"}]\n```')
        assert rows == [{"idx": 5, "relevance": "中"}]

    def test_truncated_tail_recovers_complete_objects(self):
        # Response cut off at the output-token limit: no closing ]; last object
        # is incomplete. Old code returned []; salvage keeps the complete ones.
        truncated = (
            '[\n{"idx":0,"relevance":"高","zh":"a"},\n'
            '{"idx":1,"relevance":"中","zh":"b"},\n'
            '{"idx":2,"relevance":"低","zh":"c"},\n'
            '{"idx":3,"relevance":"高","zh":"trunc'
        )  # cut mid-object
        rows = LLMClient._parse_json_array(truncated)
        assert [r["idx"] for r in rows] == [0, 1, 2]  # 3 complete survive, cut one dropped

    def test_single_malformed_object_doesnt_zero_the_rest(self):
        bad_middle = '[{"idx":0,"relevance":"高"}, {oops not json}, {"idx":2,"relevance":"低"}]'
        rows = LLMClient._parse_json_array(bad_middle)
        assert [r["idx"] for r in rows] == [0, 2]

    def test_no_array_returns_empty(self):
        assert LLMClient._parse_json_array("sorry, I cannot help with that") == []
