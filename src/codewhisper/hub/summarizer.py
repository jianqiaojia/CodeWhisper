"""Spoken-text sanitizer and optional Agent Maestro LLM summarizer for TTS."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

from codewhisper.config import SummarizerSettings

logger = logging.getLogger(__name__)

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$", re.MULTILINE)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RAW_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/](?:[^\\/\s`'\"<>|*?,;:!?)(\[\]]+[\\/])+([^\\/\s`'\"<>|*?,;:!?)(\[\]]+)"
)
_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/(?:[A-Za-z0-9._-]+/)+([A-Za-z0-9._-]+)"
)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*[-*+]\s+", re.MULTILINE)
_BOLD_STAR_RE = re.compile(r"\*\*([^*]+)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_]+)__(?!\w)")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_STRIKE_RE = re.compile(r"~~([^~]+)~~")
_SENTENCE_END_RE = re.compile(r"[.!?。！？]")

_SHORT_FAST_PATH_CHARS = 240

_SYSTEM_PROMPT = (
    "You convert technical assistant replies into brief, natural spoken summaries for text-to-speech. "
    "Rules:\n"
    "- Output 2 to 3 natural, concise spoken sentences (strictly under 350 characters).\n"
    "- Match the language of the reply (Chinese, English, or brief bilingual if mixed).\n"
    "- Omit code blocks, diffs, raw file paths, markdown syntax, tables, and URLs.\n"
    "- Highlight the main outcome, key numbers if any, and any decision or question for the user.\n"
    "- Output ONLY the spoken sentences with no preamble or quotes."
)


def _strip_markdown_tables(text: str) -> str:
    """Remove Markdown tables (header + separator + data rows) from text."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if i + 1 < n and "|" in lines[i] and _TABLE_SEP_RE.match(lines[i + 1]):
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                i += 1
            continue
        if _TABLE_SEP_RE.match(lines[i]):
            i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _has_markdown_table(text: str) -> bool:
    return bool(_TABLE_SEP_RE.search(text))


def _trim_to_sentence_boundary(text: str, max_chars: int) -> str:
    """Trim `text` cleanly at a sentence boundary within `max_chars`."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    window = text[:max_chars]
    last_end = -1
    for match in _SENTENCE_END_RE.finditer(window):
        last_end = match.end()

    # Use sentence boundary if it preserves a meaningful portion of the budget.
    if last_end >= max(1, int(max_chars * 0.35)):
        return window[:last_end].strip()

    # Fall back to word boundary when whitespace exists.
    cut_window = text[: max(1, max_chars - 1)]
    last_space = cut_window.rfind(" ")
    if last_space >= int(max_chars * 0.5):
        return cut_window[:last_space].rstrip(" ,;:-") + "…"

    return cut_window.rstrip() + "…"


def sanitize_for_speech(text: str, max_chars: int = 420) -> str:
    """Strip Markdown, code blocks, URLs, and verbose paths into clean spoken prose."""
    if not text or not text.strip():
        return ""

    had_code_block = bool(_FENCED_CODE_RE.search(text))
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _strip_markdown_tables(cleaned)

    # Markdown images and links -> readable label
    cleaned = _MD_IMAGE_RE.sub(lambda m: m.group(1).strip(), cleaned)
    cleaned = _MD_LINK_RE.sub(lambda m: m.group(1).strip(), cleaned)

    # Strip raw URLs
    cleaned = _RAW_URL_RE.sub("", cleaned)

    # Collapse absolute Windows & POSIX paths to their filename basename
    cleaned = _WIN_PATH_RE.sub(lambda m: m.group(1), cleaned)
    cleaned = _POSIX_PATH_RE.sub(lambda m: m.group(1), cleaned)

    # Inline backtick code: drop long snippets (>35 chars), unwrap short ones
    def _replace_inline_code(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if len(inner) > 35:
            return ""
        return inner

    cleaned = _INLINE_CODE_RE.sub(_replace_inline_code, cleaned)

    # Strip structural Markdown markers
    cleaned = _HR_RE.sub("", cleaned)
    cleaned = _HEADING_RE.sub("", cleaned)
    cleaned = _BLOCKQUOTE_RE.sub("", cleaned)
    cleaned = _BULLET_RE.sub("", cleaned)

    # Strip emphasis markers while preserving identifier underscores
    cleaned = _BOLD_STAR_RE.sub(r"\1", cleaned)
    cleaned = _BOLD_UNDER_RE.sub(r"\1", cleaned)
    cleaned = _STRIKE_RE.sub(r"\1", cleaned)
    cleaned = _ITALIC_STAR_RE.sub(r"\1", cleaned)
    cleaned = _ITALIC_UNDER_RE.sub(r"\1", cleaned)

    # Remove leftover pipe separators from loose table fragments
    cleaned = cleaned.replace("|", " ")

    # Collapse whitespace across lines cleanly
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned and had_code_block:
        cleaned = "See the code snippet in the editor."

    return _trim_to_sentence_boundary(cleaned, max_chars=max_chars)


class SpokenSummarizer:
    """Turns long/technical replies into concise TTS-ready speech via local Agent Maestro.

    Fast-paths short, clean text without any network call, and always degrades
    immediately to `sanitize_for_speech` on timeout or HTTP error.
    """

    def __init__(
        self,
        cfg: SummarizerSettings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = cfg
        self._external_client = http_client

    def _is_short_and_clean(self, text: str) -> bool:
        stripped = text.strip()
        if len(stripped) > _SHORT_FAST_PATH_CHARS:
            return False
        if "```" in stripped:
            return False
        if _has_markdown_table(stripped):
            return False
        return True

    def _extract_message_text(self, payload: dict[str, Any]) -> str:
        content = payload.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = str(block.get("text", "")).strip()
                    if txt:
                        parts.append(txt)
            return " ".join(parts).strip()
        if isinstance(content, str):
            return content.strip()
        return ""

    async def summarize(self, text: str) -> str:
        """Return TTS-ready spoken text, using Agent Maestro only for longer/technical replies."""
        if not text or not text.strip():
            return ""

        max_chars = self._cfg.max_spoken_chars
        if not self._cfg.enabled or self._is_short_and_clean(text):
            return sanitize_for_speech(text, max_chars=max_chars)

        endpoint = self._cfg.base_url.rstrip("/") + "/v1/messages"
        api_key = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip() or "local"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        # Cap input sent to the local summarizer to keep latency well under timeout_sec
        truncated_input = text.strip()[:6000]
        body = {
            "model": self._cfg.model,
            "max_tokens": 180,
            "system": _SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": truncated_input}],
        }

        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    endpoint,
                    headers=headers,
                    json=body,
                    timeout=self._cfg.timeout_sec,
                )
            else:
                async with httpx.AsyncClient(timeout=self._cfg.timeout_sec) as client:
                    resp = await client.post(endpoint, headers=headers, json=body)

            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                summary = self._extract_message_text(data)
                if summary:
                    return sanitize_for_speech(summary, max_chars=max_chars)
        except Exception as exc:
            logger.debug("SpokenSummarizer fallback triggered (%s)", exc)

        return sanitize_for_speech(text, max_chars=max_chars)
