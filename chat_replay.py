"""Bounded, user-authorized local chat replay. Never fetches provider data."""
import json

MAX_CHAT_BYTES = 1024 * 1024
MAX_CHAT_ROWS = 10000
MAX_CHAT_TEXT = 1000


def validate_chat(rows, duration):
    """Only media-relative timestamps and literal comment text are accepted."""
    if type(duration) not in (int, float) or not 0 < duration <= 100 * 365 * 86400:
        raise ValueError("Known media duration required")
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_CHAT_ROWS:
        raise ValueError("Expected 1–10,000 comments")
    result = []
    previous = -1
    size = 0
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"seconds", "text"}:
            raise ValueError("Each comment requires only seconds and text")
        seconds, text = row["seconds"], row["text"]
        if type(seconds) not in (int, float) or not 0 <= seconds <= duration:
            raise ValueError("Comment outside media duration")
        seconds = round(seconds, 3)
        if seconds < previous or seconds > duration:
            raise ValueError("Comments must be ordered within media duration")
        if (not isinstance(text, str) or not text.strip() or len(text) > MAX_CHAT_TEXT
                or any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in text)):
            raise ValueError("Invalid comment text")
        size += len(text.encode("utf-8")) + 48
        if size > MAX_CHAT_BYTES:
            raise ValueError("Chat replay exceeds 1 MiB")
        result.append({"seconds": seconds, "text": text})
        previous = seconds
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_CHAT_BYTES:
        raise ValueError("Chat replay exceeds 1 MiB")
    return result
