"""Very long documents: every Part must reach the synthesis and its critique."""

import re
from unittest.mock import MagicMock

import pytest

from services.ingest.critique_loop import SynthesisCritiqueLoop
from services.ingest.digest_batches import covers_parts, fit_digests
from services.llm.context_budget import InputTooLongError, estimate_tokens
from services.llm_client import LLMClient


def _digests(count, chars=400):
    return [
        {"part": n, "title": f"標題{n}", "thesis": f"論點{n}", "key_points": ["重" * chars]}
        for n in range(1, count + 1)
    ]


class _LLM:
    provider = "ollama"
    format_digest_for_prompt = staticmethod(LLMClient.format_digest_for_prompt)

    def __init__(self, reply=None):
        self.reply = reply or (
            lambda first, last, n: f"- 開頭 (Part {first})\n- 結尾 (Part {last})"
        )
        self.batches, self.synthesis_input, self.critique_input = [], None, None

    def condense_digests(self, title, text, *, first_part, last_part, target_tokens, attempt):
        self.batches.append((first_part, last_part, estimate_tokens(text)))
        result = self.reply(first_part, last_part, attempt)
        if isinstance(result, Exception):
            raise result
        return result

    def generate_synthesis(self, title, digests, concepts, **kwargs):
        self.synthesis_input = "\n\n".join(map(self.format_digest_for_prompt, digests))
        return "總結"

    def critique_text(self, candidate, sources, focus=None):
        self.critique_input = sources
        return "**Overall Verdict**: keep."


def test_documents_that_fit_are_untouched():
    llm, digests = _LLM(), _digests(40)
    assert fit_digests(llm, "Doc", digests) == (digests, 0)
    assert llm.batches == []


def test_other_providers_are_untouched():
    llm, digests = _LLM(), _digests(400)
    llm.provider = "gemini"
    assert fit_digests(llm, "Doc", digests) == (digests, 0)


def test_long_document_reaches_synthesis_and_critique_whole():
    llm = _LLM()
    result = SynthesisCritiqueLoop(llm).run(
        "Doc",
        part_digests=_digests(300),
        pending_concepts="",
        template=None,
        persona=None,
        enabled=True,
        max_retries=0,
    )
    spans = [(first, last) for first, last, _ in llm.batches]
    assert spans[0][0] == 1 and spans[-1][1] == 300
    assert all(b[0] == a[1] + 1 for a, b in zip(spans, spans[1:]))  # no gap, no overlap
    # Blank lines between digests add a little to the budgeted size.
    assert all(size <= 32_768 * 3 / 8 * 1.02 for *_, size in llm.batches)
    assert result["synthesis_batches"] == len(spans) > 1
    assert llm.synthesis_input == llm.critique_input
    assert "(Part 1)" in llm.synthesis_input and "(Part 300)" in llm.synthesis_input
    assert estimate_tokens(llm.synthesis_input) < 32_768 / 2


@pytest.mark.parametrize(
    "bad",
    [
        lambda first, last, n: f"- 只有開頭 (Part {first})",
        lambda first, last, n: RuntimeError("model down"),
        lambda first, last, n: "",
    ],
)
def test_unusable_batch_falls_back_without_losing_parts(bad):
    llm = _LLM(bad)
    fitted, batches = fit_digests(llm, "Doc", _digests(300))
    assert len(llm.batches) == 2 * batches  # one retry each
    listed = [int(n) for n in re.findall(r"^- Part (\d+): 論點", "\n".join(fitted), re.M)]
    assert listed == list(range(1, 301))
    assert estimate_tokens("\n".join(fitted)) < 32_768 / 2


def test_second_attempt_is_used_when_the_first_stops_early():
    def reply(first, last, n):
        return f"- a (Part {first})" if n == 1 else f"- a (Part {first})\n- b (Part {last})"

    fitted, _ = fit_digests(_LLM(reply), "Doc", _digests(300))
    assert all("論點" not in text for text in fitted)


def test_covers_parts_reads_ranges():
    numbers = list(range(10, 40))
    assert covers_parts("- x (Parts 10–14)\n- y (Parts 30-39)", numbers)
    assert not covers_parts("- x (Parts 10–14)", numbers)
    assert not covers_parts("- x (Part 39)", numbers)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("services.llm_client.LLM_PROVIDER", "gemini")
    monkeypatch.setattr("services.llm_client._genai", MagicMock())
    client = LLMClient()
    client.provider = "ollama"
    client.trace_store = MagicMock()
    client._complete_provider_text_with_retry = MagicMock(return_value=("回答", 1, 1, 2))
    return client


def test_synthesis_and_critique_refuse_input_that_would_be_cut(client):
    text = client.generate_synthesis("Doc", _digests(300), "")
    assert text.startswith("Synthesis failed") and "超過模型可讀取的長度" in text
    assert client.critique_text("候選", "源" * 60_000).startswith("Critique failed")
    client._complete_provider_text_with_retry.assert_not_called()


def test_other_calls_warn_but_still_run(client, caplog):
    assert client._complete_text("s", "字" * 60_000, trace_context={"stage": "x"}) == "回答"
    assert "exceeds the model context" in caplog.text
    with pytest.raises(InputTooLongError):
        client._complete_text("s", "字" * 60_000, reject_oversized_input=True)


def test_condense_prompt_names_the_parts(client):
    client.condense_digests("Doc", "內容", first_part=3, last_part=9, target_tokens=900)
    system, user, *_ = client._complete_provider_text_with_retry.call_args.args
    assert "Parts 3-9" in user and "900 characters" in user
    assert "Account for every part" in system
