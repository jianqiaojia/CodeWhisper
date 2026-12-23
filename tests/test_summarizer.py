"""Unit tests for speech sanitization and SpokenSummarizer Agent Maestro integration."""

from __future__ import annotations

import httpx
import pytest

from codewhisper.config import SummarizerSettings
from codewhisper.hub.summarizer import SpokenSummarizer, sanitize_for_speech


def test_sanitize_strips_markdown_code_paths_urls_and_tables() -> None:
    raw = """
# Summary

Updated **authentication** in `Q:\\CodeWhisper\\src\\codewhisper\\hub\\server.py` and `/home/dev/project/config.yaml`.
Check [the design doc](https://example.com/docs/v2) or visit https://internal.example.org/run/12345.

```python
def secret_long_code():
    return 42
```

Short inline `Bearer` stays, while `a_very_long_inline_code_snippet_that_exceeds_35_chars()` is dropped.

| ColA | ColB |
| --- | --- |
| val1 | val2 |

- All 12 unit tests passed.
"""
    cleaned = sanitize_for_speech(raw, max_chars=420)
    assert "```" not in cleaned
    assert "secret_long_code" not in cleaned
    assert "https://" not in cleaned
    assert "Q:\\CodeWhisper" not in cleaned
    assert "/home/dev/project/" not in cleaned
    assert "server.py" in cleaned
    assert "config.yaml" in cleaned
    assert "the design doc" in cleaned
    assert "Bearer" in cleaned
    assert "a_very_long_inline_code_snippet" not in cleaned
    assert "ColA" not in cleaned
    assert "All 12 unit tests passed." in cleaned
    assert "**" not in cleaned


def test_sanitize_trims_on_sentence_boundary() -> None:
    text = (
        "First sentence finished cleanly. "
        "Second sentence explains the benchmark improvement in full detail. "
        "Third sentence would definitely push the total length well beyond our cap."
    )
    trimmed = sanitize_for_speech(text, max_chars=110)
    assert len(trimmed) <= 110
    assert trimmed.endswith(".")
    assert "First sentence finished cleanly." in trimmed
    assert "Third sentence" not in trimmed


def test_sanitize_code_only_returns_brief_placeholder() -> None:
    raw = "```bash\nuv run pytest -q\n```"
    assert sanitize_for_speech(raw) == "See the code snippet in the editor."


@pytest.mark.asyncio
async def test_summarizer_short_clean_text_skips_llm() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"content": [{"type": "text", "text": "LLM output"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = SummarizerSettings(base_url="http://127.0.0.1:23333/api/anthropic", model="claude-haiku-4-5")
    summarizer = SpokenSummarizer(cfg, http_client=client)

    result = await summarizer.summarize("Done! All tests passed cleanly. Ready for your next step.")
    await client.aclose()

    assert called is False
    assert result == "Done! All tests passed cleanly. Ready for your next step."


@pytest.mark.asyncio
async def test_summarizer_calls_agent_maestro_for_long_or_code_text() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["anthropic_version"] = request.headers.get("anthropic-version")
        captured["has_api_key"] = bool(request.headers.get("x-api-key"))
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "text",
                        "text": "I updated the Voice Hub server and all tests pass. Should we move on to the CLI?",
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = SummarizerSettings(base_url="http://127.0.0.1:23333/api/anthropic", model="claude-haiku-4-5")
    summarizer = SpokenSummarizer(cfg, http_client=client)

    long_reply = "Here is the diff:\n```python\nx = 1\n```\n" + ("Detailed log line. " * 20)
    result = await summarizer.summarize(long_reply)
    await client.aclose()

    assert captured["url"] == "http://127.0.0.1:23333/api/anthropic/v1/messages"
    assert captured["anthropic_version"] == "2023-06-01"
    assert captured["has_api_key"] is True
    assert "Voice Hub server" in result


@pytest.mark.asyncio
async def test_summarizer_falls_back_immediately_on_timeout_or_http_error() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
    cfg = SummarizerSettings(
        base_url="http://127.0.0.1:23333/api/anthropic",
        model="claude-haiku-4-5",
        timeout_sec=0.5,
        max_spoken_chars=180,
    )
    summarizer = SpokenSummarizer(cfg, http_client=client)

    long_reply = (
        "Finished refactoring `Q:\\CodeWhisper\\src\\codewhisper\\hub\\server.py`. "
        "```python\nprint('x')\n```\n"
        "All security middleware checks now enforce Host and Bearer headers. "
        "Would you like me to run the full test suite next?"
    )
    result = await summarizer.summarize(long_reply)
    await client.aclose()

    assert "server.py" in result
    assert "```" not in result
    assert len(result) <= 180
