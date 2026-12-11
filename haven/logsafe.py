"""Privacy-safe description of chat text for log lines.

The Haven bots run as user services, so stdout/stderr goes to the system
journal. Chat content (messages, replies, prompts, tool input) must not land
there at normal log level. ``log_text`` returns only the length unless
``HAVEN_LOG_PREVIEWS=1`` is set in the environment, in which case a truncated
repr preview is appended for debugging.

Kept dependency-free on purpose so any module (and the tests) can import it.
"""
from __future__ import annotations

import os

# Read once at import: a restart is required to change it.
PREVIEWS_ENABLED: bool = os.environ.get("HAVEN_LOG_PREVIEWS", "").strip() == "1"

DEFAULT_PREVIEW_CHARS = 80


def log_text(text: object, limit: int = DEFAULT_PREVIEW_CHARS) -> str:
    """Describe ``text`` for a log line: ``"N chars"`` or with a preview.

    Without the env switch the output contains the length only, never any
    character of the text itself.
    """
    if text is None:
        return "0 chars"
    s = text if isinstance(text, str) else str(text)
    desc = f"{len(s)} chars"
    if not PREVIEWS_ENABLED:
        return desc
    clipped = s[:limit] + ("..." if len(s) > limit else "")
    return f"{desc}: {clipped!r}"
