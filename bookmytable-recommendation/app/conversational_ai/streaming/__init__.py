"""Server-Sent Events helpers for the AI chat streaming endpoint.

Wire format (consumed by the Node proxy and the React ``fetch`` +
``ReadableStream`` client):

    event: status\ndata: {"stage": "...", "status": "completed", "label": "..."}\n\n
    event: restaurant\ndata: {"index": 0, "recommendation": {...}}\n\n
    event: token\ndata: {"token": "word ", "index": 0}\n\n
    event: done\ndata: {<same envelope as POST /ai/chat>}\n\n
    event: error\ndata: {"success": false, "code": "...", "message": "..."}\n\n

``heartbeat`` events are emitted as SSE comment lines (``: keep-alive``) while a
slow upstream step (for example a Gemini call) is in progress so proxies do not
close an idle connection. Browsers ignore comment lines.
"""
from __future__ import annotations

import json
import re
from typing import Any, AsyncIterable, AsyncIterator, Iterable, Iterator, Mapping

# Human-readable progress labels per LangGraph node. These describe real
# workflow stages only; they never reveal internal service details.
STATUS_LABELS: dict[str, str] = {
    "accepted": "Connecting to the assistant",
    "receive_message": "Reading your message",
    "load_context": "Loading conversation context",
    "classify_intent": "Understanding your request",
    "clarify": "Checking what details are needed",
    "discover": "Searching verified restaurants",
    "personalized": "Personalising recommendations",
    "details": "Fetching restaurant details",
    "menu": "Fetching menu items",
    "timings": "Checking operating hours",
    "table_pricing": "Fetching table details and pricing",
    "availability": "Checking table availability",
    "explain": "Gathering explanation evidence",
    "booking": "Preparing booking guidance",
    "general": "Preparing a reply",
    "generate_response": "Writing a grounded response",
    "finalize": "Finalising your answer",
}

_SSE_EVENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_CHUNK_RE = re.compile(r"\S+\s*")


def status_label(stage: str) -> str:
    return STATUS_LABELS.get(stage, "Working on your request")


def sse_event(event: str, data: Mapping[str, Any] | None = None) -> str:
    """Format one SSE frame. ``heartbeat`` becomes an SSE comment line."""
    name = str(event or "message")
    if not _SSE_EVENT_RE.match(name):
        name = "message"
    if name == "heartbeat":
        return ": keep-alive\n\n"
    payload = json.dumps(dict(data or {}), ensure_ascii=False, default=str, separators=(",", ":"))
    return f"event: {name}\ndata: {payload}\n\n"


def iter_text_chunks(text: str, *, max_words: int = 4, max_chars: int = 48) -> Iterator[str]:
    """Split ``text`` into small lossless chunks (``"".join(...) == text``)."""
    value = str(text or "")
    if not value:
        return
    buffer = ""
    words = 0
    for match in _CHUNK_RE.finditer(value):
        piece = match.group(0)
        if buffer and (words >= max_words or len(buffer) + len(piece) > max_chars):
            yield buffer
            buffer = ""
            words = 0
        # A single very long "word" is split so no frame gets huge.
        while len(piece) > max_chars and not buffer:
            yield piece[:max_chars]
            piece = piece[max_chars:]
        buffer += piece
        words += 1
    if buffer:
        yield buffer


def _encode_event_item(item: Any) -> str | None:
    if not isinstance(item, Mapping):
        return None
    name = str(item.get("event") or "").strip()
    if not name:
        return None
    data = item.get("data")
    return sse_event(name, data if isinstance(data, Mapping) else {"value": data})


def encode_sse_events(events: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    """Convert runtime event dicts into SSE strings.

    The runtime yields ``{"event": name, "data": {...}}`` mappings. A
    ``heartbeat`` event is rendered as an SSE comment. Unknown/malformed items
    are skipped rather than crashing the stream mid-response.
    """
    for item in events:
        frame = _encode_event_item(item)
        if frame is not None:
            yield frame


async def encode_sse_events_async(events: AsyncIterable[Mapping[str, Any]]) -> AsyncIterator[str]:
    """Async variant of :func:`encode_sse_events` for async runtime iterators."""
    async for item in events:
        frame = _encode_event_item(item)
        if frame is not None:
            yield frame


def parse_sse_frame(frame: str) -> dict[str, Any] | None:
    """Parse one SSE frame (used by tests and debugging; ignores comments)."""
    event = "message"
    data_lines: list[str] = []
    for line in frame.splitlines():
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value.strip() or "message"
        elif field == "data":
            data_lines.append(value)
    if not data_lines:
        return None
    raw = "\n".join(data_lines)
    try:
        data: Any = json.loads(raw)
    except ValueError:
        data = {"raw": raw}
    return {"event": event, "data": data}


__all__ = [
    "STATUS_LABELS",
    "status_label",
    "sse_event",
    "iter_text_chunks",
    "encode_sse_events",
    "encode_sse_events_async",
    "parse_sse_frame",
]
