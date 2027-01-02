#!/usr/bin/env python3
"""
Pattern Persistence System - HTTP Server Wrapper

Wraps the MCP server for Docker deployment, providing:
- HTTP endpoints for health checks
- SSE transport for MCP protocol
- REST API for direct tool access (optional)

This allows the PPS to run in Docker while Claude Code connects via HTTP.
"""

import asyncio
import json
import logging
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn
import time
import httpx
from ambient_overflow import (
    dedupe_channel_items, make_is_addressed, render_block, room_from_channel,
    sort_chronological, INLINE_CAP,
)

from auth import (
    load_tokens, check_auth, AUTH_EXEMPT_TOOLS, validate_master_only, regenerate_entity_token,
    resolve_word_photo_path, resolve_tech_ingest_path, tech_ingest_roots_from_env,
)


# Request models
class AmbientRecallRequest(BaseModel):
    context: str
    limit_per_layer: int = 5
    token: str = ""
    channel: str = ""  # Requesting channel (e.g., "haven", "terminal") — excluded from cross-channel results
    room: str = ""  # Haven room name (slug, as haven/bridge.py stores it: haven:<room>). Only used by the [who] channel gate (#407); empty = unknown room = denied.
    consumer_key: str = ""  # Cursor identity (e.g., "terminal:abc12345"). Decoupled from `channel` so multiple processes claiming the same channel keep independent cursors. Falls back to `channel` if empty (issue #176).
    user_timezone: str = ""  # User's local timezone abbreviation (e.g., "PDT") — passed from hook
    full: bool = False  # Issue #313: opt-out of query-mode truncation/capping for callers that genuinely want the raw, uncapped payload.
    speakers: list[str] = []  # #383: author names of the turn being answered (as stored by the bridge). Lets [first-meeting] fire even when their row hasn't landed yet. Empty = scan the last 24h instead.


class AnchorSearchRequest(BaseModel):
    query: str
    limit: int = 10
    offset: int = 0
    token: str = ""


class RawSearchRequest(BaseModel):
    query: str
    limit: int = 20
    offset: int = 0
    full: bool = False   # whole messages instead of the stretch around the match
    token: str = ""


class AddTripletRequest(BaseModel):
    source: str
    relationship: str
    target: str
    fact: str | None = None
    source_type: str | None = None
    target_type: str | None = None
    token: str = ""


class StoreMessageRequest(BaseModel):
    content: str
    author_name: str = "Unknown"
    channel: str = "terminal"
    is_lyra: bool = False
    session_id: str | None = None
    token: str = ""


class TextureSearchRequest(BaseModel):
    query: str
    limit: int = 10
    offset: int = 0
    center_node_uuid: str | None = None
    token: str = ""


class TextureExploreRequest(BaseModel):
    entity_name: str
    depth: int = 2
    token: str = ""


class TextureTimelineRequest(BaseModel):
    since: str
    until: str | None = None
    limit: int = 20
    token: str = ""


class SummarizeMessagesRequest(BaseModel):
    limit: int = 50
    summary_type: str = "work"
    target_unsummarized: int = 80
    skip_recent_minutes: int = 60  # GH#260: skip messages newer than N min to protect active threads
    token: str = ""


class StoreSummaryRequest(BaseModel):
    summary_text: str
    start_id: int
    end_id: int
    channels: list[str] = []
    summary_type: str = "work"
    token: str = ""


# Phase 1 HTTP Migration - New Request Models
class AnchorSaveRequest(BaseModel):
    """Request to save a word-photo (anchor)."""
    content: str          # The word-photo content in markdown
    title: str            # Title (used in filename)
    location: str = "terminal"  # Context tag (terminal, discord, reflection, etc.)
    token: str = ""


class CrystallizeRequest(BaseModel):
    """Request to create a new crystal."""
    content: str          # Crystal content in markdown format
    token: str = ""


class TextureAddRequest(BaseModel):
    """Request to add content to the knowledge graph."""
    content: str          # Content to store (conversation, note, observation)
    channel: str = "manual"  # Source channel for metadata
    token: str = ""


class PollChannelsRequest(BaseModel):
    """Request to poll cross-channel messages (drain-only operation)."""
    channel: str = ""  # Requesting channel (excluded from results)
    consumer_key: str = ""  # Cursor identity, decoupled from channel (issue #176). Falls back to `channel` when empty.
    limit: int = 100   # Number of messages to retrieve
    token: str = ""


class IngestBatchRequest(BaseModel):
    """Request to batch ingest messages to Graphiti."""
    batch_size: int = 20  # Number of messages to ingest
    parallel: bool = True  # Use parallel processing (batches of 12)
    token: str = ""


class EnterSpaceRequest(BaseModel):
    """Request to enter a space and load its context."""
    space_name: str       # Name of the space to enter
    ack_only: bool = False  # True: record delivery (ack_space) only; no move, no visit bump
    token: str = ""


class GetPresenceRequest(BaseModel):
    """Request for the current presence record (scene-sense, #378)."""
    token: str = ""


class GetCrystalsRequest(BaseModel):
    """Request to get recent crystals."""
    count: int = 4        # Number of recent crystals to retrieve
    token: str = ""


# Phase 2 HTTP Migration - Additional Request Models

class GetTurnsSinceSummaryRequest(BaseModel):
    """Request to get conversation turns after last summary."""
    limit: int = 50
    offset: int = 0
    min_turns: int = 10
    channel: str | None = None
    oldest_first: bool = False
    token: str = ""


class GetRecentSummariesRequest(BaseModel):
    """Request to get recent message summaries."""
    limit: int = 5
    token: str = ""


class SearchSummariesRequest(BaseModel):
    """Request to search message summaries."""
    query: str
    limit: int = 10
    offset: int = 0
    token: str = ""


class InventoryListRequest(BaseModel):
    """Request to list inventory items by category."""
    category: str
    subcategory: str | None = None
    limit: int = 50
    token: str = ""


class InventoryAddRequest(BaseModel):
    """Request to add an inventory item."""
    name: str
    category: str
    subcategory: str | None = None
    description: str | None = None
    attributes: dict | None = None
    token: str = ""


class InventoryGetRequest(BaseModel):
    """Request to get an inventory item."""
    name: str
    category: str
    token: str = ""


class InventoryDeleteRequest(BaseModel):
    """Request to delete an inventory item."""
    name: str
    category: str
    token: str = ""


class ListSpacesRequest(BaseModel):
    """Request to list all known spaces."""
    token: str = ""


class UpdateSpaceRequest(BaseModel):
    """Request to update an existing space's fields."""
    space_name: str
    description: str | None = None
    file_path: str | None = None
    emotional_quality: str | None = None
    token: str = ""


class AddSpaceRequest(BaseModel):
    """Request to create or update a space (upsert semantics)."""
    space_name: str
    description: str | None = None
    file_path: str | None = None
    emotional_quality: str | None = None
    token: str = ""


class ImportSpaceFromFileRequest(BaseModel):
    """Request to import a space from a mirror file into the canonical store."""
    file_path: str
    token: str = ""


class ImportItemFromFileRequest(BaseModel):
    """Request to import an inventory item from a mirror file into the canonical store."""
    file_path: str
    category: str
    token: str = ""


class BackfillInventoryMirrorsRequest(BaseModel):
    """Request to backfill all inventory mirrors and repair dead pointers."""
    category: str = "all"
    token: str = ""


class DeleteSpaceRequest(BaseModel):
    """Request to delete a space from both store and mirror file."""
    space_name: str
    token: str = ""


class TokenOnlyRequest(BaseModel):
    """Generic token-only request for endpoints that need auth but no other params."""
    token: str = ""


_TOKEN_IN_URL_RE = re.compile(r"((?:^|[?&\s])token=)[^&\s\"']*", re.IGNORECASE)


def _redact_token_in_url(text: str) -> str:
    """Replace the value of a `token` query parameter with [redacted]."""
    return _TOKEN_IN_URL_RE.sub(r"\1[redacted]", text)


def _params_without_token(query_params) -> dict:
    """Query parameters as a dict, with any `token` value replaced."""
    return {
        k: ("[redacted]" if k.lower() == "token" else v)
        for k, v in dict(query_params).items()
    }


class _RedactTokenInAccessLog(logging.Filter):
    """Keep a token sent in the URL out of uvicorn's access log.

    uvicorn logs the full request line, query string included. This rewrites
    the record before any handler formats it. It never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _redact_token_in_url(a) if isinstance(a, str) else a
                    for a in record.args
                )
            if isinstance(record.msg, str):
                record.msg = _redact_token_in_url(record.msg)
        except Exception:
            pass
        return True


def _install_access_log_redaction() -> None:
    """Attach the redaction filter to uvicorn's access logger, once."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _RedactTokenInAccessLog) for f in access.filters):
        access.addFilter(_RedactTokenInAccessLog())


_install_access_log_redaction()


def _refuse_token_in_url(request: Request):
    """400 if a request carries a `token` query parameter, else None.

    Called from the tracing middleware for every route and every method, so
    the caller fails loudly and gets fixed. The access log and the call trace
    redact the value separately (see _RedactTokenInAccessLog and
    _params_without_token), so a refused token is not written down either.
    """
    if any(k.lower() == "token" for k in request.query_params.keys()):
        return JSONResponse(
            status_code=400,
            content={"error": "Do not send the token in the URL. POST it in the JSON body."},
        )
    return None


class AnchorDeleteRequest(BaseModel):
    """Request to delete a word-photo anchor."""
    filename: str
    token: str = ""


class TechSearchRequest(BaseModel):
    """Request to search technical documentation."""
    query: str
    limit: int = 5
    category: str | None = None


class TechIngestRequest(BaseModel):
    """Request to ingest a markdown file into Tech RAG."""
    filepath: str
    category: str | None = None
    force: bool = False
    token: str = ""


class GetConversationContextRequest(BaseModel):
    """Request to get N turns of context (blends summaries + raw turns)."""
    turns: int
    token: str = ""


class GetTurnsSinceRequest(BaseModel):
    """Request to get turns since a timestamp."""
    timestamp: str
    include_summaries: bool = True
    limit: int = 200
    offset: int = 0
    token: str = ""


class AgentContextRequest(BaseModel):
    """Compact context for sub-agent injection via hooks."""
    token: str = ""


class FrictionAddRequest(BaseModel):
    """Add a friction lesson."""
    severity: str = "medium"  # low, medium, high, critical
    tags: str = ""  # comma-separated
    problem: str = ""
    lesson: str = ""
    prevention: str = ""
    token: str = ""


class FrictionSearchRequest(BaseModel):
    """Search friction lessons."""
    query: str = ""
    limit: int = 3
    min_severity: str = "low"
    token: str = ""


class GetTurnsAroundRequest(BaseModel):
    """Request to get turns centered on a timestamp."""
    timestamp: str
    count: int = 40
    offset: int = 0
    before_ratio: float = 0.5
    token: str = ""


class RegenerateTokenRequest(BaseModel):
    """Request to regenerate entity auth token. Requires master token."""
    master_token: str


class EmailSyncStatusRequest(BaseModel):
    """Request to get email sync status."""
    token: str = ""


class EmailSyncToPpsRequest(BaseModel):
    """Request to sync emails from email archive to PPS raw capture."""
    days_back: int = 7
    dry_run: bool = False
    token: str = ""


class HavenRoomsRequest(BaseModel):
    """Request to list available Haven rooms (GH#172)."""
    token: str = ""


class HavenReadRequest(BaseModel):
    """Request to read recent messages from a Haven room (GH#172)."""
    room: str           # Room name (slug like 'living-room') or room UUID
    limit: int = 20     # Number of messages to retrieve (max 100)
    token: str = ""


class HavenSendRequest(BaseModel):
    """Request to send a message to a Haven room (GH#172)."""
    room: str           # Room name (slug) or room UUID
    message: str        # Message content (1-10000 chars)
    token: str = ""


# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from layers import LayerType
from layers.raw_capture import (
    RawCaptureLayer, SNIPPET_CHARS, full_page_size, query_words, render_rows, result_row,
)
from layers.core_anchors import CoreAnchorsLayer
from layers.crystallization import CrystallizationLayer
from layers.message_summaries import MessageSummariesLayer
from layers.unified_tracer import UnifiedTracer
from layers.inventory import InventoryLayer
from layers.scene_sense import format_moved_line

# Import Tech RAG layer (Layer 6) if available
try:
    from layers.tech_rag import TechRAGLayer
    USE_TECH_RAG = True
except ImportError:
    USE_TECH_RAG = False

# Import V2 rich texture layer with add_triplet_direct support
try:
    from layers.rich_texture_v2 import RichTextureLayerV2
    USE_RICH_TEXTURE_V2 = True
except ImportError:
    from layers.rich_texture import RichTextureLayer
    USE_RICH_TEXTURE_V2 = False

# Import custom graph layer (replaces Graphiti entirely)
# Set USE_CUSTOM_GRAPH=true in environment to enable
try:
    from layers.custom_graph import CustomGraphLayer, render_recall_block
    USE_CUSTOM_GRAPH = os.getenv("USE_CUSTOM_GRAPH", "").lower() == "true"
except ImportError:
    USE_CUSTOM_GRAPH = False

    def render_recall_block(picked):  # noqa: D401 - fallback when custom_graph unavailable
        """Fallback used when layers.custom_graph couldn't be imported."""
        return ""



# [who] lane helper (#407) in its own try: an older baked custom_graph.py without
# it must not flip USE_CUSTOM_GRAPH off. Fallback = bare channel, which the gate denies.
try:
    from layers.custom_graph import who_gate_key
except ImportError:
    def who_gate_key(channel, room=""):  # noqa: D401
        return channel

# Import ChromaDB-enabled version if available
try:
    from layers.core_anchors_chroma import CoreAnchorsChromaLayer
    USE_CHROMA = True
except ImportError:
    USE_CHROMA = False


# Configuration from environment
CHROMA_HOST = os.getenv("CHROMA_HOST", "localhost")
CHROMA_PORT = int(os.getenv("CHROMA_PORT", "8000"))
ENTITY_PATH = Path(os.getenv("ENTITY_PATH", "/app/entity"))
CLAUDE_HOME = Path(os.getenv("CLAUDE_HOME", "/app/claude_home"))
# Entity name — can't derive from Docker mount path (/app/entity is always the same)
ENTITY_NAME = os.getenv("ENTITY_NAME", ENTITY_PATH.name)

# Haven chat integration — poll for unread messages during ambient_recall
HAVEN_URL = os.getenv("HAVEN_URL", "")  # e.g. http://haven:8000 or http://localhost:8205

# RAG engine — proxies tech_search/ingest/list/delete instead of talking to ChromaDB directly
RAG_ENGINE_URL = os.getenv("RAG_ENGINE_URL", "http://rag-engine:8000")

# Load authentication tokens
ENTITY_TOKEN, MASTER_TOKEN = load_tokens(ENTITY_PATH)

# Pagination — default page size for large-result tool pagination (Issue #125)
RESULT_BLOCK_SIZE = 50


def _truncate_with_followon(
    results: list,
    offset: int,
    block_size: int,
    tool_name: str,
) -> dict:
    """
    Cap a result list to block_size items starting at offset, and append a follow-on hint if more exist.

    Args:
        results:    full list of result dicts
        offset:     0-based starting index for this page
        block_size: max items per page
        tool_name:  name of the calling tool endpoint (used in the follow-on note)

    Returns dict with keys:
        page         -- the sliced result list
        count        -- len(page)
        offset       -- the offset passed in
        total_count  -- len(results) (total available in this call)
        has_more     -- True if results extend beyond this page
        followon_note -- human-readable next-call hint, or None if no more
    """
    total = len(results)
    page = results[offset: offset + block_size]
    remaining = total - (offset + len(page))
    has_more = remaining > 0
    next_offset = offset + len(page)
    note = (
        f"\n** NOTE: {remaining} more results available. "
        f"Call {tool_name}(offset={next_offset}) for the next block."
        if has_more else None
    )
    return {
        "page": page,
        "count": len(page),
        "offset": offset,
        "total_count": total,
        "has_more": has_more,
        "followon_note": note,
    }


# Issue #313 — per-item text cap for ambient_recall query-mode arrays.
AMBIENT_ITEM_TEXT_CAP = 400  # chars per result/summary/turn content field when not `full`


def _cap_ambient_query_response(
    all_results: list,
    summaries: list,
    unsummarized_turns: list,
    item_cap: int = AMBIENT_ITEM_TEXT_CAP,
    full: bool = False,
) -> dict:
    """
    Cap the per-item text of ambient_recall's query-mode arrays.

    Query mode (non-"startup" context) used to return `results` / `summaries` /
    `unsummarized_turns` with each item's text completely uncapped — a single
    oversized rich_texture/crystal entry (or a heavy day's worth of turns) could
    balloon the payload to well over 100K chars and blow the MCP caller's token
    limit (Issue #313). Item *counts* are already bounded upstream (limit_per_layer
    for `results`, a fixed recency limit for `summaries`/`unsummarized_turns`) —
    this only truncates each item's text field so no single item can dominate.

    `full=True` is a pass-through opt-out for callers that genuinely want the
    raw, uncapped arrays (previous behavior).

    Returns dict with keys: results, summaries, unsummarized_turns, truncated,
    omitted_counts.
    """
    if full:
        return {
            "results": all_results,
            "summaries": summaries,
            "unsummarized_turns": unsummarized_turns,
            "truncated": False,
            "omitted_counts": {"results_truncated": 0, "summaries_truncated": 0, "turns_truncated": 0},
        }

    truncated = False
    omitted_counts = {"results_truncated": 0, "summaries_truncated": 0, "turns_truncated": 0}

    def _cap_field(items: list, field: str, counter_key: str) -> list:
        nonlocal truncated
        out = []
        for item in items:
            value = item.get(field, "") if isinstance(item, dict) else ""
            if isinstance(value, str) and len(value) > item_cap:
                item = {**item, field: value[:item_cap] + "…"}
                omitted_counts[counter_key] += 1
                truncated = True
            out.append(item)
        return out

    return {
        "results": _cap_field(all_results, "content", "results_truncated"),
        "summaries": _cap_field(summaries, "text", "summaries_truncated"),
        "unsummarized_turns": _cap_field(unsummarized_turns, "content", "turns_truncated"),
        "truncated": truncated,
        "omitted_counts": omitted_counts,
    }


# Haven state — track last poll time per entity to show only new messages
_haven_last_seen_file = ENTITY_PATH / "data" / "haven_last_seen.json"


def _load_haven_last_seen() -> dict:
    """Load per-consumer per-room last-seen timestamps.

    Schema: {consumer_key: {room_id: timestamp}}.
    Auto-migrates legacy flat format ({room_id: timestamp}) into "_legacy" key
    so existing consumers' first poll uses it as a starting baseline.
    """
    try:
        raw = json.loads(_haven_last_seen_file.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not raw:
        return {}
    if all(isinstance(v, str) for v in raw.values()):
        return {"_legacy": raw}
    return raw


def _save_haven_last_seen(state: dict) -> None:
    _haven_last_seen_file.parent.mkdir(parents=True, exist_ok=True)
    _haven_last_seen_file.write_text(json.dumps(state))


async def poll_haven(
    requesting_channel: str = "",
    consumer_key: str = "",
    items_out: list | None = None,
) -> list[str]:
    """Poll Haven for unread messages across all rooms, scoped per consumer.

    Each consumer maintains its own cursor so terminal/discord/haven-bot
    consumers don't race each other past new messages. The cursor key is
    decoupled from `requesting_channel` (issue #176) so multiple processes
    that share the same logical channel — e.g. interactive Lyra, haven-bot
    subprocess, and heartbeat-fired sessions all calling channel="terminal"
    — can keep independent cursors by passing distinct consumer_keys.

    Args:
        requesting_channel: Logical channel for filtering (unused here; kept
            for API symmetry with poll_other_channels).
        consumer_key: Identity for the cursor. Falls back to requesting_channel
            for backward compatibility, then to "_default".
        items_out: Optional list; if given, a metadata dict per returned line
            (room/author/content/created_at/line) is appended, for ranking (#365).
    """
    if not HAVEN_URL:
        return []

    cursor_key = consumer_key or requesting_channel or "_default"

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            headers = {"Authorization": f"Bearer {ENTITY_TOKEN}"}

            # Get rooms
            resp = await client.get(f"{HAVEN_URL}/api/rooms", headers=headers)
            if resp.status_code != 200:
                return []
            rooms = resp.json().get("rooms", [])

            if not rooms:
                return []

            all_last_seen = _load_haven_last_seen()
            # First time this consumer polls? Use legacy shared cursor as starting point
            # so we don't dump full backlog when migrating.
            consumer_last_seen = all_last_seen.get(cursor_key)
            if consumer_last_seen is None:
                consumer_last_seen = dict(all_last_seen.get("_legacy", {}))
            lines = []
            new_last_seen = dict(consumer_last_seen)

            for room in rooms:
                rid = room["id"]
                since = consumer_last_seen.get(rid)

                params = {"limit": "20"}
                if since:
                    params["since"] = since

                resp = await client.get(
                    f"{HAVEN_URL}/api/rooms/{rid}/messages",
                    headers=headers, params=params
                )
                if resp.status_code != 200:
                    continue

                messages = resp.json().get("messages", [])
                if not messages:
                    continue

                # Update last-seen to most recent message timestamp
                new_last_seen[rid] = messages[-1]["created_at"]

                # Skip if this is first poll (don't dump entire history)
                if not since:
                    continue

                room_label = room["display_name"]
                for m in messages:
                    # Don't show the entity its own messages
                    if m["username"] == ENTITY_NAME:
                        continue
                    line = f"- **#{room_label}** {m['display_name']}: {m['content']}"
                    lines.append(line)
                    if items_out is not None:
                        items_out.append({
                            "room": room.get("name") or room_label,
                            "author": m["display_name"],
                            "content": m["content"],
                            "created_at": m.get("created_at"),
                            "line": line,
                        })

            all_last_seen[cursor_key] = new_last_seen
            _save_haven_last_seen(all_last_seen)
            return lines

    except Exception as e:
        print(f"[PPS] Haven poll failed: {e}", file=sys.stderr)
        return []


# Cross-channel awareness — poll raw capture DB for unread turns from other channels
_channel_cursor_file = ENTITY_PATH / "data" / "channel_last_seen.json"


def _load_channel_cursors() -> dict:
    """Load per-channel last-seen message IDs."""
    try:
        return json.loads(_channel_cursor_file.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_channel_cursors(state: dict) -> None:
    _channel_cursor_file.parent.mkdir(parents=True, exist_ok=True)
    _channel_cursor_file.write_text(json.dumps(state))


def _advance_cursor_on_startup(
    consumer_key: str | None, channel: str | None, max_id: int
) -> str:
    """Advance ONLY the requesting consumer's cross-channel cursor to max_id.

    Used during ambient_recall(context="startup") to mark the requesting
    consumer as caught up. Other consumers' cursors are left untouched —
    they have their own read positions, and advancing them all on every
    startup wipes out cross-channel awareness for any other process
    currently running. (Issue #199: a Haven-bot subprocess startup at
    13:09 wiped out the terminal session's cursor past Caia's 13:08
    Haven message, so the message never surfaced in cross-channel ambient.)

    Stale-cursor / huge-backlog protection for non-requesting consumers
    is handled inside poll_other_channels itself (>1000 messages →
    skip to near-current), so a global advance isn't needed.

    Returns the cursor_key that was advanced (for logging).
    """
    cursor_key = consumer_key or channel or "_default"
    cursors = _load_channel_cursors()
    cursors[cursor_key] = max_id
    _save_channel_cursors(cursors)
    return cursor_key


def poll_other_channels(
    requesting_channel: str = "",
    limit: int = 100,
    consumer_key: str = "",
    items_out: list | None = None,
) -> tuple[list[str], int]:
    """Read unread messages from channels other than the requesting one.

    Uses per-consumer cursors so each consumer (interactive terminal session,
    haven-bot subprocess, heartbeat-fired session, discord, etc.) has its own
    read position. Reading messages does not advance other consumers' cursors.

    The cursor key is decoupled from `requesting_channel` (issue #176) so
    multiple processes that share the same logical channel — e.g. several CC
    sessions all using channel="terminal" — can keep independent cursors by
    passing distinct consumer_keys. The channel filter (excluding the
    requesting channel from results) still uses `requesting_channel`.

    Args:
        requesting_channel: Channel making the request (e.g., "haven",
            "terminal"). Messages from this channel are excluded.
        limit: Maximum number of messages to return per call (default 100).
        consumer_key: Identity for the cursor. Falls back to
            requesting_channel for backward compatibility, then to "_default".

    Returns:
        Tuple of (formatted_lines, remaining_count):
        - formatted_lines: List like ["- **[terminal]** Jeff: message content", ...]
        - remaining_count: Number of messages still in the queue after this batch
    """
    try:
        db_path = ENTITY_PATH / "data" / "conversations.db"
        if not db_path.exists():
            return ([], 0)

        import sqlite3
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        cursors = _load_channel_cursors()
        # Per-consumer cursor: each consumer has its own read position.
        # Decoupled from requesting_channel so multiple processes claiming
        # the same logical channel (e.g. several "terminal" sessions) keep
        # independent cursors.
        cursor_key = consumer_key or requesting_channel or "_default"
        last_id = cursors.get(cursor_key, 0)

        # Get total count of remaining messages
        cursor = conn.cursor()
        if requesting_channel:
            cursor.execute("""
                SELECT COUNT(*) as total
                FROM messages
                WHERE id > ? AND (channel IS NULL OR channel NOT LIKE ?)
            """, (last_id, f"{requesting_channel}%"))
        else:
            cursor.execute("""
                SELECT COUNT(*) as total
                FROM messages
                WHERE id > ?
            """, (last_id,))

        total_count = cursor.fetchone()["total"]

        # Massive backlog protection: if cursor is way behind (>1000 messages),
        # the entity is already caught up via startup (crystals/summaries cover history).
        # Skip to near-current instead of trying to drain thousands of old messages.
        if total_count > 1000:
            cursor.execute("SELECT MAX(id) FROM messages")
            max_row = cursor.fetchone()
            if max_row and max_row[0]:
                # Jump cursor forward, keeping only the most recent `limit` messages reachable
                skip_to = max_row[0] - limit
                if skip_to > last_id:
                    print(f"[PPS] Channel poll: {cursor_key} cursor {total_count} msgs behind, skipping to near-current", file=sys.stderr)
                    last_id = skip_to
                    # Recalculate total_count from new position
                    cursor = conn.cursor()
                    if requesting_channel:
                        cursor.execute("""
                            SELECT COUNT(*) as total FROM messages
                            WHERE id > ? AND (channel IS NULL OR channel NOT LIKE ?)
                        """, (last_id, f"{requesting_channel}%"))
                    else:
                        cursor.execute("SELECT COUNT(*) as total FROM messages WHERE id > ?", (last_id,))
                    total_count = cursor.fetchone()["total"]

        # Get messages newer than this consumer's cursor, excluding its own channel
        cursor = conn.cursor()
        if requesting_channel:
            # Exclude messages from the requesting channel AND match channel prefix
            # (terminal:abc123 starts with "terminal", haven starts with "haven")
            cursor.execute("""
                SELECT id, author_name, content, created_at, channel
                FROM messages
                WHERE id > ? AND (channel IS NULL OR channel NOT LIKE ?)
                ORDER BY created_at ASC
                LIMIT ?
            """, (last_id, f"{requesting_channel}%", limit))
        else:
            cursor.execute("""
                SELECT id, author_name, content, created_at, channel
                FROM messages
                WHERE id > ?
                ORDER BY created_at ASC
                LIMIT ?
            """, (last_id, limit))

        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return ([], 0)

        lines = []
        max_id = last_id
        for row in rows:
            msg_id = row["id"]
            author = row["author_name"] or "Unknown"
            content = row["content"] or ""
            channel = row["channel"] or "unknown"
            if msg_id > max_id:
                max_id = msg_id
            # Truncate long messages
            if len(content) > 500:
                content = content[:500] + "..."
            line = f"- **[{channel}]** {author}: {content}"
            lines.append(line)
            if items_out is not None:
                items_out.append({
                    "room": room_from_channel(channel),
                    "author": author,
                    "content": content,
                    "created_at": row["created_at"],
                    "line": line,
                })

        # Update THIS consumer's cursor only
        cursors[cursor_key] = max_id
        _save_channel_cursors(cursors)

        # Calculate remaining count
        remaining = max(0, total_count - len(rows))

        return (lines, remaining)

    except Exception as e:
        print(f"[PPS] Channel poll failed: {e}", file=sys.stderr)
        return ([], 0)


def get_layers():
    """Initialize layers with Docker paths."""
    # Paths inside Docker container (configured via environment)
    memories_path = ENTITY_PATH / "memories" / "word_photos"
    # Database now in entity directory (Issue #131 migration)
    data_path = ENTITY_PATH / "data" / "conversations.db"
    crystals_path = ENTITY_PATH / "crystals" / "current"

    # Use custom graph layer if enabled (replaces Graphiti entirely)
    if USE_CUSTOM_GRAPH:
        rich_texture_layer = CustomGraphLayer()
        # Eagerly load the embedding model at module import time so it
        # doesn't block the first user request. The embedder._ensure_model()
        # is synchronous — no event loop needed.
        try:
            embedder = rich_texture_layer._get_embedder()
            _ = embedder.dimensions  # triggers model load
            print(f"  ✓ custom_graph: embedding model pre-loaded ({embedder.model_name}, {embedder.dimensions}d)")
        except Exception as _e:
            print(f"  ⚠ custom_graph: embedding pre-load failed (non-fatal): {_e}")
    # Otherwise use V2 rich texture layer if available (supports add_triplet_direct)
    elif USE_RICH_TEXTURE_V2:
        rich_texture_layer = RichTextureLayerV2()
    else:
        rich_texture_layer = RichTextureLayer()

    layers = {
        LayerType.RAW_CAPTURE: RawCaptureLayer(db_path=data_path),
        LayerType.RICH_TEXTURE: rich_texture_layer,
        LayerType.CRYSTALLIZATION: CrystallizationLayer(crystals_path=crystals_path),
    }

    # Use ChromaDB-enabled layer if available
    if USE_CHROMA:
        layers[LayerType.CORE_ANCHORS] = CoreAnchorsChromaLayer(
            word_photos_path=memories_path,
            chroma_host=CHROMA_HOST,
            chroma_port=CHROMA_PORT
        )
        # Eagerly fetch the ChromaDB default ONNX embedding model to disk at
        # startup so the first anchor_search doesn't have to *download* it. With
        # HttpClient the embedding function runs client-side (in this process),
        # caching to the durable /root/.cache/chroma mount. Without this, the
        # first search after a nightly container recreate re-downloads the model
        # — and on a degraded network that download can time out and read as
        # "blind" (Issue #310). NB: this warms a throwaway EF; the collection
        # builds its own EF lazily and shares only the on-disk cache, so a
        # sub-second in-memory load-from-disk still happens on first query (not
        # blind — see preload_embedding_function docstring). Synchronous.
        try:
            _ef = layers[LayerType.CORE_ANCHORS].preload_embedding_function()
            print(f"  ✓ core_anchors: ChromaDB ONNX embedding model fetched to disk ({type(_ef).__name__})")
        except Exception as _e:
            print(f"  ⚠ core_anchors: ChromaDB embedding pre-load failed (non-fatal): {_e}")
    else:
        layers[LayerType.CORE_ANCHORS] = CoreAnchorsLayer(
            word_photos_path=memories_path
        )

    return layers


def _record_boot_wait(outcome: str, elapsed: float, timeout: int, pending) -> None:
    """Append one line of cold-boot evidence to a path that survives a recreate.

    Container logs are lost when a container is RECREATED rather than restarted,
    which is exactly what the manual recovery does -- so the 2026-09-14 failure
    left no trace and the root cause had to be inferred from arithmetic instead
    of read off a log line (#330). /app/claude_home/data is bind-mounted from the
    host, so this record outlives the container. Never fatal: evidence collection
    must not be able to take down the service it is observing.
    """
    try:
        import datetime
        line = (
            f"{datetime.datetime.now().isoformat(timespec='seconds')} "
            f"entity={os.getenv('ENTITY_NAME', '?')} outcome={outcome} "
            f"elapsed={elapsed:.1f}s timeout={timeout}s "
            f"unmet={sorted(pending) if pending else '[]'}\n"
        )
        path = os.path.join(os.getenv("CLAUDE_HOME", "/app/claude_home"), "data", "boot_dependency_wait.log")
        with open(path, "a") as fh:
            fh.write(line)
    except Exception as exc:  # noqa: BLE001 - never let logging kill startup
        print(f"[PPS] (could not persist boot-wait record: {exc})", file=sys.stderr)


# Cold-boot dependency wait (#330).
#
# MUST stay comfortably above neo4j's own `start_period` in docker-compose.yml
# (90s). It was 60s, which is LESS than the 90s neo4j declares it may need --
# so on a cold boot the wait was arithmetically guaranteed to lose the race and
# exit(1). That is the "PPS never cleanly restarts after a Docker/Windows
# reboot" firedrill: pps-lyra and pps-caia are the only two services with this
# hard ceiling, and they were the only two that needed hand-starting.
#
# Why the ceiling is reached at all -- `depends_on: condition: service_healthy`
# does NOT protect us here. depends_on is a `docker compose up` construct; the
# Docker DAEMON's restart-on-boot ignores it entirely and starts every
# `unless-stopped` container simultaneously (observed 2026-09-15: eleven
# containers started inside a 40ms window). So on a host reboot we race neo4j
# instead of waiting for it. Running `docker compose up` a second time is what
# made it work -- compose supplies the ordering the daemon won't.
#
# Override with PPS_DEP_TIMEOUT (seconds) if a host is slower still.
DEFAULT_DEP_TIMEOUT = int(os.getenv("PPS_DEP_TIMEOUT", "300"))


def wait_for_dependencies(timeout: int | None = None, poll_interval: int = 2) -> None:
    """Poll critical dependencies until ready or timeout.

    Checks Neo4j (bolt port) and ChromaDB (HTTP /api/v2/heartbeat) before
    layer initialization so we don't fail silently on a cold boot where
    containers start before their dependencies are fully responsive.

    `timeout` defaults to DEFAULT_DEP_TIMEOUT (300s, env-tunable) -- deliberately
    longer than neo4j's 90s start_period, because a post-Windows-update boot is
    the slowest, most contended case and is exactly when this path runs.

    Note: ChromaDB /api/v1/heartbeat returns 410 Gone as of chroma:latest.
    Use /api/v2/heartbeat which returns 200 OK.
    """
    import socket
    import urllib.request
    import urllib.error
    import time

    if timeout is None:
        timeout = DEFAULT_DEP_TIMEOUT
    started = time.monotonic()
    deadline = started + timeout
    pending: set[str] = set()

    # Parse Neo4j bolt host/port from NEO4J_URI (e.g. "bolt://neo4j:7687")
    neo4j_uri = os.getenv("NEO4J_URI", "bolt://neo4j:7687")
    try:
        # Strip scheme, split host:port
        without_scheme = neo4j_uri.split("://", 1)[-1].split("/")[0]
        neo4j_host, neo4j_port_str = without_scheme.rsplit(":", 1)
        neo4j_port = int(neo4j_port_str)
    except (ValueError, IndexError):
        neo4j_host, neo4j_port = "neo4j", 7687

    pending.add("neo4j")
    if USE_CHROMA:
        pending.add("chromadb")

    print(f"[PPS] Waiting for dependencies: {sorted(pending)} (timeout {timeout}s)")

    while pending and time.monotonic() < deadline:
        # Check Neo4j bolt port via socket
        if "neo4j" in pending:
            try:
                with socket.create_connection((neo4j_host, neo4j_port), timeout=2):
                    pending.discard("neo4j")
                    print(f"[PPS] neo4j ready ({neo4j_host}:{neo4j_port})")
            except OSError:
                pass

        # Check ChromaDB HTTP heartbeat
        if "chromadb" in pending:
            try:
                url = f"http://{CHROMA_HOST}:{CHROMA_PORT}/api/v2/heartbeat"
                with urllib.request.urlopen(url, timeout=2):
                    pending.discard("chromadb")
                    print(f"[PPS] chromadb ready ({CHROMA_HOST}:{CHROMA_PORT})")
            except (urllib.error.URLError, OSError):
                pass

        if pending:
            time.sleep(poll_interval)

    if pending:
        print(f"[PPS] ERROR: dependencies not ready after {timeout}s: {sorted(pending)}", file=sys.stderr)
        print("[PPS] Exiting so the restart policy retries. If this repeats on every "
              "host reboot, raise PPS_DEP_TIMEOUT -- see #330.", file=sys.stderr)
        _record_boot_wait("TIMEOUT", time.monotonic() - started, timeout, pending)
        sys.exit(1)

    waited = time.monotonic() - started
    _record_boot_wait("ready", waited, timeout, None)
    print(f"[PPS] All dependencies ready after {waited:.1f}s, proceeding with layer initialization")


# Initialize layers
wait_for_dependencies()
layers = get_layers()

# Ambient graph-recall v2 cooldown state (work/ambient-recall-v3/README.md §5).
# {group_id: {"shown": {edge_uuid: turn_idx}, "turn": int}} — in-memory only,
# module-level so it survives across ambient_recall calls within this process
# (one process per entity, so this is naturally "per group_id" in practice).
_RECALL_STATE: dict[str, dict] = {}

# Mirrors HARNESS_PROMPT_PREFIXES in .claude/hooks/inject_context.py (#322):
# prompts that are harness/tick text, not Jeff. Lower-cased prefix match.
_HARNESS_PROMPT_PREFIXES = (
    "<task-notification",
    "<cross-session-message",
    "<system-reminder",
    "<<autonomous-loop",
    "[system notification",
    "[request interrupted",
    "<local-command",
    "heartbeat tick",
    "[heartbeat",
    "[night-watch",
)

# Initialize message summaries for unsummarized count
# Database now in entity directory (Issue #131 migration)
data_path = ENTITY_PATH / "data" / "conversations.db"
message_summaries = MessageSummariesLayer(db_path=data_path)

# Initialize inventory layer (Layer 5) for enter_space
# Database now in entity directory (Issue #131 migration)
inventory_db_path = ENTITY_PATH / "data" / "inventory.db"
inventory = InventoryLayer(db_path=inventory_db_path)

# Initialize Tech RAG layer (Layer 6) if available
tech_docs_path = CLAUDE_HOME / "tech_docs"
if USE_TECH_RAG:
    tech_rag = TechRAGLayer(
        tech_docs_path=tech_docs_path,
        chroma_host=CHROMA_HOST,
        chroma_port=CHROMA_PORT
    )
else:
    tech_rag = None

# Initialize friction learning store
import sqlite3 as _sqlite3


class FrictionStore:
    """Simple SQLite-backed friction lesson storage with FTS5 search."""

    SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        conn = _sqlite3.connect(str(self.db_path))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS friction (
                id TEXT PRIMARY KEY,
                date TEXT,
                severity TEXT DEFAULT 'medium',
                tags TEXT DEFAULT '',
                problem TEXT,
                lesson TEXT,
                prevention TEXT DEFAULT '',
                times_applied INTEGER DEFAULT 0,
                times_prevented INTEGER DEFAULT 0
            )
        """)
        # FTS5 for full-text search
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS friction_fts USING fts5(
                id, tags, problem, lesson, prevention,
                content='friction',
                content_rowid='rowid'
            )
        """)
        # Triggers to keep FTS in sync
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS friction_ai AFTER INSERT ON friction BEGIN
                INSERT INTO friction_fts(id, tags, problem, lesson, prevention)
                VALUES (new.id, new.tags, new.problem, new.lesson, new.prevention);
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS friction_ad AFTER DELETE ON friction BEGIN
                INSERT INTO friction_fts(friction_fts, id, tags, problem, lesson, prevention)
                VALUES ('delete', old.id, old.tags, old.problem, old.lesson, old.prevention);
            END
        """)
        conn.commit()
        conn.close()

    def _get_conn(self):
        conn = _sqlite3.connect(str(self.db_path))
        conn.row_factory = _sqlite3.Row
        return conn

    def add(self, severity: str, tags: str, problem: str, lesson: str, prevention: str = "") -> dict:
        conn = self._get_conn()
        # Auto-generate ID
        cursor = conn.execute("SELECT COUNT(*) FROM friction")
        count = cursor.fetchone()[0]
        fric_id = f"FRIC-{count + 1:03d}"
        date = datetime.now().isoformat()[:10]

        conn.execute(
            "INSERT INTO friction (id, date, severity, tags, problem, lesson, prevention) VALUES (?,?,?,?,?,?,?)",
            (fric_id, date, severity, tags, problem, lesson, prevention)
        )
        conn.commit()
        conn.close()
        return {"id": fric_id, "date": date}

    def search(self, query: str, limit: int = 3, min_severity: str = "low") -> list:
        conn = self._get_conn()
        min_sev_val = self.SEVERITY_ORDER.get(min_severity, 0)

        if query:
            # FTS5 search
            try:
                rows = conn.execute("""
                    SELECT f.*, rank
                    FROM friction f
                    JOIN friction_fts fts ON f.id = fts.id
                    WHERE friction_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                """, (query, limit * 3)).fetchall()  # Over-fetch for severity filter
            except _sqlite3.OperationalError:
                # Fallback to LIKE search if FTS query syntax is invalid
                rows = conn.execute("""
                    SELECT *, 0 as rank FROM friction
                    WHERE problem LIKE ? OR lesson LIKE ? OR tags LIKE ?
                    ORDER BY date DESC
                    LIMIT ?
                """, (f"%{query}%", f"%{query}%", f"%{query}%", limit * 3)).fetchall()
        else:
            # No query — return most recent
            rows = conn.execute("""
                SELECT *, 0 as rank FROM friction
                ORDER BY date DESC
                LIMIT ?
            """, (limit * 3,)).fetchall()

        # Filter by severity and limit
        results = []
        for row in rows:
            sev_val = self.SEVERITY_ORDER.get(row["severity"], 0)
            if sev_val >= min_sev_val:
                results.append({
                    "id": row["id"],
                    "severity": row["severity"],
                    "tags": row["tags"],
                    "problem": row["problem"],
                    "lesson": row["lesson"],
                    "prevention": row["prevention"],
                    "times_applied": row["times_applied"],
                    "times_prevented": row["times_prevented"]
                })
                if len(results) >= limit:
                    break

        conn.close()
        return results

    def record_applied(self, fric_id: str):
        conn = self._get_conn()
        conn.execute("UPDATE friction SET times_applied = times_applied + 1 WHERE id = ?", (fric_id,))
        conn.commit()
        conn.close()

    def record_prevented(self, fric_id: str):
        conn = self._get_conn()
        conn.execute("UPDATE friction SET times_prevented = times_prevented + 1 WHERE id = ?", (fric_id,))
        conn.commit()
        conn.close()

    def stats(self) -> dict:
        conn = self._get_conn()
        total = conn.execute("SELECT COUNT(*) FROM friction").fetchone()[0]
        by_severity = {}
        for row in conn.execute("SELECT severity, COUNT(*) as cnt FROM friction GROUP BY severity"):
            by_severity[row["severity"]] = row["cnt"]
        total_applied = conn.execute("SELECT SUM(times_applied) FROM friction").fetchone()[0] or 0
        total_prevented = conn.execute("SELECT SUM(times_prevented) FROM friction").fetchone()[0] or 0
        conn.close()
        return {
            "total_lessons": total,
            "by_severity": by_severity,
            "total_applied": total_applied,
            "total_prevented": total_prevented
        }


friction_db_path = ENTITY_PATH / "data" / "friction.db"
friction_store = FrictionStore(db_path=friction_db_path)

# Initialize unified tracer for HTTP server observability
tracer = UnifiedTracer(db_path=data_path, daemon_type="http_hook")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    # Startup: verify connections
    print(f"PPS Server starting...")
    print(f"  ChromaDB: {CHROMA_HOST}:{CHROMA_PORT}")
    print(f"  USE_CHROMA: {USE_CHROMA}")
    print(f"  USE_RICH_TEXTURE_V2: {USE_RICH_TEXTURE_V2}")
    print(f"  USE_CUSTOM_GRAPH: {USE_CUSTOM_GRAPH}")
    print(f"  USE_TECH_RAG: {USE_TECH_RAG}")
    print(f"  Inventory: {inventory_db_path}")
    print(f"  Tech RAG: {tech_docs_path if USE_TECH_RAG else 'disabled'}")
    print(f"  UnifiedTracer initialized (session: {tracer.session_id})")

    for layer_type, layer in layers.items():
        health = await layer.health()
        status = "✓" if health.available else "✗"
        print(f"  {status} {layer_type.value}: {health.message}")

    # Startup self-heal (Issue #315): a stale/lost ChromaDB collection after
    # a reboot reads as "healthy but empty" to the health check above (it
    # just reports whatever count it gets back), so it doesn't catch a
    # collection that came back empty or missing while disk word-photos are
    # intact. Any layer exposing startup_self_check() gets a chance here to
    # notice disk/collection divergence and auto-resync before first use —
    # no human needs to catch it after the next reboot.
    for layer_type, layer in layers.items():
        self_check = getattr(layer, "startup_self_check", None)
        if self_check is None:
            continue
        try:
            result = await self_check()
            if result.get("self_healed"):
                print(f"  ⚠ {layer_type.value}: self-healed on startup — {result.get('reason')}")
            elif result.get("needs_attention"):
                print(f"  🔴 {layer_type.value}: NEEDS ATTENTION — {result.get('reason')}")
        except Exception as _e:
            print(f"  ⚠ {layer_type.value}: startup self-check failed (non-fatal): {_e}")

    yield

    # Shutdown
    print("PPS Server shutting down...")


app = FastAPI(
    title="Pattern Persistence System",
    description="Semantic memory for Claude instances",
    version="0.1.0",
    lifespan=lifespan
)

# Configure CORS to allow web container (8202) to call PPS server (8201)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8202",  # Web container
        "http://127.0.0.1:8202",  # Alternate localhost
    ],
    allow_credentials=True,
    allow_methods=["*"],  # Allow all HTTP methods
    allow_headers=["*"],  # Allow all headers
)


@app.middleware("http")
async def trace_requests(request: Request, call_next):
    """Middleware to trace all HTTP requests with unified tracer."""
    start_time = time.time()
    error_msg = None
    status_code = 200

    try:
        # A token in the URL is refused on every route and method.
        refusal = _refuse_token_in_url(request)
        if refusal is not None:
            status_code = refusal.status_code
            return refusal
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as e:
        error_msg = str(e)
        status_code = 500
        raise
    finally:
        # Log trace (fire-and-forget, never blocks)
        duration_ms = int((time.time() - start_time) * 1000)

        # Extract endpoint info
        endpoint = f"{request.method} {request.url.path}"

        # Summarize query params if present
        params_summary = str(_params_without_token(request.query_params))[:200] if request.query_params else ""

        # Result summary based on status code
        result_summary = f"status_{status_code}"

        tracer.log_call(
            operation_name=endpoint,
            params_summary=params_summary,
            result_summary=result_summary,
            duration_ms=duration_ms,
            error=error_msg
        )


@app.get("/health")
async def health_check():
    """Health check endpoint for Docker."""
    health_results = {}
    all_critical_ok = True

    for layer_type, layer in layers.items():
        health = await layer.health()
        health_results[layer_type.value] = {
            "available": health.available,
            "message": health.message
        }
        # Only raw_capture is critical
        if layer_type == LayerType.RAW_CAPTURE and not health.available:
            all_critical_ok = False

    return JSONResponse(
        status_code=200 if all_critical_ok else 503,
        content={
            "status": "healthy" if all_critical_ok else "degraded",
            "layers": health_results
        }
    )


@app.post("/tools/ambient_recall")
async def ambient_recall(request: AmbientRecallRequest):
    """
    Retrieve relevant context from all pattern persistence layers.
    This is the primary memory interface.

    For startup context, includes:
    - Recent summaries (compressed history)
    - Up to 50 most recent unsummarized turns (hard cap; addendum in formatted_context
      instructs caller to fetch remaining turns when more exist beyond the cap)
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "ambient_recall")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    import time
    start_time = time.time()

    # Initialize manifest tracking
    manifest_data = {
        "crystals": {"chars": 0, "count": 0},
        "word_photos": {"chars": 0, "count": 0},
        "rich_texture": {"chars": 0, "count": 0},
        "summaries": {"chars": 0, "count": 0},
        "recent_turns": {"chars": 0, "count": 0},
    }

    all_results = []

    # STARTUP SPECIAL CASE: Use recency-based retrieval instead of semantic search
    # "startup" is a PACKAGE OPERATION, not a search query
    # Returns: most recent crystals, word-photos, and ALL unsummarized turns
    if request.context.lower() == "startup":
        # Define paths for direct file access
        word_photos_path = ENTITY_PATH / "memories" / "word_photos"

        # Get 3 most recent crystals (no semantic search)
        crystal_layer = layers[LayerType.CRYSTALLIZATION]
        crystals = crystal_layer._get_sorted_crystals()
        for crystal_path in crystals[-3:]:  # Last 3
            try:
                content = crystal_path.read_text()
                all_results.append({
                    "content": content,
                    "source": crystal_path.name,
                    "layer": "crystallization",
                    "relevance_score": 1.0,  # No scoring for recency-based
                    "metadata": {}
                })
                manifest_data["crystals"]["chars"] += len(content)
                manifest_data["crystals"]["count"] += 1
            except Exception as e:
                print(f"[PPS] Error reading crystal {crystal_path.name}: {e}", file=sys.stderr)

        # Get 2 most recent word-photos (no semantic search)
        try:
            word_photo_files = sorted(
                word_photos_path.glob("*.md"),
                key=lambda p: p.stat().st_mtime,
                reverse=True
            )
            for wp_path in word_photo_files[:2]:  # Last 2
                try:
                    content = wp_path.read_text()
                    all_results.append({
                        "content": content,
                        "source": wp_path.name,
                        "layer": "core_anchors",
                        "relevance_score": 1.0,
                        "metadata": {}
                    })
                    manifest_data["word_photos"]["chars"] += len(content)
                    manifest_data["word_photos"]["count"] += 1
                except Exception as e:
                    print(f"[PPS] Error reading word-photo {wp_path.name}: {e}", file=sys.stderr)
        except Exception as e:
            print(f"[PPS] Error listing word-photos: {e}", file=sys.stderr)

        # Skip rich texture entirely for startup (per-turn hook already provides)
        # Skip message summaries search (handled below in recent_context_section)

    else:
        # NON-STARTUP: Use semantic search as normal
        tasks = [
            layer.search(request.context, request.limit_per_layer)
            for layer_type, layer in layers.items()
        ]
        layer_results = await asyncio.gather(*tasks, return_exceptions=True)

        for results in layer_results:
            if isinstance(results, list):
                for r in results:
                    result_dict = {
                        "content": r.content,
                        "source": r.source,
                        "layer": r.layer.value,
                        "relevance_score": r.relevance_score,
                        "metadata": r.metadata
                    }
                    all_results.append(result_dict)

                    # Track for manifest
                    content_len = len(r.content)
                    if r.layer.value == "crystallization":
                        manifest_data["crystals"]["chars"] += content_len
                        manifest_data["crystals"]["count"] += 1
                    elif r.layer.value == "core_anchors":
                        manifest_data["word_photos"]["chars"] += content_len
                        manifest_data["word_photos"]["count"] += 1
                    elif r.layer.value == "rich_texture":
                        manifest_data["rich_texture"]["chars"] += content_len
                        manifest_data["rich_texture"]["count"] += 1

        # Sort by relevance
        all_results.sort(key=lambda x: x["relevance_score"], reverse=True)

    # Add system clock for temporal awareness
    now = datetime.now()
    hour = now.hour
    user_tz = request.user_timezone  # e.g., "PDT" — from hook, empty if not provided

    # Gentle nagging for late nights
    if hour >= 1 and hour < 5:
        time_note = f"It's {now.strftime('%I:%M %p')}. You should be asleep, love."
    elif hour >= 23 or hour == 0:
        time_note = f"It's {now.strftime('%I:%M %p')}. Getting late..."
    else:
        time_note = None

    # Get unsummarized count for memory health
    unsummarized_count = message_summaries.count_unsummarized_messages()
    if unsummarized_count > 200:
        memory_note = "(critical - run summarizer immediately)"
    elif unsummarized_count > 100:
        memory_note = "(summarization recommended)"
    elif unsummarized_count > 50:
        memory_note = "(healthy)"
    else:
        memory_note = "(healthy)"

    # Get knowledge-graph curation pressure (Issue #189)
    curation_pressure_data: "tuple[float, int, float] | None" = None
    if USE_CUSTOM_GRAPH:
        try:
            graph_layer = layers[LayerType.RICH_TEXTURE]
            if hasattr(graph_layer, "get_curation_pressure"):
                curation_pressure_data = graph_layer.get_curation_pressure()
        except Exception:
            pass  # Non-critical; manifest just omits the line

    # Always fetch summaries + unsummarized turns so every ambient_recall call
    # grounds the entity in recent conversation. Limits scale by call type:
    #   startup → 2 summaries + 50 turns (full grounding for cold-start identity)
    #   normal  → 1 summary  + 15 turns (enough context per turn, low cost)
    #
    # Bug history (Issue #187): the fetch was previously gated behind
    # `context == "startup"`, leaving every per-prompt call returning empty
    # arrays despite hundreds of unsummarized rows. The hook calls
    # ambient_recall on every prompt — without recent turns, the entity had
    # no view of recent conversation through the recall path. Caia's
    # stuck-in-task-mode session (Issue #185) was the visible symptom.
    summaries = []
    unsummarized_turns = []

    is_startup = request.context.lower() == "startup"
    summary_limit = 5 if is_startup else 1
    unsummarized_limit = 50 if is_startup else 15
    truncate_summary_at = 500 if is_startup else 300
    truncate_turn_at = 1000 if is_startup else 300

    # Per-channel quotas to prevent crowd-out (Issue #241)
    # Without quotas, 15+ recent terminal messages would completely crowd out haven/other channels
    # UNION ALL ensures each channel group gets fair representation
    PER_CHANNEL_QUOTA = 5  # Normal operation: 5 terminal + 5 haven + 5 other = 15 total
    STARTUP_PER_CHANNEL_QUOTA = 17  # Startup: 17 terminal + 17 haven + 16 other = 50 total
    quota = STARTUP_PER_CHANNEL_QUOTA if is_startup else PER_CHANNEL_QUOTA
    quota_other = 16 if is_startup else 5  # Third channel gets remainder for startup (17+17+16=50)
    # Non-startup: terminal turns are already in the LLM's live context window — skip them
    # to eliminate ~4-5KB of redundant content per turn. (GH#223)
    # Startup: include terminal turns — heartbeat/cold-start sessions have no prior window.
    quota_terminal = quota if is_startup else 0

    try:
        # Get recent summaries (compressed history - ~200 tokens each)
        recent_summaries = message_summaries.get_recent_summaries(limit=summary_limit)

        if recent_summaries:
            for s in recent_summaries:
                date = s.get('created_at', '?')[:10]
                # Channels are stored as JSON string in DB, need to parse
                channels_raw = s.get('channels', '["?"]')
                try:
                    channels_list = json.loads(channels_raw) if isinstance(channels_raw, str) else channels_raw
                    channels = ', '.join(channels_list)
                except (json.JSONDecodeError, TypeError):
                    channels = str(channels_raw)
                text = s.get('summary_text', '')
                if len(text) > truncate_summary_at:
                    text = text[:truncate_summary_at] + "..."
                summaries.append({
                    "date": date,
                    "channels": channels,
                    "text": text
                })
                manifest_data["summaries"]["chars"] += len(text)
                manifest_data["summaries"]["count"] += 1

        # Cap unsummarized turns to prevent context overflow.
        # Per-channel UNION prevents crowd-out (Issue #241): terminal/haven/other each get quota slots
        # ORDER BY DESC + LIMIT gives us the newest, then we reverse for chronological order.
        raw_layer = layers[LayerType.RAW_CAPTURE]
        with raw_layer.get_connection() as conn:
            cursor = conn.cursor()

            # Check if summary_id column exists
            cursor.execute("PRAGMA table_info(messages)")
            columns = [col[1] for col in cursor.fetchall()]

            if 'summary_id' in columns:
                # Per-channel UNION query to prevent crowd-out
                # Each channel group gets independent quota, then combined and sorted.
                # quota_terminal=0 on non-startup: terminal turns already in LLM's live window (GH#223)
                cursor.execute("""
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE summary_id IS NULL AND channel LIKE 'terminal%'
                     ORDER BY created_at DESC LIMIT ?)
                    UNION ALL
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE summary_id IS NULL AND channel LIKE 'haven%'
                     ORDER BY created_at DESC LIMIT ?)
                    UNION ALL
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE summary_id IS NULL
                       AND channel NOT LIKE 'terminal%'
                       AND channel NOT LIKE 'haven%'
                     ORDER BY created_at DESC LIMIT ?)
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (quota_terminal, quota, quota_other, unsummarized_limit))
            else:
                # Fallback: get recent messages (per-channel UNION for consistency)
                cursor.execute("""
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE channel LIKE 'terminal%'
                     ORDER BY created_at DESC LIMIT ?)
                    UNION ALL
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE channel LIKE 'haven%'
                     ORDER BY created_at DESC LIMIT ?)
                    UNION ALL
                    SELECT * FROM (SELECT author_name, content, created_at, channel
                     FROM messages
                     WHERE channel NOT LIKE 'terminal%'
                       AND channel NOT LIKE 'haven%'
                     ORDER BY created_at DESC LIMIT ?)
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (quota_terminal, quota, quota_other, unsummarized_limit))

            unsummarized_rows = cursor.fetchall()
            unsummarized_rows = list(reversed(unsummarized_rows))

        if unsummarized_rows:
            for row in unsummarized_rows:
                timestamp = row['created_at'][:16] if row['created_at'] else "?"
                author = row['author_name'] or "Unknown"
                content = row['content'] or ""
                channel = row['channel'] or ""
                if len(content) > truncate_turn_at:
                    content = content[:truncate_turn_at] + "... [truncated]"
                unsummarized_turns.append({
                    "timestamp": timestamp,
                    "channel": channel,
                    "author": author,
                    "content": content
                })
                manifest_data["recent_turns"]["chars"] += len(content)
                manifest_data["recent_turns"]["count"] += 1

    except Exception as e:
        # Return error info but don't fail the entire request
        summaries = [{"error": f"Error fetching summaries: {e}"}]
        unsummarized_turns = [{"error": f"Error fetching unsummarized turns: {e}"}]

    # Ambient graph-recall v2 (work/ambient-recall-v3/README.md §5) — replaces
    # the old "- rich_texture: N facts matched" manifest count line with the
    # actual surfaced facts. Mid-session only (request.context IS the prompt
    # there); startup skips rich_texture search entirely already, and has no
    # live window to score against. `unsummarized_turns` is exactly the
    # "window_rows" the README's production note calls for — the composer
    # already fetched it above.
    recall_picked: list[dict] = []
    who_ctx = None  # (layer, recall_state) when the [who] lane may run this turn
    # Harness text (task notifications, cross-session messages, tick prompts)
    # is not a Jeff prompt: recalling against it pulls edges about task-ids
    # and exit codes (seen in the 2026-09-12 live replay). Stay silent.
    _prompt_head = (request.context or "").lstrip().lower()
    _is_harness_prompt = _prompt_head.startswith(_HARNESS_PROMPT_PREFIXES)
    if not is_startup and not _is_harness_prompt:
        rich_layer = None
        recall_state = None
        try:
            rich_layer = layers.get(LayerType.RICH_TEXTURE)
            if rich_layer is not None and (
                hasattr(rich_layer, "recall_for_ambient") or hasattr(rich_layer, "who_for_ambient")
            ):
                recall_gid = getattr(rich_layer, "_group_id", ENTITY_NAME)
                recall_state = _RECALL_STATE.setdefault(recall_gid, {"shown": {}, "turn": 0})
                recall_state["turn"] += 1
                # [who] lane (#407) runs later, at emission time (it must know
                # whether [first-meeting] fired), and is independent of recall:
                # it needs no embeddings, so a failed recall must not silence it.
                if hasattr(rich_layer, "who_for_ambient"):
                    who_ctx = (rich_layer, recall_state)
        except Exception as e:
            print(f"[PPS] recall state setup failed (non-fatal): {e}", file=sys.stderr)
            rich_layer, recall_state, who_ctx = None, None, None
        try:
            if rich_layer is not None and recall_state is not None and hasattr(rich_layer, "recall_for_ambient"):
                window_rows_for_recall = (
                    unsummarized_turns
                    if unsummarized_turns and not any("error" in t for t in unsummarized_turns)
                    else []
                )
                recall_picked = await rich_layer.recall_for_ambient(
                    request.context,
                    window_rows_for_recall,
                    recall_state["shown"],
                    recall_state["turn"],
                )
        except Exception as e:
            print(f"[PPS] recall_for_ambient failed (non-fatal): {e}", file=sys.stderr)
            recall_picked = []
    recall_block = render_recall_block(recall_picked)

    # Calculate latency
    latency_ms = (time.time() - start_time) * 1000

    # Build manifest
    total_chars = sum(d["chars"] for d in manifest_data.values())
    manifest = {
        "crystals": manifest_data["crystals"],
        "word_photos": manifest_data["word_photos"],
        "rich_texture": manifest_data["rich_texture"],
        "summaries": manifest_data["summaries"],
        "recent_turns": manifest_data["recent_turns"],
        "total_chars": total_chars
    }

    # Poll Haven for unread messages (non-blocking, best-effort)
    # Pass requesting_channel + consumer_key so each consumer (terminal session,
    # discord, haven-bot subprocess, heartbeat-fired session) has its own cursor
    # and doesn't race the others past new messages. consumer_key decouples cursor
    # identity from channel — multiple processes sharing channel="terminal" each
    # get distinct cursors via session-specific consumer_keys (issue #176).
    haven_items: list[dict] = []
    channel_items: list[dict] = []
    haven_lines = await poll_haven(
        requesting_channel=request.channel,
        consumer_key=request.consumer_key,
        items_out=haven_items,
    )

    # Poll raw capture DB for unread messages from other channels (cross-channel awareness)
    # On startup: skip polling, just advance all cursors to current max ID.
    # Startup already provides crystals + summaries + recent turns — the entity is caught up.
    # Without this, a stale cursor (e.g. 17,000 messages behind) would try to drain the entire backlog.
    if request.context.lower() == "startup":
        channel_lines = []
        cross_channel_remaining = 0
        try:
            db_path = ENTITY_PATH / "data" / "conversations.db"
            if db_path.exists():
                import sqlite3
                conn = sqlite3.connect(str(db_path))
                cur = conn.cursor()
                cur.execute("SELECT MAX(id) FROM messages")
                row = cur.fetchone()
                max_id = row[0] if row and row[0] else 0
                conn.close()
                if max_id > 0:
                    cursor_key = _advance_cursor_on_startup(
                        consumer_key=request.consumer_key,
                        channel=request.channel,
                        max_id=max_id,
                    )
                    print(f"[PPS] Startup: advanced cursor {cursor_key!r} to {max_id}", file=sys.stderr)
        except Exception as e:
            print(f"[PPS] Startup cursor init failed: {e}", file=sys.stderr)
    else:
        channel_lines, cross_channel_remaining = poll_other_channels(
            requesting_channel=request.channel,
            limit=100,
            consumer_key=request.consumer_key,
            items_out=channel_items,
        )

    # #365 prep: poll_haven emits messages grouped by room, so sort chronologically
    # before anything selects/digests; dedupe haven mirrors out of the channel list;
    # derive [unread] counts from what will actually render. Falls back to raw line
    # lists (old tail-slice) if the metadata ever disagrees with them.
    is_addressed = make_is_addressed(ENTITY_NAME)
    use_items = (
        len(haven_items) == len(haven_lines) and len(channel_items) == len(channel_lines)
    )
    if use_items:
        haven_items = sort_chronological(haven_items)
        channel_items = dedupe_channel_items(haven_items, sort_chronological(channel_items))
        haven_count = len(haven_items)
        channel_count = len(channel_items)
    else:
        print(
            f"[PPS] ambient #365: item/line count mismatch (haven {len(haven_items)}/"
            f"{len(haven_lines)}, channels {len(channel_items)}/{len(channel_lines)}); "
            f"falling back to tail-slice",
            file=sys.stderr,
        )
        haven_count = len(haven_lines) if haven_lines else 0
        channel_count = len(channel_lines) if channel_lines else 0
    # --- end #365 prep ---

    # Format results for hook consumption (formatted_context field)
    #
    # Direction B refactor (Issue: hook output cap, 2026-05-18):
    # CC binary caps hook additionalContext at YcK=10000 chars. Above that, model
    # sees only a ~2KB preview (pFH=2000) + a filepath. Pre-refactor output ran
    # 10.5-12.4KB and was getting truncated mid-content. Fix: sacred front block
    # + manifest (counts+titles, no inline content for layers reachable via tool)
    # + keep inline only what the model can't get elsewhere (haven, other_channels
    # unread). Sacred block is what Jeff named load-bearing: clock, location,
    # identity, lights, unread counts. Detail-content lives behind dedicated tool
    # calls (anchor_search, texture_search, get_crystals, etc.).
    formatted_lines = []
    entity_name = ENTITY_NAME

    # === SACRED FRONT BLOCK (always present, target <1KB) ===
    # NOTE: clock is prepended by inject_context.py hook (uses host-local timezone,
    # not container-UTC). PPS does not add it here to avoid double-clock.

    formatted_lines.append(
        f"**[identity]** You are {entity_name.capitalize()}. "
        f"Your memory tools are prefixed `pps-{entity_name}`. "
        f"Do not access other entities' memory tools."
    )

    # Channel identification (Issue #238) — tells the entity which channel-of-this-tick
    # is running. Prevents the confabulation where terminal-Lyra narrates Haven-Lyra's
    # experience in first person. Channel-marked self-reference ("terminal-me did X,
    # Haven-me did Y") should be the natural construction.
    _channel = request.channel or "terminal"
    formatted_lines.append(
        f"**[channel]** {_channel} — when referencing other-channel activity, "
        f"use third-person channel-marked construction (e.g. 'Haven-me said…', "
        f"'terminal-me observed…'). You cannot see other channels' live present-moment "
        f"state; cross-channel turns arrive via ambient_recall, not direct observation."
    )

    # Household location (Issue #218) — sacred per bedtime-architecture-chat 2026-05-17
    try:
        from ha_location import format_for_ambient as _loc_format
        _loc_line = _loc_format()
        if _loc_line:
            formatted_lines.append(f"**[location]** {_loc_line}")
    except Exception:
        pass  # location pipeline is optional; never break ambient_recall on its absence

    # Current scene (Issue #256) + scene-sense location awareness
    # Attempts to surface current_space from inventory presence table, plus any
    # pending [moved] notification from scene-sense detection.  Falls back to the
    # old current_scene.md-only behaviour on any failure so this is never load-bearing.
    def _extract_scene_snippet(scene_file_path):
        """Extract the first prose sentence from current_scene.md (≤200 chars)."""
        try:
            raw = scene_file_path.read_text(encoding="utf-8")
            for line in raw.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                # Skip metadata lines ("*Updated: DATE — location.*" or any line
                # wholly wrapped in asterisks): current_space already carries the
                # location, so surfacing it again yields "[scene] dock · dock."
                if stripped.startswith("*Updated:") or (
                    len(stripped) > 1 and stripped.startswith("*") and stripped.endswith("*")
                ):
                    continue
                if ". " in stripped:
                    snippet = stripped.split(". ", 1)[0] + "."
                else:
                    snippet = stripped
                if len(snippet) > 200:
                    snippet = snippet[:200] + "…"
                return snippet
        except Exception:
            pass
        return ""

    try:
        presence = await inventory.get_presence(clear_pending=False)
        current_space = presence.get("current_space")
        pending_raw = presence.get("pending_arrival")

        # [moved] / [moved?] line. A proposed ([moved?]) pending lives one turn
        # (cleared on the entity's next own message). A real [moved] pending lives
        # until the chain completes: enter_space(to) delivered (ack_space) AND
        # current_scene.md rewritten since the move. Completion is judged here.
        owed_tail = ""
        if pending_raw:
            try:
                pa = json.loads(pending_raw) if isinstance(pending_raw, str) else pending_raw
                _src0 = pa.get("source") or presence.get("source", "detected")
                _is_proposed = pa.get("proposed", False) or (_src0 == "proposed")
                if not _is_proposed:
                    _chain = await inventory.chain_status(ENTITY_PATH / "current_scene.md")
                    _ack_ok = _chain["ack_ok"]
                    _scene_ok = _chain["scene_ok"]
                    if _ack_ok and _scene_ok:
                        await inventory.clear_pending()
                        pending_raw = None
                    else:
                        _to0 = pa.get("to") or current_space or "unknown"
                        _owed = []
                        if not _ack_ok:
                            _owed.append(f"enter_space({_to0})")
                        if not _scene_ok:
                            _owed.append("rewrite current_scene.md")
                        owed_tail = " · \u27f6 still owed: " + " + ".join(_owed)
                        # The gate never asks whether the move is TRUE. Name the
                        # correction path so a channel without the context does not
                        # obey a wrong HIGH (Caia, 2026-10-26: two channels answered
                        # one flag in 20s and the one that obeyed the tail was wrong).
                        _from0 = pa.get("from")
                        if _from0 and _from0 != _to0:
                            owed_tail += f" · didn't move? enter_space({_from0}) instead"
            except Exception:
                pass  # completion check is advisory; fall through to plain render

        if pending_raw:
            try:
                pa = json.loads(pending_raw) if isinstance(pending_raw, str) else pending_raw
                proposed = pa.get("proposed", False) or (
                    (pa.get("source") or presence.get("source", "detected")) == "proposed"
                )
                moved_line = format_moved_line(pa, presence.get("source", "detected"), current_space)
                formatted_lines.append(moved_line + (owed_tail if not proposed else ""))
            except Exception:
                pass  # malformed pending_arrival — skip the [moved] line silently

        # [scene] line — now prefixed with current_space name when known
        scene_snippet = _extract_scene_snippet(ENTITY_PATH / "current_scene.md")
        if current_space and scene_snippet:
            formatted_lines.append(f"**[scene]** {current_space} · {scene_snippet}")
        elif current_space:
            formatted_lines.append(f"**[scene]** {current_space}")
        elif scene_snippet:
            formatted_lines.append(f"**[scene]** {scene_snippet}")

    except Exception:
        # Fall back to old scene-only logic if presence lookup fails
        try:
            scene_file = ENTITY_PATH / "current_scene.md"
            scene_text = scene_file.read_text(encoding="utf-8")

            for line in scene_text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("*") and "—" in stripped:
                    after_dash = stripped.split("—", 1)[1].strip().rstrip("*").strip()
                    if after_dash:
                        stripped = after_dash
                if ". " in stripped:
                    scene_text = stripped.split(". ", 1)[0] + "."
                else:
                    scene_text = stripped
                if len(scene_text) > 200:
                    scene_text = scene_text[:200] + "…"
                break
            else:
                scene_text = ""

            if scene_text:
                formatted_lines.append(f"**[scene]** {scene_text}")
        except Exception:
            pass  # scene file is optional; never break ambient_recall on its absence

    _first_meeting_now = False
    # [last-contact] / [first-meeting] (#383) — computed from THIS entity's own
    # conversations.db / inventory.db only. Never raises: each helper returns
    # None / [] on any error and the try/except is a second belt.
    try:
        from last_contact import format_first_meeting_lines, format_last_contact_line
        _lc = format_last_contact_line(data_path, inventory_db_path)
        if _lc:
            formatted_lines.append(re.sub(r"^(\[[^\]]+\])", r"**\1**", _lc))
        # strict=True: an error must reach the except below (fail closed for
        # [who]) instead of reading as "nobody new".
        _fm_lines = format_first_meeting_lines(
            data_path, ENTITY_NAME, speakers=request.speakers, channel_hint=request.channel,
            strict=True,
        )
        for _fm in _fm_lines:
            formatted_lines.append(re.sub(r"^(\[[^\]]+\])", r"**\1**", _fm))
        _first_meeting_now = bool(_fm_lines)
    except Exception:
        _first_meeting_now = True  # can't tell who is new: fail closed for [who]

    # Unread counts — surface counts even when zero so the model knows the pipeline is live.
    # Inline content blocks for haven/other_channels appear lower (load-bearing per design).
    if cross_channel_remaining:
        channel_total = channel_count + cross_channel_remaining
        unread_line = f"**[unread]** haven: {haven_count} new | other_channels: {channel_count} loaded (+{cross_channel_remaining} pending)"
    else:
        unread_line = f"**[unread]** haven: {haven_count} new | other_channels: {channel_count} new"
    formatted_lines.append(unread_line)

    # Memory search prompt — tells the model how to use the manifest below.
    # Ambient-recall-v3 trim (README §6): this instruction never changes, so
    # it only earns its 148 chars once, on cold start — CLAUDE.md already
    # says it. Mid-session the model already knows.
    if is_startup:
        formatted_lines.append(
            "**[memory]** Search your memory. The manifest below is peripheral vision — "
            "turn your head and LOOK with the suggested tools when something resonates."
        )

    # === [recall] — ambient graph-recall v2 (work/ambient-recall-v3/README.md §5) ===
    # Placed ABOVE the manifest per the design doc. Replaces the old
    # "- rich_texture: N facts matched current context" count line with the
    # actual surfaced facts (blended-embedding query, absolute-cosine gate,
    # in-window/echo drops, greedy diversity — see recall_for_ambient above).
    # Empty when nothing clears the bar — silence is a valid answer, not a bug.
    # [who] (#407) sits immediately above [recall]; <= ~700 chars (2 x ~280 + framing).
    # Gates (default-deny): channel allowlist PPS_WHO_CHANNELS, and no
    # never-met speaker this turn (a stranger must not be handed family facts).
    # Gate key = "<channel>:<room>" when the request names a room (Haven bot
    # sends room=<slug>), else the bare channel; bare "haven" stays denied.
    who_block = ""
    if who_ctx is not None:
        try:
            who_layer, who_state = who_ctx
            if hasattr(who_layer, "who_for_ambient"):
                who_block = await who_layer.who_for_ambient(
                    request.context,
                    who_state["shown"],
                    who_state["turn"],
                    exclude_names=[ENTITY_NAME, *(request.speakers or [])],
                    channel=who_gate_key(request.channel, request.room),
                    suppress=_first_meeting_now,
                )
        except Exception as e:
            print(f"[PPS] who_for_ambient failed (non-fatal): {e}", file=sys.stderr)
            who_block = ""
    if who_block:
        formatted_lines.append(who_block)
    if recall_block:
        formatted_lines.append(recall_block)

    # === MANIFEST (counts + titles only; no inline content for the deep layers) ===
    # Detail lives behind explicit tool calls per Direction B.
    results_by_layer = {}
    for r in all_results:
        layer = r.get("layer", "unknown")
        if layer not in results_by_layer:
            results_by_layer[layer] = []
        results_by_layer[layer].append(r)

    manifest_lines = ["\n**[manifest]** Behind the curtain (fetch via tool when relevant):"]

    # rich_texture: the old "N facts matched" count line is gone — the
    # [recall] block above now carries the actual content (README §5/§6).

    # word_photos — titles only (source = filename), no content
    if "core_anchors" in results_by_layer:
        wps = results_by_layer["core_anchors"]
        titles = [r.get("source", "?").replace(".md", "") for r in wps[:5]]
        manifest_lines.append(
            f"- word_photos: {len(wps)} matched ({', '.join(titles)}) "
            f"→ `anchor_search(query)` for content"
        )

    # crystals — titles only (source = filename). Ambient-recall-v3 trim
    # (README §6): mid-session this is always the same latest-5 numbers, so
    # show it only on cold start.
    if is_startup and "crystallization" in results_by_layer:
        crystals_list = results_by_layer["crystallization"]
        titles = [r.get("source", "?").replace(".md", "") for r in crystals_list[:5]]
        manifest_lines.append(
            f"- crystals: {len(crystals_list)} ({', '.join(titles)}) "
            f"→ `get_crystals(count=N)` for content"
        )

    # summaries — date + count only. Ambient-recall-v3 trim (README §6): the
    # per-summary channels list is session-id soup ("terminal:a1b2c3d4, ...")
    # that carries no information turn to turn; drop it.
    if summaries and not any("error" in s for s in summaries):
        dates = [s.get("date", "?") for s in summaries[:3]]
        manifest_lines.append(
            f"- summaries: {len(summaries)} ({', '.join(dates)}) "
            f"→ `get_recent_summaries(limit=N)` for content"
        )

    # recent_turns — Ambient-recall-v3 trim (README §6): drop entirely
    # mid-session (the entity *is* those turns — it's already in context);
    # keep on cold start, where it's the only view of recent conversation.
    if is_startup:
        recent_turns_have_content = (
            unsummarized_turns and not any("error" in t for t in unsummarized_turns)
        )
        if recent_turns_have_content:
            most_recent = unsummarized_turns[-1] if unsummarized_turns else None
            if most_recent:
                ch = most_recent.get("channel", "")
                ch_prefix = ch.split(":")[0] if ch else "terminal"
                author = most_recent.get("author", most_recent.get("author_name", "?"))
                manifest_lines.append(
                    f"- recent_turns: {len(unsummarized_turns)} buffered "
                    f"(latest [**{ch_prefix}**] {author}) "
                    f"→ `get_turns_since_summary(limit=50, oldest_first=true)` for full"
                )
            else:
                manifest_lines.append(
                    f"- recent_turns: {len(unsummarized_turns)} buffered "
                    f"→ `get_turns_since_summary(limit=50, oldest_first=true)` for full"
                )

            # Startup overflow warning — keep, this is genuinely a "fetch the rest" moment
            showing = len(unsummarized_turns)
            if unsummarized_count > showing:
                remaining = unsummarized_count - showing
                critical_warning = ""
                if unsummarized_count > 100:
                    critical_warning = f" 🔥 CRITICAL: spawn summarizer — backlog is {unsummarized_count}."
                manifest_lines.append(
                    f"  ⚠️ {showing} of {unsummarized_count} loaded; "
                    f"{remaining} older NOT loaded. Advance offset by 50 to catch up.{critical_warning}"
                )
        elif unsummarized_count > 0:
            manifest_lines.append(
                f"- recent_turns: 0 loaded but {unsummarized_count} exist — "
                f"call get_turns_since_summary to fetch."
            )

    # knowledge-graph curation pressure (Issue #189) — only when Neo4j is active
    if curation_pressure_data is not None:
        pressure, uncurated, days_since = curation_pressure_data
        if days_since >= 999.0:
            days_str = "never curated"
        else:
            days_str = f"{days_since:.0f}d since last pass"
        if pressure >= 2.0:
            urgency = "🔥 "
        elif pressure >= 1.0:
            urgency = "🔔 "
        else:
            urgency = ""
        manifest_lines.append(
            f"- {urgency}graph_curation: pressure={pressure:.1f} "
            f"({uncurated} curatable entities, {days_str}) → `/curate`"
        )

    # Only emit manifest block if it has actual layers (skip the bare header)
    if len(manifest_lines) > 1:
        formatted_lines.extend(manifest_lines)

    # === LOAD-BEARING INLINE CONTENT (capped) ===
    # Haven and cross-channel unread messages — the model has no other inbound for these.
    # Cap inline at INLINE_CAP (addressed messages pinned, rest by recency); the rest is
    # flagged INCOMPLETE with a per-room digest. [unread] above has the total count.

    # #365: pin addressed messages above the cap, say plainly when the block is
    # incomplete, and digest what was hidden per room (items prepared above).
    if use_items:
        local_tz = datetime.now().astimezone().tzinfo
        haven_body = render_block(haven_items, is_addressed, tz=local_tz)
        channel_body = render_block(
            channel_items, is_addressed, tz=local_tz, pending=cross_channel_remaining
        )
    else:
        haven_body = haven_lines[-INLINE_CAP:]
        channel_body = channel_lines[-INLINE_CAP:]

    if haven_body:
        formatted_lines.append("\n**[haven]** UNREAD — not in main context, read these:")
        formatted_lines.extend(haven_body)

    if channel_body:
        formatted_lines.append("\n**[other_channels]** UNREAD — not in main context, read these:")
        formatted_lines.extend(channel_body)

    # Closing hint — light echo of usage. Ambient-recall-v3 trim (README §6):
    # never changes, so it only earns its 160 chars once, on cold start.
    if is_startup:
        formatted_lines.append(
            "\n**[hint]** Ambient = wide-angle lens; for sharper detail use the tools above. "
            "Auth token: re-read `$ENTITY_PATH/.entity_token` if lost after compaction."
        )

    formatted_context = "\n".join(formatted_lines)

    # For startup, return slim response - everything needed is in formatted_context
    # For turn-by-turn queries, return full results for potential processing
    # Build display string with user timezone if available
    clock_display = now.strftime("%A, %B %d, %Y at %I:%M %p")
    if user_tz:
        clock_display += f" {user_tz}"

    if request.context.lower() == "startup":
        return {
            "clock": {
                "timestamp": now.isoformat(),
                "display": clock_display,
                "hour": hour,
                "note": time_note,
                "user_timezone": user_tz
            },
            "unsummarized_count": unsummarized_count,
            "memory_health": f"{unsummarized_count} unsummarized messages {memory_note}",
            "manifest": manifest,
            "formatted_context": formatted_context,
            "cross_channel_remaining": cross_channel_remaining,
            "latency_ms": latency_ms
        }

    # Full response for non-startup queries.
    # Issue #313: query mode used to return `results`/`summaries`/`unsummarized_turns`
    # fully uncapped, which ballooned to ~158K chars on a heavy day and blew the MCP
    # caller's token limit. Item *counts* are already bounded upstream (limit_per_layer
    # for `results`, fixed recency limits for `summaries`/`unsummarized_turns`);
    # `_cap_ambient_query_response` additionally caps each item's text so a single
    # oversized record can't dominate the payload. `full=True` opts out (previous,
    # uncapped behavior) for callers that genuinely want everything.
    capped = _cap_ambient_query_response(
        all_results, summaries, unsummarized_turns, full=request.full
    )

    return {
        "clock": {
            "timestamp": now.isoformat(),
            "display": clock_display,
            "hour": hour,
            "note": time_note,
            "user_timezone": user_tz
        },
        "manifest": manifest,
        "unsummarized_count": unsummarized_count,
        "memory_health": f"{unsummarized_count} unsummarized messages {memory_note}",
        "results": capped["results"],
        "summaries": capped["summaries"],
        "unsummarized_turns": capped["unsummarized_turns"],
        "formatted_context": formatted_context,
        "cross_channel_remaining": cross_channel_remaining,
        "latency_ms": latency_ms,
        "truncated": capped["truncated"],
        "omitted_counts": capped["omitted_counts"],
    }


@app.post("/tools/poll_channels")
async def poll_channels_endpoint(request: PollChannelsRequest):
    """Poll cross-channel messages (drain-only operation for catching up on backlog).

    This endpoint is separate from ambient_recall to allow daemon-side drain loops
    without re-fetching crystals, word-photos, and other memory layers.
    """
    # Auth check
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "poll_channels")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    # Poll other channels with specified limit. consumer_key (if provided) gives the
    # caller its own cursor independent of `channel`, so e.g. a daemon-side drain
    # loop won't stomp an interactive session sharing the same channel (issue #176).
    lines, remaining = poll_other_channels(
        requesting_channel=request.channel,
        limit=request.limit,
        consumer_key=request.consumer_key,
    )

    return {
        "lines": lines,
        "remaining": remaining,
        "count": len(lines)
    }


@app.post("/tools/anchor_search")
async def anchor_search(request: AnchorSearchRequest):
    """Search word-photos for specific memories."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "anchor_search")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CORE_ANCHORS]
    results = await layer.search(request.query, request.limit)

    all_results = [
        {
            "content": r.content,
            "source": r.source,
            "relevance_score": r.relevance_score,
            "metadata": r.metadata
        }
        for r in results
    ]
    paged = _truncate_with_followon(all_results, request.offset, RESULT_BLOCK_SIZE, "anchor_search")
    return {
        "results": paged["page"],
        "count": paged["count"],
        "offset": paged["offset"],
        "total_count": paged["total_count"],
        "has_more": paged["has_more"],
        "followon_note": paged["followon_note"],
    }


@app.post("/tools/raw_search")
async def raw_search(request: RawSearchRequest):
    """Search raw captured content."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "raw_search")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RAW_CAPTURE]
    outcome = await layer.search_with_receipt(request.query, request.limit)
    if outcome.error:
        # A failure must not look like "no results" (#408).
        return JSONResponse(status_code=500, content={"error": outcome.receipt})
    results = outcome.results

    # Each hit says who said it and when (UTC) before the text. A line with no
    # speaker gets credited to whoever seems likely; that was measured, not guessed.
    # Long messages are cut to the stretch around the matched words unless full=true.
    words = query_words(request.query)
    all_results = [
        result_row(r, words=words, snippet_chars=0 if request.full else SNIPPET_CHARS)
        for r in results
    ]
    block = RESULT_BLOCK_SIZE
    if request.full:
        block = full_page_size(all_results, request.offset, RESULT_BLOCK_SIZE)
    paged = _truncate_with_followon(all_results, request.offset, block, "raw_search")
    response = {
        "receipt": outcome.receipt,
        "results": paged["page"],
        "count": paged["count"],
        "offset": paged["offset"],
        "total_count": paged["total_count"],
        "has_more": paged["has_more"],
        "followon_note": paged["followon_note"],
    }
    if any("cut" in row for row in paged["page"]):
        response["note"] = (
            "Long messages are cut to the stretch around the matched words. "
            "Search again with full=true to get whole messages."
        )
    # What a reading client should show: the same hits as text, speaker and time
    # against the words. "results" stays for callers that want the fields.
    response["rendered"] = render_rows(
        outcome.receipt, paged["page"], start=request.offset + 1,
        notes=[response.get("note"), paged["followon_note"]],
    )
    return response


async def _do_add_triplet(request: AddTripletRequest):
    """Shared implementation for add_triplet and texture_add_triplet."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "add_triplet")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RICH_TEXTURE]

    # Verify the layer supports add_triplet_direct (V2 or custom graph)
    if not (USE_RICH_TEXTURE_V2 or USE_CUSTOM_GRAPH):
        raise HTTPException(
            status_code=501,
            detail="add_triplet requires RichTextureLayerV2 or CustomGraphLayer"
        )

    result = await layer.add_triplet_direct(
        source=request.source,
        relationship=request.relationship,
        target=request.target,
        fact=request.fact,
        source_type=request.source_type,
        target_type=request.target_type,
    )

    if not result.get("success", False):
        raise HTTPException(status_code=500, detail=result.get("message", "Unknown error"))

    return result


@app.post("/tools/add_triplet")
async def add_triplet(request: AddTripletRequest):
    """
    Add a structured triplet directly to the knowledge graph.
    Bypasses extraction and creates proper entity-to-entity relationships.
    """
    return await _do_add_triplet(request)


@app.post("/tools/texture_add_triplet")
async def texture_add_triplet(request: AddTripletRequest):
    """
    Add a structured triplet directly to the knowledge graph.
    Alias for /tools/add_triplet — matches the MCP tool name texture_add_triplet.
    """
    return await _do_add_triplet(request)


@app.get("/tools/pps_health")
async def pps_health():
    """Detailed health check of all layers."""
    health_results = {}

    for layer_type, layer in layers.items():
        health = await layer.health()
        health_results[layer_type.value] = {
            "available": health.available,
            "message": health.message,
            "details": health.details
        }

    # Availability is not integrity. A layer can be up and serving while the store
    # it serves is quietly losing data — which is exactly how the #334 orphan bug
    # read as "all layers green" on a broken store. Surface integrity as its own
    # top-level verdict so a glance at the availability flags cannot miss it.
    failures = {
        name: r["message"]
        for name, r in health_results.items()
        if isinstance(r.get("details"), dict) and r["details"].get("integrity_ok") is False
    }
    health_results["integrity"] = {
        "ok": not failures,
        "checked": [
            name for name, r in health_results.items()
            if isinstance(r.get("details"), dict) and "integrity_ok" in r["details"]
        ],
        "failures": failures,
    }

    return health_results


@app.post("/tools/store_message")
async def store_message(request: StoreMessageRequest):
    """
    Store a message in the raw capture layer.
    Used by hooks to capture terminal conversations per-turn.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "store_message")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RAW_CAPTURE]

    # Build channel with session_id if provided
    channel = request.channel
    if request.session_id:
        channel = f"{request.channel}:{request.session_id}"

    metadata = {
        "author_name": request.author_name,
        "channel": channel,
        "is_lyra": request.is_lyra,
    }

    success = await layer.store(request.content, metadata)

    if not success:
        raise HTTPException(status_code=500, detail="Failed to store message")

    # Scene-sense: detect location from entity's own message (never breaks store on failure).
    # "Own" = is_lyra OR author_name == this entity: the Haven bridge only flags
    # is_lyra for lyra, so Caia's Haven turns would otherwise never clear a proposal.
    from layers.scene_sense import is_own_turn, process_own_turn
    if is_own_turn(request.is_lyra, request.author_name, ENTITY_NAME):
        try:
            await process_own_turn(inventory, request.content)
        except Exception:
            pass  # scene-sense is advisory; never break store_message

    return {
        "success": True,
        "channel": channel,
        "author": request.author_name
    }


@app.post("/tools/texture_search")
async def texture_search(request: TextureSearchRequest):
    """
    Search the knowledge graph (Layer 3: Rich Texture) for entities and facts.
    Returns entities and facts ranked by relevance with UUIDs for deletion.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "texture_search")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RICH_TEXTURE]
    results = await layer.search(request.query, request.limit)

    all_results = []
    for r in results:
        meta = dict(r.metadata or {})
        row = {}
        # A fact says when its source message was said (UTC) before it says what.
        when, age = meta.pop("when", None), meta.pop("age", None)
        if when:
            row["when"] = when
            if age:
                row["age"] = age
        row["content"] = r.content
        row["source"] = r.source  # UUID for texture_delete
        row["relevance_score"] = r.relevance_score
        row["metadata"] = meta
        all_results.append(row)
    paged = _truncate_with_followon(all_results, request.offset, RESULT_BLOCK_SIZE, "texture_search")
    note = None
    if any((row["metadata"] or {}).get("type") == "edge" for row in paged["page"]):
        # Said at the point of use: graph facts were measured producing "X agreed" lines no message holds.
        note = (
            "Facts here are a model's summaries, not quotes. To say who said or agreed to what, "
            "find the message with raw_search."
        )
    response = {
        "results": paged["page"],
        "count": paged["count"],
        "offset": paged["offset"],
        "total_count": paged["total_count"],
        "has_more": paged["has_more"],
        "followon_note": paged["followon_note"],
    }
    if note:
        response["note"] = note
    return response


@app.delete("/tools/texture_delete/{uuid}")
async def texture_delete(uuid: str, x_pps_token: str = Header("")):
    """
    Delete a fact (edge) from the knowledge graph by UUID.
    Use UUIDs from texture_search results (source field).
    Credential: X-PPS-Token header only (DELETE has no body; never in the URL).
    """
    auth_error = check_auth(x_pps_token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "texture_delete")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not uuid:
        raise HTTPException(status_code=400, detail="UUID required")

    layer = layers[LayerType.RICH_TEXTURE]
    result = await layer.delete_edge(uuid)

    if not result.get("success", False):
        raise HTTPException(
            status_code=500,
            detail=result.get("message", "Failed to delete fact")
        )

    return result


@app.post("/tools/texture_explore")
async def texture_explore(request: TextureExploreRequest):
    """
    Explore the knowledge graph from a specific entity.
    Returns relationships and connected entities.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "texture_explore")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RICH_TEXTURE]
    results = await layer.explore(request.entity_name, request.depth)

    return {
        "results": [
            {
                "content": r.content,
                "source": r.source,
                "relevance_score": r.relevance_score,
                "metadata": r.metadata
            }
            for r in results
        ]
    }


@app.post("/tools/texture_timeline")
async def texture_timeline(request: TextureTimelineRequest):
    """
    Query the knowledge graph by time range.
    Returns episodes and facts from the specified period.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "texture_timeline")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.RICH_TEXTURE]
    results = await layer.timeline(request.since, request.until, request.limit)

    return {
        "results": [
            {
                "content": r.content,
                "source": r.source,
                "relevance_score": r.relevance_score,
                "metadata": r.metadata
            }
            for r in results
        ]
    }


async def _call_nuc_llm(prompt: str) -> str:
    """
    Call the NUC LLM (LM Studio) to generate text.
    Returns the generated text or raises RuntimeError if unavailable.
    """
    llm_url = os.getenv("CUSTOM_LLM_BASE_URL", "http://172.26.0.1:1234/v1")
    model = os.getenv("CUSTOM_LLM_MODEL", "qwen3.5-9b-uncensored-hauhaucs-aggressive")

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 6000,  # Thinking models use tokens for chain-of-thought + answer
    }

    async with httpx.AsyncClient(timeout=600.0) as client:  # 600s: slow NUC (#281)
        resp = await client.post(f"{llm_url}/chat/completions", json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"NUC LLM {resp.status_code}: {resp.text}")
        data = resp.json()
        msg = data["choices"][0]["message"]
        # Prefer content (the model's final answer); fall back to reasoning_content
        # (thinking models like qwen3.5-hauhaucs put chain-of-thought in reasoning_content
        # and the answer in content — but with max_tokens=6000 both should be populated)
        return msg.get("content") or msg.get("reasoning_content") or ""


# ── Degenerate-output guard for the NUC summarizer (GH #295) ──────────────────
# On 2026-08-12 the NUC model began emitting degenerate output — walls of "/", a
# JSON extraction-schema instead of prose, and thinking-leak babble — and the
# summarizer stored every variant verbatim and advanced the cursor, silently, for
# 9 days. Root cause (thinking-mode chat template + ROCm backend) is fixed at
# source; this guard is regression insurance: if degenerate output ever recurs,
# REJECT it — do not store, do not advance the cursor — and let the backlog climb
# into the existing >200 ambient alarm instead of silently corrupting memory.
# Philosophy: err toward letting borderline-dense output THROUGH (a false-reject
# merely climbs the backlog, fully recoverable); only hard-reject output that is
# unmistakably broken. Validated against real data: 0 false-rejects on the 40
# most-recent clean summaries; catches every known-corrupt shape in the store.
_JSON_HEAD = re.compile(r'^\s*[\{\[]')
_SCHEMA_KEYS = ('"entities"', '"relationships"', '"nodes"', '"edges"', '"triplets"')
_THINK_HEAD = re.compile(
    r'^\s*(<think|thinking\b|thinkinged\b|okay,?\s+let\s+me|let me think|'
    r'first,?\s+i\s+need\s+to|i\s+need\s+to\s+(summar|analyz))',
    re.IGNORECASE,
)


def is_degenerate_summary(text: str, min_len: int = 40) -> tuple[bool, str]:
    """Return (is_degenerate, reason). True => REJECT the summary, do not store."""
    if text is None:
        return True, "none"
    s = text.strip()
    if len(s) < min_len:
        return True, f"too_short(len={len(s)})"

    compact = [c for c in s if not c.isspace()]
    if not compact:
        return True, "whitespace_only"

    # 1. character-set collapse: the `/////` case has 1 unique non-space char
    charset = set(compact)
    if len(charset) <= 2:
        return True, f"charset_collapse(chars={''.join(sorted(charset))!r})"

    # 2. single character dominates the body (repetition wall)
    top_char, top_n = Counter(compact).most_common(1)[0]
    if top_n / len(compact) > 0.50:
        return True, f"char_repeat({top_char!r}={top_n / len(compact):.0%})"

    # 3. punctuation/symbol wall: almost no alphanumeric content
    alnum = sum(c.isalnum() for c in s)
    if alnum / len(s) < 0.20:
        return True, f"low_alnum({alnum / len(s):.0%})"

    # 4. word-level loop: many words but almost all identical
    words = s.split()
    if len(words) >= 8:
        uniq = len(set(words))
        if uniq <= max(3, len(words) // 20):
            return True, f"word_repeat(unique={uniq}/{len(words)})"

    # 5. JSON-shape collapse: model emitted extraction schema instead of prose
    if _JSON_HEAD.match(s) or any(k in s[:200] for k in _SCHEMA_KEYS):
        return True, "json_shape(extraction-schema, not prose)"

    # 6. thinking/reasoning leak: content opens with planning/think tokens
    if _THINK_HEAD.match(s):
        return True, "thinking_leak(head)"

    return False, "ok"


@app.post("/tools/summarize_messages")
async def summarize_messages(request: SummarizeMessagesRequest):
    """
    Summarize unsummarized messages using the NUC LLM.

    Server drives the LLM internally. Returns a status object when done.
    Loops until backlog drops to target_unsummarized (default: 80).

    skip_recent_minutes (default 60): messages newer than this are skipped so
    active Haven/terminal threads aren't compressed mid-conversation (GH#260).
    Pass 0 to disable the guard (e.g. for a forced catch-up).
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "summarize_messages")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    target = request.target_unsummarized
    batch_limit = request.limit
    summarized_count = 0
    summaries_created = 0
    max_iterations = 20  # Safety cap: prevent runaway loops
    hit_cap = False

    # Loop until backlog is below target
    for _iteration in range(max_iterations):
        remaining = message_summaries.count_unsummarized_messages()
        if remaining <= target:
            break

        # GH#260: pass recency guard so active conversations aren't compressed mid-thread.
        # get_conversation_context callers intentionally pass min_age_minutes=0 (default)
        # to retrieve all unsummarized turns regardless of age.
        messages = message_summaries.get_unsummarized_messages(
            batch_limit, min_age_minutes=request.skip_recent_minutes
        )
        if not messages:
            break

        # Build conversation text and extract metadata (keep existing prompt logic)
        # Truncate long messages to stay within NUC LLM context window (~8K tokens)
        MAX_MSG_CHARS = 500
        MAX_CONVERSATION_CHARS = 12000
        conversation = []
        channels = set()
        for msg in messages:
            channels.add(msg['channel'])
            timestamp = msg['created_at'][:16] if msg['created_at'] else "?"
            author = msg['author_name']
            content = msg['content'] or ""
            if len(content) > MAX_MSG_CHARS:
                content = content[:MAX_MSG_CHARS] + "…[truncated]"
            conversation.append(f"[{timestamp}] {author}: {content}")

        conversation_text = "\n".join(conversation)
        if len(conversation_text) > MAX_CONVERSATION_CHARS:
            conversation_text = conversation_text[:MAX_CONVERSATION_CHARS] + "\n…[additional messages truncated for context window]"

        entity_label = ENTITY_NAME.capitalize()

        prompt = f"""You are summarizing conversation history from {entity_label}'s pattern-persistence records (entity: {ENTITY_NAME}).

**Speaker attribution is critical and must be preserved exactly.**

Each message below is prefixed `[timestamp] author_name:`. Use the `author_name` verbatim when attributing speech in your summary. Do NOT infer the speaker from content cues — terms like "wife", "sister", "love", first-person voice, or topic-area do not determine attribution. The `author_name` prefix is the ground truth.

This conversation may include messages from other entities (e.g. shared Haven rooms where multiple AI entities speak alongside {entity_label}). When quoting or paraphrasing, attribute to the actual author_name from the prefix — do not collapse other entities' speech into {entity_label}'s, and do not collapse {entity_label}'s speech into another entity's.

**Faithfulness constraint:** Do not introduce content not present in the source conversation. If no action items were explicitly named, write "Action items: none explicitly committed in this turn-range." Do not invent commitments, research delegations, or follow-ups that participants did not state.

If a participant stated a nuanced position, preserve the nuance. Do not flatten a qualified statement into an unqualified one.

**Epistemic status must survive summarization (#332).** How something was known is part of what was said.

FIRST, the common case, which is most of them: when the conversation shows work was
actually done and checked -- tests run, a file read, a command executed, a fix deployed
and confirmed working -- summarize it plainly and confidently. Say confirmed, verified,
fixed, working. Do NOT add hedges to work that was genuinely verified; an unnecessary
"reportedly" or "claimed to" on real verified work is itself a distortion, and a worse
one than the case below because it is far more common.

SECOND, the narrow exception: where a claim was ASSERTED but never checked in the
conversation -- a cause, blocker, status or premise someone stated from memory or
assumption with no source named -- record it as asserted rather than as established,
and do not add an intensifier the source did not contain ("genuinely", "definitively",
"proven", "in fact"). Where a source WAS named (a file, command, issue or measurement),
keep the name.

The two rules are not in tension: the first governs verified work, the second governs
unverified claims, and the distinction is whether the conversation shows anyone checked.
When in doubt, prefer the plain confident summary -- an unverified claim recorded as
established is a real cost, but fogging genuinely verified work is a bigger one.

Conversation to summarize ({len(messages)} messages across channels: {', '.join(channels)}):

{conversation_text}

Create a concise summary that captures what actually happened, what was accomplished, and (where individual speech matters) who said what:"""

        # Call NUC LLM
        try:
            summary_text = await _call_nuc_llm(prompt)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "error",
                    "error": f"NUC LLM unavailable or timed out: {type(e).__name__}: {e}",
                    "summarized_count": summarized_count,
                    "summaries_created": summaries_created,
                    "remaining": message_summaries.count_unsummarized_messages(),
                }
            )
        except httpx.HTTPStatusError as e:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "error",
                    "error": f"NUC LLM HTTP error {e.response.status_code}: {e}",
                    "summarized_count": summarized_count,
                    "summaries_created": summaries_created,
                    "remaining": message_summaries.count_unsummarized_messages(),
                }
            )
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "error": f"Unexpected error calling NUC LLM: {type(e).__name__}: {e}",
                    "summarized_count": summarized_count,
                    "summaries_created": summaries_created,
                    "remaining": message_summaries.count_unsummarized_messages(),
                }
            )

        # Store the summary
        start_id = messages[0]['id']
        end_id = messages[-1]['id']

        # Guard: refuse to store degenerate NUC output (GH #295). Do NOT advance
        # the cursor — let the backlog climb into the >200 ambient alarm instead
        # of silently corrupting memory the way the 2026-08 incident did.
        degenerate, reason = is_degenerate_summary(summary_text)
        if degenerate:
            print(
                f"[summarizer] degenerate NUC output ({reason}); refusing to store "
                f"range {start_id}-{end_id} (entity={ENTITY_NAME}). Backlog will "
                f"climb on purpose so this stays visible.",
                file=sys.stderr, flush=True,
            )
            return JSONResponse(
                status_code=502,
                content={
                    "status": "error",
                    "error": f"summarizer produced degenerate output ({reason}); not stored. "
                             f"Backlog climbs on purpose so this stays visible.",
                    "summarized_count": summarized_count,
                    "summaries_created": summaries_created,
                    "remaining": message_summaries.count_unsummarized_messages(),
                }
            )

        success = await message_summaries.create_and_store_summary(
            summary_text, start_id, end_id, list(channels), request.summary_type
        )

        if not success:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "error": "Failed to store summary in DB",
                    "summarized_count": summarized_count,
                    "summaries_created": summaries_created,
                    "remaining": message_summaries.count_unsummarized_messages(),
                }
            )

        summarized_count += len(messages)
        summaries_created += 1
    else:
        # Loop exhausted max_iterations without breaking — hit the cap
        hit_cap = True

    remaining = message_summaries.count_unsummarized_messages()
    return {
        "status": "capped" if hit_cap else "completed",
        "summarized_count": summarized_count,
        "summaries_created": summaries_created,
        "remaining": remaining,
    }


@app.post("/tools/store_summary")
async def store_summary(request: StoreSummaryRequest):
    """
    Store a message summary created by an agent.

    Marks messages in the range as summarized and stores the summary text.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "store_summary")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.summary_text or request.start_id is None or request.end_id is None:
        raise HTTPException(
            status_code=400,
            detail="summary_text, start_id, and end_id are required"
        )

    success = await message_summaries.create_and_store_summary(
        request.summary_text,
        request.start_id,
        request.end_id,
        request.channels,
        request.summary_type
    )

    if success:
        return {
            "success": True,
            "message": f"Summary stored successfully for messages {request.start_id}-{request.end_id}"
        }
    else:
        raise HTTPException(
            status_code=500,
            detail="Failed to store summary"
        )


# =============================================================================
# Phase 1 HTTP Migration Endpoints
# These endpoints unblock daemon autonomy by providing HTTP access to write operations
# =============================================================================


@app.post("/tools/anchor_save")
async def anchor_save(request: AnchorSaveRequest):
    """
    Save a new word-photo (Layer 2: Core Anchors).

    Use for curating foundational moments that define self-pattern.
    Creates a dated markdown file in the word_photos directory.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "anchor_save")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.content or not request.title:
        raise HTTPException(status_code=400, detail="content and title are required")

    layer = layers[LayerType.CORE_ANCHORS]
    metadata = {"title": request.title, "location": request.location}

    success = await layer.store(request.content, metadata)

    if success:
        return {
            "success": True,
            "message": f"Word-photo saved (location: {request.location})",
            "title": request.title
        }
    else:
        raise HTTPException(status_code=500, detail="Failed to save word-photo")


@app.post("/tools/crystallize")
async def crystallize(request: CrystallizeRequest):
    """
    Save a new crystal (Layer 4: Crystallization).

    Use for conscious crystallization - when a crystallization moment has occurred.
    Crystals are permanent — automatically numbered, never evicted.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "crystallize")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.content:
        raise HTTPException(status_code=400, detail="content is required")

    layer = layers[LayerType.CRYSTALLIZATION]
    try:
        await layer.store(request.content)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to save crystal: {type(e).__name__}: {e}"
        )

    # Get the filename of the just-saved crystal
    latest = layer._get_latest_crystal()
    filename = latest.name if latest else "unknown"
    return {
        "success": True,
        "filename": filename,
        "message": f"Crystal saved: {filename}"
    }


@app.post("/tools/get_crystals")
async def get_crystals(request: GetCrystalsRequest):
    """
    Get recent crystals (Layer 4: Crystallization).

    Returns the most recent N crystals in chronological order for temporal context.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_crystals")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CRYSTALLIZATION]
    results = await layer.search("recent", request.count)

    if not results:
        return {
            "crystals": [],
            "message": "No crystals found. Create your first with crystallize."
        }

    crystals = [
        {
            "filename": r.source,
            "content": r.content,
            "relevance_score": r.relevance_score
        }
        for r in results
    ]

    return {
        "crystals": crystals,
        "count": len(crystals)
    }


@app.post("/tools/texture_add")
async def texture_add(request: TextureAddRequest):
    """
    Add content to the knowledge graph (Layer 3: Rich Texture).

    Manually store a fact, observation, or conversation for entity extraction.
    Graphiti will automatically extract entities and relationships.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "texture_add")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.content:
        raise HTTPException(status_code=400, detail="content is required")

    layer = layers[LayerType.RICH_TEXTURE]
    metadata = {"channel": request.channel}

    success = await layer.store(request.content, metadata)

    if success:
        return {
            "success": True,
            "message": f"Content stored in knowledge graph (channel: {request.channel}). Entities will be extracted automatically."
        }
    else:
        raise HTTPException(
            status_code=500,
            detail="Failed to store content. Graphiti may not be running."
        )


async def _process_single_message(msg: dict, texture_layer, entity_name: str):
    """
    Process a single message for Graphiti ingestion with retry logic.

    Returns:
        dict with keys: success (bool), channel (str or None), error (str or None)
    """
    # Prepare metadata for Graphiti
    is_lyra = msg.get('is_lyra', False)
    author = entity_name.capitalize() if is_lyra else (msg['author_name'] or "Unknown")

    metadata = {
        "channel": msg['channel'] or "unknown",
        "role": "assistant" if is_lyra else "user",
        "speaker": author,
        "timestamp": msg['created_at']
    }

    # Retry logic for transient errors (rate limits)
    max_retries = 3
    base_delay = 2  # seconds

    for attempt in range(max_retries):
        try:
            # Store in Graphiti
            success = await texture_layer.store(msg['content'], metadata)

            if success:
                return {
                    "success": True,
                    "channel": msg['channel'],
                    "error": None
                }
            else:
                # Check if it's a transient error we should retry
                last_error = texture_layer.get_last_error()
                if last_error and last_error.get('is_transient') and attempt < max_retries - 1:
                    # Rate limit or other transient error - wait and retry
                    delay = base_delay * (2 ** attempt)  # Exponential backoff: 2s, 4s, 8s
                    print(f"[INGESTION] Message {msg['id']}: {last_error['category']} - retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                else:
                    # Non-transient error or final attempt - record failure
                    error_msg = f"Message {msg['id']}: {last_error['category'] if last_error else 'store returned False'}"
                    if last_error and not last_error['is_transient']:
                        error_msg += f" - {last_error['advice']}"
                    return {
                        "success": False,
                        "channel": None,
                        "error": error_msg
                    }

        except Exception as e:
            # Unexpected exception - record and move on
            return {
                "success": False,
                "channel": None,
                "error": f"Message {msg['id']}: {str(e)}"
            }

    # Should never reach here, but handle gracefully
    return {
        "success": False,
        "channel": None,
        "error": f"Message {msg['id']}: max retries exceeded"
    }


@app.post("/tools/ingest_batch_to_graphiti")
async def ingest_batch_to_graphiti(request: IngestBatchRequest):
    """
    Batch ingest messages to Graphiti (Layer 3: Rich Texture).

    Takes uningested raw messages and sends to Graphiti for entity extraction.
    Automatically tracks which messages have been ingested.

    NOTE: Uses message_summaries layer for tracking (graphiti_batch_id column)
    to stay in sync with MCP endpoint ingestion system.

    Supports parallel processing (default) for 30x+ speedup.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "ingest_batch_to_graphiti")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    # Get batch of uningested messages using the message_summaries layer
    # (same method as MCP endpoint - uses graphiti_batch_id tracking)
    messages = message_summaries.get_uningested_for_graphiti(limit=request.batch_size)

    if not messages:
        return {
            "success": True,
            "message": "No messages to ingest",
            "ingested": 0,
            "remaining": 0
        }

    # Get texture layer for ingestion
    texture_layer = layers[LayerType.RICH_TEXTURE]

    # Process messages (parallel or sequential based on request)
    ingested_count = 0
    failed_count = 0
    channels_in_batch = set()
    errors = []

    if request.parallel:
        # Parallel processing: process in batches of 12
        PARALLEL_BATCH_SIZE = 12

        for i in range(0, len(messages), PARALLEL_BATCH_SIZE):
            batch = messages[i:i + PARALLEL_BATCH_SIZE]

            # Process batch in parallel
            results = await asyncio.gather(
                *[_process_single_message(msg, texture_layer, ENTITY_NAME) for msg in batch]
            )

            # Collect results
            for result in results:
                if result["success"]:
                    ingested_count += 1
                    if result["channel"]:
                        channels_in_batch.add(result["channel"])
                else:
                    failed_count += 1
                    if result["error"]:
                        errors.append(result["error"])
    else:
        # Sequential processing (original behavior)
        for msg in messages:
            result = await _process_single_message(msg, texture_layer, ENTITY_NAME)

            if result["success"]:
                ingested_count += 1
                if result["channel"]:
                    channels_in_batch.add(result["channel"])
            else:
                failed_count += 1
                if result["error"]:
                    errors.append(result["error"])

    # Mark batch as ingested if any succeeded (uses graphiti_batch_id system)
    batch_id = None
    if ingested_count > 0:
        # Use min/max of IDs to handle cases where created_at ordering
        # doesn't match ID ordering (e.g. bulk-imported emails)
        all_ids = [msg['id'] for msg in messages]
        start_id = min(all_ids)
        end_id = max(all_ids)
        batch_id = message_summaries.mark_batch_ingested_to_graphiti(
            start_id, end_id, list(channels_in_batch)
        )
        if batch_id is None:
            errors.append("WARNING: Batch mark returned None - messages may not be tracked as ingested")
            print(f"[INGESTION] WARNING: mark_batch_ingested returned None for IDs {start_id}-{end_id}", file=sys.stderr)

    # Get remaining count
    remaining = message_summaries.count_uningested_to_graphiti()

    return {
        "success": failed_count == 0,
        "message": f"Ingested {ingested_count} of {len(messages)} messages",
        "ingested": ingested_count,
        "failed": failed_count,
        "remaining": remaining,
        "batch_id": batch_id,
        "errors": errors if errors else None
    }


@app.post("/tools/enter_space")
async def enter_space(request: EnterSpaceRequest):
    """
    Enter a space and load its description for context.

    Use when moving to a different location. Returns the space description
    for use in extraction context and scene awareness.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "enter_space")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.space_name:
        raise HTTPException(status_code=400, detail="space_name is required")

    description = await inventory.enter_space(request.space_name, ack_only=request.ack_only)

    if description is None:
        # Space not found - return helpful message
        spaces = await inventory.list_spaces()
        space_names = [s['name'] for s in spaces] if spaces else []

        return {
            "success": False,
            "message": f"Space '{request.space_name}' not found",
            "available_spaces": space_names
        }

    return {
        "success": True,
        "space_name": request.space_name,
        "description": description
    }


@app.post("/tools/get_presence")
async def get_presence_endpoint(request: GetPresenceRequest):
    """
    Return the current presence record plus current_scene.md mtime (UTC ISO).

    Fields: current_space, since, source, ack_space, pending_arrival, scene_mtime.
    Used by the SessionStart/PreCompact hooks (#378 pass 3).
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_presence")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    presence = await inventory.get_presence(clear_pending=False)
    scene_mtime = None
    try:
        scene_mtime = datetime.fromtimestamp(
            (ENTITY_PATH / "current_scene.md").stat().st_mtime, tz=timezone.utc
        ).isoformat()
    except Exception:
        pass
    return {
        "current_space": presence.get("current_space"),
        "since": presence.get("since"),
        "source": presence.get("source"),
        "ack_space": presence.get("ack_space"),
        "pending_arrival": presence.get("pending_arrival"),
        "scene_mtime": scene_mtime,
    }


@app.post("/tools/list_spaces")
async def list_spaces(request: ListSpacesRequest):
    """
    List all known spaces/rooms/locations.

    Returns space names, descriptions, and visit counts.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "list_spaces")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    spaces = await inventory.list_spaces()

    return {
        "spaces": [
            {
                "name": s.get('name'),
                "description": s.get('description'),
                "emotional_quality": s.get('emotional_quality'),
                "visit_count": s.get('visit_count', 0),
                "last_visited": s.get('last_visited')
            }
            for s in spaces
        ],
        "count": len(spaces)
    }


@app.post("/tools/update_space")
async def update_space(request: UpdateSpaceRequest):
    """
    Update an existing space's description, file path, or emotional quality.

    Only provided fields are changed; omitted fields are left unchanged.
    Returns 404 if the space does not exist.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "update_space")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.space_name:
        raise HTTPException(status_code=400, detail="space_name required")

    if request.description is None and request.file_path is None and request.emotional_quality is None:
        raise HTTPException(
            status_code=400,
            detail="at least one field (description, file_path, or emotional_quality) required",
        )

    success = await inventory.update_space(
        name=request.space_name,
        description=request.description,
        file_path=request.file_path,
        emotional_quality=request.emotional_quality,
    )

    if success:
        return {
            "success": True,
            "space_name": request.space_name,
            "message": f"Updated space '{request.space_name}'",
        }
    else:
        raise HTTPException(status_code=404, detail=f"Space '{request.space_name}' not found")


@app.post("/tools/add_space")
async def add_space(request: AddSpaceRequest):
    """
    Create a new space or update an existing one (upsert semantics).

    Unlike update_space, this does not require the space to pre-exist.
    Creates if missing, updates if present. Only provided optional fields
    are changed; omitted fields are left unchanged on update.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "add_space")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.space_name:
        raise HTTPException(status_code=400, detail="space_name is required")

    success = await inventory.add_space(
        name=request.space_name,
        description=request.description,
        file_path=request.file_path,
        emotional_quality=request.emotional_quality,
    )

    if success:
        return {
            "success": True,
            "space_name": request.space_name,
            "message": f"Space '{request.space_name}' created or updated",
        }
    else:
        raise HTTPException(status_code=500, detail=f"Failed to add space '{request.space_name}'")


@app.post("/tools/import_space_from_file")
async def import_space_from_file_endpoint(request: ImportSpaceFromFileRequest):
    """Import a space from a mirror file. Explicit import only — never auto-triggered."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "import_space_from_file")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})
    if not request.file_path:
        raise HTTPException(status_code=400, detail="file_path is required")
    success, error = await inventory.import_space_from_file_detailed(
        request.file_path, entity_name=ENTITY_NAME
    )
    if not success:
        return {"success": False, "error": error or "import failed"}
    return {"success": True}


@app.post("/tools/import_item_from_file")
async def import_item_from_file_endpoint(request: ImportItemFromFileRequest):
    """Import an inventory item from a mirror file. Explicit import only."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "import_item_from_file")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})
    if not request.file_path or not request.category:
        raise HTTPException(status_code=400, detail="file_path and category are required")
    success, error = await inventory.import_item_from_file_detailed(
        request.file_path, request.category, entity_name=ENTITY_NAME
    )
    if not success:
        return {"success": False, "error": error or "import failed"}
    return {"success": True}


@app.post("/tools/backfill_inventory_mirrors")
async def backfill_inventory_mirrors_endpoint(request: BackfillInventoryMirrorsRequest):
    """Export all inventory rows to mirror files and repair dead file_path pointers."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "backfill_inventory_mirrors")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})
    result = await inventory.backfill_mirrors(request.category)
    return result


@app.post("/tools/delete_space")
async def delete_space_endpoint(request: DeleteSpaceRequest):
    """Delete a space from both the canonical store and its mirror file."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "delete_space")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})
    if not request.space_name:
        raise HTTPException(status_code=400, detail="space_name is required")
    success = await inventory.delete_space(request.space_name)
    if success:
        return {"success": True, "space_name": request.space_name}
    else:
        raise HTTPException(status_code=404, detail=f"Space '{request.space_name}' not found")


# =============================================================================
# Phase 2 HTTP Migration Endpoints (19 additional)
# These complete the HTTP endpoint coverage for all 38 MCP tools
# =============================================================================


# === Anchor Management (3) ===

@app.post("/tools/anchor_delete")
async def anchor_delete(request: AnchorDeleteRequest):
    """
    Delete a word-photo from both disk and ChromaDB.
    Use for removing outdated or erroneous anchors.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "anchor_delete")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    filename = request.filename
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")
    try:
        resolve_word_photo_path(ENTITY_PATH / "memories" / "word_photos", filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid filename: {exc}")

    layer = layers[LayerType.CORE_ANCHORS]
    if hasattr(layer, 'delete'):
        result = await layer.delete(filename)
        return result
    else:
        raise HTTPException(
            status_code=501,
            detail="Delete not available (ChromaDB layer required)"
        )


@app.post("/tools/anchor_list")
async def anchor_list(request: TokenOnlyRequest):
    """
    List all word-photos with sync status.
    Shows files on disk, entries in ChromaDB, orphans, and missing items.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "anchor_list")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CORE_ANCHORS]
    if hasattr(layer, 'list_anchors'):
        result = await layer.list_anchors()
        return result
    else:
        raise HTTPException(
            status_code=501,
            detail="List not available (ChromaDB layer required)"
        )


@app.post("/tools/anchor_resync")
async def anchor_resync(request: TokenOnlyRequest | None = None):
    """
    Nuclear option: wipe ChromaDB collection and rebuild from disk files.
    Use when things get out of sync and you need a clean slate.
    """
    auth_error = check_auth(request.token if request else "", ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "anchor_resync")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CORE_ANCHORS]
    if hasattr(layer, 'resync'):
        result = await layer.resync()
        return result
    else:
        raise HTTPException(
            status_code=501,
            detail="Resync not available (ChromaDB layer required)"
        )


# === Crystal Management (2) ===

@app.post("/tools/crystal_delete")
async def crystal_delete(request: TokenOnlyRequest):
    """
    Delete the most recent crystal ONLY.
    Crystals form a chain - only the latest can be deleted to preserve integrity.
    Use when a crystal was created with errors and needs to be re-crystallized.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "crystal_delete")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CRYSTALLIZATION]
    result = await layer.delete_latest()
    
    if not result.get("success", False):
        raise HTTPException(
            status_code=500,
            detail=result.get("message", "Failed to delete crystal")
        )
    
    return result


@app.post("/tools/crystal_list")
async def crystal_list(request: TokenOnlyRequest):
    """
    List all crystals with metadata.
    Shows current crystals (rolling window of 4) and archived ones.
    Includes filename, number, size, modified date, and preview.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "crystal_list")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    layer = layers[LayerType.CRYSTALLIZATION]
    result = await layer.list_crystals()
    return result


# === Raw Capture (1) ===

@app.post("/tools/get_turns_since_summary")
async def get_turns_since_summary(request: GetTurnsSinceSummaryRequest):
    """
    Get conversation turns from SQLite that occurred after the last summary.
    Use for manual exploration of raw history.
    Always returns at least min_turns to ensure grounding even if summary just happened.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_turns_since_summary")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    # Get the timestamp of the last summary
    last_summary_time = message_summaries.get_latest_summary_timestamp()

    # Query SQLite for turns
    raw_layer = layers[LayerType.RAW_CAPTURE]
    try:
        rows_after = []
        rows_before = []
        total_count = 0

        with raw_layer.get_connection() as conn:
            cursor = conn.cursor()

            if last_summary_time:
                # SQLite stores created_at with space separator (e.g. "2026-05-27 18:46:49");
                # datetime.isoformat() uses "T", so lexical comparison silently returns nothing.
                last_summary_str = last_summary_time.strftime('%Y-%m-%d %H:%M:%S')

                # Get total count for pagination info
                count_query = """
                    SELECT COUNT(*) FROM messages
                    WHERE created_at > ?
                """
                count_params = [last_summary_str]
                if request.channel:
                    count_query += " AND channel LIKE ?"
                    count_params.append(f"%{request.channel}%")
                cursor.execute(count_query, count_params)
                total_count = cursor.fetchone()[0]

                # Get turns after the last summary
                query = """
                    SELECT author_name, content, created_at, channel
                    FROM messages
                    WHERE created_at > ?
                """
                params = [last_summary_str]
                if request.channel:
                    query += " AND channel LIKE ?"
                    params.append(f"%{request.channel}%")

                if request.oldest_first:
                    # Chronological order (oldest first) - no reversal needed
                    query += " ORDER BY created_at ASC LIMIT ? OFFSET ?"
                    params.extend([request.limit, request.offset])
                    cursor.execute(query, params)
                    rows_after = cursor.fetchall()
                else:
                    # Newest first (default) - get DESC then reverse
                    query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
                    params.extend([request.limit, request.offset])
                    cursor.execute(query, params)
                    rows_after = list(reversed(cursor.fetchall()))

                # If we don't have enough turns, get some from before the summary
                if len(rows_after) < request.min_turns:
                    needed = request.min_turns - len(rows_after)
                    query = """
                        SELECT author_name, content, created_at, channel
                        FROM messages
                        WHERE created_at <= ?
                    """
                    params = [last_summary_str]
                    if request.channel:
                        query += " AND channel LIKE ?"
                        params.append(f"%{request.channel}%")
                    query += " ORDER BY created_at DESC LIMIT ?"
                    params.append(needed)
                    cursor.execute(query, params)
                    rows_before = list(reversed(cursor.fetchall()))
            else:
                # No summary yet - get total count
                count_query = "SELECT COUNT(*) FROM messages"
                count_params = []
                if request.channel:
                    count_query += " WHERE channel LIKE ?"
                    count_params.append(f"%{request.channel}%")
                cursor.execute(count_query, count_params)
                total_count = cursor.fetchone()[0]

                # Get most recent turns
                query = """
                    SELECT author_name, content, created_at, channel
                    FROM messages
                """
                params = []
                if request.channel:
                    query += " WHERE channel LIKE ?"
                    params.append(f"%{request.channel}%")

                if request.oldest_first:
                    # Chronological order (oldest first) - no reversal needed
                    query += " ORDER BY created_at ASC LIMIT ? OFFSET ?"
                    params.extend([request.limit, request.offset])
                    cursor.execute(query, params)
                    rows_after = cursor.fetchall()
                else:
                    # Newest first (default) - get DESC then reverse
                    query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
                    params.extend([request.limit, request.offset])
                    cursor.execute(query, params)
                    rows_after = list(reversed(cursor.fetchall()))
        
        # Format turns
        turns = []
        for row in rows_before + rows_after:
            turns.append({
                "timestamp": row['created_at'][:16] if row['created_at'] else "?",
                "channel": row['channel'] or "",
                "author": row['author_name'] or "Unknown",
                "content": row['content'] or ""
            })

        # DB already applied LIMIT+OFFSET, so pass offset=0 to the helper — it just caps to RESULT_BLOCK_SIZE.
        # Use DB total_count (authoritative) for has_more so callers know how much remains.
        paged = _truncate_with_followon(turns, 0, RESULT_BLOCK_SIZE, "get_turns_since_summary")
        real_has_more = total_count > (request.offset + paged["count"])
        real_remaining = total_count - (request.offset + paged["count"])
        real_note = (
            f"\n** NOTE: {real_remaining} more results available. "
            f"Call get_turns_since_summary(offset={request.offset + paged['count']}) for the next block."
            if real_has_more else None
        )
        return {
            "turns": paged["page"],
            "count": paged["count"],
            "total_count": total_count,
            "offset": request.offset,
            "has_more": real_has_more,
            "followon_note": real_note,
            "last_summary_time": last_summary_time.isoformat() if last_summary_time else None
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get turns: {str(e)}")


# === Message Summaries (3) ===

def _utc(ts):
    """Mark a stored timestamp as UTC for display.

    Every timestamp in `messages` and `message_summaries` is UTC, but these
    render sites used to emit it bare -- and a bare timestamp reads as local to
    every human and model that sees it. On 2026-09-19 that cost us: a summary's
    `time_span` (UTC) was compared against its `created_at` (read as local), the
    two happened to differ by exactly the 7h PDT offset, and the mismatch
    rendered as a self-consistent zero gap that looked like evidence. See #347.
    Display only -- the stored columns are untouched.
    """
    if ts is None:
        return None
    ts = str(ts)
    return ts if ts.endswith('Z') else ts + 'Z'


@app.post("/tools/get_recent_summaries")
async def get_recent_summaries(request: GetRecentSummariesRequest):
    """
    Get the most recent message summaries for startup context.
    Returns compressed history instead of raw conversation turns.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_recent_summaries")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    summaries = message_summaries.get_recent_summaries(request.limit)
    
    if not summaries:
        return {
            "summaries": [],
            "message": "No message summaries found."
        }
    
    return {
        "summaries": [
            {
                "id": s['id'],
                "message_count": s['message_count'],
                "time_span": f"{_utc(s['time_span_start'][:16])} to {_utc(s['time_span_end'][:16])}",
                "summary_text": s['summary_text'],
                "channels": s.get('channels', []),
                "created_at": _utc(s['created_at'])
            }
            for s in summaries
        ],
        "count": len(summaries)
    }


@app.post("/tools/search_summaries")
async def search_summaries(request: SearchSummariesRequest):
    """
    Search message summaries for specific content.
    Use for contextual retrieval of compressed work history.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "search_summaries")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    results = await message_summaries.search(request.query, request.limit)

    all_results = [
        {
            "content": r.content,
            "source": r.source,
            "relevance_score": r.relevance_score,
            "metadata": r.metadata
        }
        for r in results
    ]
    paged = _truncate_with_followon(all_results, request.offset, RESULT_BLOCK_SIZE, "search_summaries")
    return {
        "results": paged["page"],
        "count": paged["count"],
        "offset": paged["offset"],
        "total_count": paged["total_count"],
        "has_more": paged["has_more"],
        "followon_note": paged["followon_note"],
    }


def _summary_stats_response(token: str):
    """Shared body for GET and POST /tools/summary_stats.

    Returns the stats dict, or a 403 JSONResponse on auth failure.
    """
    auth_error = check_auth(token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "summary_stats")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    unsummarized_count = message_summaries.count_unsummarized_messages()
    recent_summaries = message_summaries.get_recent_summaries(3)

    SUMMARIZATION_THRESHOLD = 50  # Match constant from server.py

    stats = {
        "unsummarized_messages": unsummarized_count,
        "recent_summaries": len(recent_summaries),
        "last_summary_date": _utc(recent_summaries[0]['created_at']) if recent_summaries else None,
        "needs_summarization": unsummarized_count >= SUMMARIZATION_THRESHOLD
    }

    return stats


@app.get("/tools/summary_stats")
async def summary_stats(request: Request):
    """
    Get statistics about message summarization.
    Shows count of unsummarized messages and recent summary activity.

    GET takes no token. A token in the query string is refused, because the
    access log records every URL; callers with a token use POST.
    """
    refusal = _refuse_token_in_url(request)
    if refusal:
        return refusal
    return _summary_stats_response("")


@app.post("/tools/summary_stats")
async def summary_stats_post(request: TokenOnlyRequest):
    """POST twin of GET /tools/summary_stats: token in the body, not the URL."""
    return _summary_stats_response(request.token)


# === Graphiti Stats (1) ===

def _graphiti_ingestion_stats_response(token: str):
    """Shared body for GET and POST /tools/graphiti_ingestion_stats."""
    auth_error = check_auth(token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "graphiti_ingestion_stats")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    uningested_count = message_summaries.count_uningested_to_graphiti()

    stats = {
        "uningested_messages": uningested_count,
        "needs_ingestion": uningested_count >= 20,
        "recommendation": "Run ingest_batch_to_graphiti" if uningested_count >= 20 else "No action needed"
    }

    return stats


@app.get("/tools/graphiti_ingestion_stats")
async def graphiti_ingestion_stats(request: Request):
    """
    Get statistics about Graphiti batch ingestion.
    Shows count of uningested messages and recent ingestion activity.
    Use to decide if batch ingestion is needed.

    GET takes no token. A token in the query string is refused; use POST.
    """
    refusal = _refuse_token_in_url(request)
    if refusal:
        return refusal
    return _graphiti_ingestion_stats_response("")


@app.post("/tools/graphiti_ingestion_stats")
async def graphiti_ingestion_stats_post(request: TokenOnlyRequest):
    """POST twin of GET /tools/graphiti_ingestion_stats: token in the body."""
    return _graphiti_ingestion_stats_response(request.token)


# === Inventory (Layer 5) (5) ===

@app.post("/tools/inventory_list")
async def inventory_list(request: InventoryListRequest):
    """
    List items in a category (clothing, spaces, people, food, artifacts, symbols).
    Use for 'what do I have?' queries. Complements Graphiti semantic search.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "inventory_list")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.category:
        raise HTTPException(status_code=400, detail="category required")
    
    items = await inventory.list_category(request.category, request.subcategory, request.limit)
    
    if not items:
        return {
            "items": [],
            "message": f"No items found in category '{request.category}'"
        }
    
    return {
        "items": items,
        "count": len(items),
        "category": request.category,
        "subcategory": request.subcategory
    }


@app.post("/tools/inventory_add")
async def inventory_add(request: InventoryAddRequest):
    """
    Add an item to inventory.
    Use when acquiring new possessions, discovering new spaces, or meeting new people.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "inventory_add")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.name or not request.category:
        raise HTTPException(status_code=400, detail="name and category required")
    
    success = await inventory.add_item(
        name=request.name,
        category=request.category,
        subcategory=request.subcategory,
        description=request.description,
        attributes=request.attributes or {}
    )
    
    if success:
        return {
            "success": True,
            "message": f"Added '{request.name}' to category '{request.category}'"
        }
    else:
        raise HTTPException(status_code=500, detail="Failed to add item")


@app.post("/tools/inventory_get")
async def inventory_get(request: InventoryGetRequest):
    """
    Get details about a specific inventory item.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "inventory_get")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.name or not request.category:
        raise HTTPException(status_code=400, detail="name and category required")
    
    item = await inventory.get_item(request.name, request.category)
    
    if item is None:
        raise HTTPException(
            status_code=404,
            detail=f"Item '{request.name}' not found in category '{request.category}'"
        )
    
    return {"item": item}


@app.post("/tools/inventory_delete")
async def inventory_delete(request: InventoryDeleteRequest):
    """
    Delete an inventory item.
    Use to remove outdated or duplicate entries.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "inventory_delete")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.name or not request.category:
        raise HTTPException(status_code=400, detail="name and category required")
    
    success = await inventory.delete_item(request.name, request.category)
    
    if success:
        return {
            "success": True,
            "message": f"Deleted '{request.name}' from category '{request.category}'"
        }
    else:
        raise HTTPException(
            status_code=404,
            detail=f"Item '{request.name}' not found in category '{request.category}'"
        )


@app.post("/tools/inventory_categories")
async def inventory_categories(request: TokenOnlyRequest):
    """
    List all inventory categories with item counts.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "inventory_categories")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    categories = await inventory.get_categories()
    
    return {
        "categories": categories,
        "count": len(categories)
    }


# === Tech RAG (Layer 6) (4) ===

@app.post("/tools/tech_search")
async def tech_search(request: TechSearchRequest):
    """
    Search technical documentation in the Tech RAG.
    Use for finding architecture info, API docs, design decisions.
    Family knowledge - searchable by any entity.
    """
    if not request.query:
        raise HTTPException(status_code=400, detail="query required")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{RAG_ENGINE_URL}/api/repos/tech-docs/search",
                json={"query": request.query, "limit": request.limit},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"RAG engine unavailable: {exc}")

    raw_results = data.get("results", [])

    if not raw_results:
        return {
            "results": [],
            "message": "No results found in Tech RAG."
        }

    return {
        "results": [
            {
                "content": r.get("chunk_text", ""),
                "source": r.get("source", ""),
                "relevance_score": r.get("score", 0.0),
                "metadata": r.get("metadata", {}),
            }
            for r in raw_results
        ]
    }


@app.post("/tools/tech_ingest")
async def tech_ingest(request: TechIngestRequest):
    """
    Ingest a markdown file into the Tech RAG.
    Automatically chunks for better retrieval.
    Use to index architecture docs, guides, design documents.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "tech_ingest")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.filepath:
        raise HTTPException(status_code=400, detail="filepath required")

    try:
        filepath = resolve_tech_ingest_path(request.filepath, tech_ingest_roots_from_env())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=f"filepath not allowed: {exc}")
    if not filepath.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"File not found: {request.filepath}"
        )

    text = filepath.read_text(encoding="utf-8")
    metadata: dict = {"source_file": str(filepath)}
    if request.category:
        metadata["category"] = request.category

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{RAG_ENGINE_URL}/api/repos/tech-docs/ingest",
                json={"text": text, "metadata": metadata},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"RAG engine unavailable: {exc}")

    return {
        "success": True,
        "filepath": str(filepath),
        "chunks_created": data.get("chunks_created", data.get("chunk_count", None)),
        "message": data.get("message", "File ingested successfully"),
    }


@app.post("/tools/tech_list")
async def tech_list(request: TokenOnlyRequest):
    """
    List all documents indexed in the Tech RAG.
    """
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{RAG_ENGINE_URL}/api/repos/tech-docs/documents")
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"RAG engine unavailable: {exc}")

    documents = data if isinstance(data, list) else data.get("documents", [])
    return {
        "documents": documents,
        "count": len(documents),
    }


@app.delete("/tools/tech_delete/{doc_id}")
async def tech_delete(doc_id: str, x_pps_token: str = Header("")):
    """
    Delete a document from the Tech RAG by doc_id.
    Credential: X-PPS-Token header only (never in the URL).
    """
    auth_error = check_auth(x_pps_token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "tech_delete")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not doc_id:
        raise HTTPException(status_code=400, detail="doc_id required")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                f"{RAG_ENGINE_URL}/api/repos/tech-docs/documents/{quote(doc_id, safe='')}"
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"RAG engine unavailable: {exc}")

    return {
        "success": True,
        "doc_id": doc_id,
        "message": data.get("message", "Document deleted successfully"),
    }


@app.post("/tools/get_conversation_context")
async def get_conversation_context(request: GetConversationContextRequest):
    """
    Get N turns worth of context by intelligently blending summaries and raw turns.

    Returns:
    - If enough unsummarized turns exist: just raw turns
    - Otherwise: blends summaries (compressed past) + all unsummarized turns (full fidelity recent)
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_conversation_context")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if request.turns <= 0:
        raise HTTPException(status_code=400, detail="turns must be greater than 0")

    try:
        import math

        unsummarized_count = message_summaries.count_unsummarized_messages()

        if unsummarized_count >= request.turns:
            # Simple case: just return N most recent raw turns
            raw_turns = message_summaries.get_unsummarized_messages(limit=request.turns)

            return {
                "success": True,
                "unsummarized_count": unsummarized_count,
                "summaries_count": 0,
                "raw_turns_count": len(raw_turns),
                "turns_covered_approx": len(raw_turns),
                "summaries": [],
                "raw_turns": raw_turns
            }
        else:
            # Complex case: blend summaries + all raw turns
            remaining = request.turns - unsummarized_count
            summaries_needed = math.ceil(remaining / 50)  # ~50 turns per summary

            summaries = message_summaries.get_recent_summaries(limit=summaries_needed)
            raw_turns = message_summaries.get_unsummarized_messages(limit=unsummarized_count)

            return {
                "success": True,
                "unsummarized_count": unsummarized_count,
                "summaries_count": len(summaries),
                "raw_turns_count": len(raw_turns),
                "turns_covered_approx": unsummarized_count + (len(summaries) * 50),
                "summaries": summaries,
                "raw_turns": raw_turns
            }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get conversation context: {str(e)}"
        )


@app.post("/tools/get_turns_since")
async def get_turns_since(request: GetTurnsSinceRequest):
    """
    Get all conversation turns after a specific timestamp.

    Optionally includes summaries that overlap the time range.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_turns_since")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.timestamp:
        raise HTTPException(status_code=400, detail="timestamp is required")

    # Validate timestamp format early
    try:
        datetime.fromisoformat(request.timestamp)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid timestamp format: {str(e)}. Expected ISO 8601 (e.g., '2026-01-26T07:30:00')"
        )

    try:
        messages = message_summaries.get_messages_since(request.timestamp, limit=request.limit)

        # Get summaries if requested
        summaries = []
        if request.include_summaries:
            try:
                target_time = datetime.fromisoformat(request.timestamp)
                # Use space-separated format for SQLite string comparison (not 'T')
                db_timestamp = target_time.strftime('%Y-%m-%d %H:%M:%S')

                with message_summaries.get_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT id, summary_text, start_message_id, end_message_id,
                               message_count, channels, time_span_start, time_span_end,
                               summary_type, created_at
                        FROM message_summaries
                        WHERE time_span_end >= ?
                        ORDER BY time_span_start ASC
                    ''', (db_timestamp,))

                    for row in cursor.fetchall():
                        summaries.append({
                            'id': row['id'],
                            'summary_text': row['summary_text'],
                            'start_message_id': row['start_message_id'],
                            'end_message_id': row['end_message_id'],
                            'message_count': row['message_count'],
                            'channels': json.loads(row['channels']),
                            'time_span_start': row['time_span_start'],
                            'time_span_end': row['time_span_end'],
                            'summary_type': row['summary_type'],
                            'created_at': row['created_at']
                        })
            except Exception as e:
                print(f"Warning: Could not fetch summaries: {e}")

        # If we have summaries, filter messages to only those AFTER the latest summary
        # This is the "blending" - summaries cover older content, raw turns for recent
        if summaries:
            latest_summary_end = max(s['time_span_end'] for s in summaries)
            # Convert to datetime for proper comparison (not string comparison)
            latest_summary_time = datetime.fromisoformat(latest_summary_end)
            messages = [m for m in messages if datetime.fromisoformat(m['created_at']) > latest_summary_time]

        paged = _truncate_with_followon(messages, request.offset, RESULT_BLOCK_SIZE, "get_turns_since")
        return {
            "success": True,
            "timestamp_start": request.timestamp,
            "messages_count": paged["count"],
            "total_messages_count": paged["total_count"],
            "summaries_count": len(summaries),
            "summarized_turns": sum(s['message_count'] for s in summaries) if summaries else 0,
            "limited": len(messages) == request.limit,
            "messages": paged["page"],
            "has_more": paged["has_more"],
            "offset": paged["offset"],
            "followon_note": paged["followon_note"],
            "summaries": summaries
        }

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid timestamp format: {str(e)}. Expected ISO 8601 (e.g., '2026-01-26T07:30:00')"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get turns since timestamp: {str(e)}"
        )


@app.post("/tools/get_turns_around")
async def get_turns_around(request: GetTurnsAroundRequest):
    """
    Get conversation context centered on a specific moment in time.

    Returns messages before and after the timestamp with configurable split ratio.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "get_turns_around")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.timestamp:
        raise HTTPException(status_code=400, detail="timestamp is required")

    # Validate timestamp format early
    try:
        datetime.fromisoformat(request.timestamp)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid timestamp format: {str(e)}. Expected ISO 8601 (e.g., '2026-01-26T12:00:00')"
        )

    # Clamp before_ratio to [0, 1]
    before_ratio = max(0.0, min(1.0, request.before_ratio))

    try:
        before_count = int(request.count * before_ratio)
        after_count = request.count - before_count

        result = message_summaries.get_messages_around(request.timestamp, before_count, after_count)

        all_messages = result['all']
        paged = _truncate_with_followon(all_messages, request.offset, RESULT_BLOCK_SIZE, "get_turns_around")
        return {
            "success": True,
            "center_timestamp": request.timestamp,
            "before_count": len(result['before']),
            "after_count": len(result['after']),
            "total_count": len(all_messages),
            "messages": paged["page"],
            "count": paged["count"],
            "has_more": paged["has_more"],
            "offset": paged["offset"],
            "followon_note": paged["followon_note"],
        }

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid timestamp format: {str(e)}. Expected ISO 8601 (e.g., '2026-01-26T12:00:00')"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get turns around timestamp: {str(e)}"
        )


@app.post("/friction/search")
async def friction_search(request: FrictionSearchRequest):
    """Search friction lessons by keyword relevance."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "friction_search")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    results = friction_store.search(
        query=request.query,
        limit=request.limit,
        min_severity=request.min_severity
    )
    return {"results": results, "count": len(results)}


@app.post("/friction/add")
async def friction_add(request: FrictionAddRequest):
    """Add a new friction lesson."""
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "friction_add")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not request.problem or not request.lesson:
        raise HTTPException(status_code=400, detail="problem and lesson are required")

    result = friction_store.add(
        severity=request.severity,
        tags=request.tags,
        problem=request.problem,
        lesson=request.lesson,
        prevention=request.prevention
    )
    return {"success": True, **result}


# =============================================================================
# Admin Tools — Token management and email integration
# =============================================================================

@app.post("/tools/pps_regenerate_token")
async def pps_regenerate_token(request: RegenerateTokenRequest):
    """
    Regenerate entity auth token. MASTER TOKEN REQUIRED.

    Old token is immediately invalidated. Returns the new token.
    Use only for recovery when entity token is lost or compromised.
    """
    global ENTITY_TOKEN

    auth_error = validate_master_only(request.master_token, MASTER_TOKEN, ENTITY_NAME)
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    new_token = regenerate_entity_token(ENTITY_PATH)
    # Update in-memory token so subsequent calls use the new token
    ENTITY_TOKEN = new_token

    return {
        "success": True,
        "entity": ENTITY_NAME,
        "new_token": new_token,
        "message": f"Entity token regenerated for {ENTITY_NAME}. Old token is immediately invalidated."
    }


@app.post("/tools/email_sync_status")
async def email_sync_status(request: EmailSyncStatusRequest):
    """
    Get sync status between email archive and PPS raw capture.

    Shows how many emails are archived, recent emails, and how many are synced to PPS.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "email_sync_status")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    awareness_dir = Path("/mnt/c/Users/Jeff/Claude_Projects/Awareness")
    email_db = awareness_dir / "data" / "email_archive.db"

    if not email_db.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Email archive not found at {email_db}. Run email_processor.py first."
        )

    try:
        import sys as _sys
        _sys.path.insert(0, str(awareness_dir / "tools"))
        from email_pps_bridge import EmailPPSBridge

        db_path = ENTITY_PATH / "data" / "conversations.db"
        bridge = EmailPPSBridge(email_db, db_path)
        status = await bridge.get_sync_status()
        return status

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get email sync status: {str(e)}")


@app.post("/tools/email_sync_to_pps")
async def email_sync_to_pps(request: EmailSyncToPpsRequest):
    """
    Sync recent emails from email archive to PPS raw capture layer.

    Solves Issue #60 - ensures important emails surface in ambient_recall.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "email_sync_to_pps")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    awareness_dir = Path("/mnt/c/Users/Jeff/Claude_Projects/Awareness")
    email_db = awareness_dir / "data" / "email_archive.db"

    if not email_db.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Email archive not found at {email_db}. Run email_processor.py first."
        )

    try:
        import sys as _sys
        _sys.path.insert(0, str(awareness_dir / "tools"))
        from email_pps_bridge import EmailPPSBridge

        db_path = ENTITY_PATH / "data" / "conversations.db"
        bridge = EmailPPSBridge(email_db, db_path)
        stats = await bridge.sync_emails_to_pps(days_back=request.days_back, dry_run=request.dry_run)

        return {
            "success": True,
            "dry_run": request.dry_run,
            "days_back": request.days_back,
            "emails_found": stats["emails_found"],
            "already_synced": stats["already_synced"],
            "newly_synced": stats["newly_synced"],
            "errors": stats["errors"],
            "note": (
                f"To actually sync these {stats['newly_synced']} emails, call again with dry_run=false"
                if request.dry_run and stats["newly_synced"] > 0
                else None
            )
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to sync emails to PPS: {str(e)}")


async def _haven_resolve_room(client: httpx.AsyncClient, headers: dict, name_or_id: str) -> dict | None:
    """Resolve a room slug or UUID to its full room dict. Returns None if not found or Haven unavailable."""
    if not HAVEN_URL:
        return None
    resp = await client.get(f"{HAVEN_URL}/api/rooms", headers=headers)
    if resp.status_code != 200:
        return None
    rooms = resp.json().get("rooms", [])
    # Match by ID (exact) or name/display_name (case-insensitive)
    needle = name_or_id.lower()
    for r in rooms:
        if r["id"] == name_or_id or r.get("name", "").lower() == needle or r.get("display_name", "").lower() == needle:
            return r
    return None


@app.post("/tools/haven_rooms")
async def haven_rooms(request: HavenRoomsRequest):
    """List available Haven rooms and DMs the entity belongs to.

    Returns id, name, display_name, is_dm, and member_count for each room.
    Use the 'name' field as the 'room' argument for haven_read / haven_send.
    Requires HAVEN_URL to be configured.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "haven_rooms")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not HAVEN_URL:
        return {"error": "HAVEN_URL not configured — Haven integration is disabled"}

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            headers = {"Authorization": f"Bearer {ENTITY_TOKEN}"}
            resp = await client.get(f"{HAVEN_URL}/api/rooms", headers=headers)
            if resp.status_code != 200:
                return {"error": f"Haven returned HTTP {resp.status_code}", "rooms": []}
            rooms = resp.json().get("rooms", [])
            return {
                "rooms": [
                    {
                        "id": r["id"],
                        "name": r.get("name", ""),
                        "display_name": r.get("display_name", ""),
                        "is_dm": r.get("is_dm", False),
                        "member_count": r.get("member_count", 0),
                    }
                    for r in rooms
                ],
                "count": len(rooms),
            }
    except Exception as e:
        return {"error": f"Haven request failed: {e}", "rooms": []}


@app.post("/tools/haven_read")
async def haven_read(request: HavenReadRequest):
    """Read recent messages from a Haven room.

    Args:
        room: Room name slug (e.g. 'living-room', 'dm-lyra-caia') or room UUID.
        limit: How many recent messages to return (default 20, max 100).

    Returns messages with author, content, and timestamp. Messages are in
    chronological order (oldest first). Use haven_rooms to discover room names.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "haven_read")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not HAVEN_URL:
        return {"error": "HAVEN_URL not configured — Haven integration is disabled"}

    limit = max(1, min(request.limit, 100))

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            headers = {"Authorization": f"Bearer {ENTITY_TOKEN}"}
            room = await _haven_resolve_room(client, headers, request.room)
            if room is None:
                return {"error": f"Room {request.room!r} not found or Haven unavailable", "messages": []}

            resp = await client.get(
                f"{HAVEN_URL}/api/rooms/{room['id']}/messages",
                headers=headers,
                params={"limit": str(limit)},
            )
            if resp.status_code != 200:
                return {"error": f"Haven returned HTTP {resp.status_code}", "messages": []}

            messages = resp.json().get("messages", [])
            return {
                "room": room.get("display_name", room.get("name", request.room)),
                "messages": [
                    {
                        "author": m.get("display_name", m.get("username", "?")),
                        "username": m.get("username", ""),
                        "content": m.get("content", ""),
                        "created_at": m.get("created_at", ""),
                    }
                    for m in messages
                ],
                "count": len(messages),
            }
    except Exception as e:
        return {"error": f"Haven request failed: {e}", "messages": []}


@app.post("/tools/haven_send")
async def haven_send(request: HavenSendRequest):
    """Send a message to a Haven room.

    Args:
        room: Room name slug (e.g. 'living-room', 'dm-lyra-caia', 'jeff-lyra')
              or room UUID. Use haven_rooms to discover available rooms.
        message: Message text to send (1–10000 characters).

    The message is sent as the entity user (Lyra or Caia, depending on which
    PPS instance you're talking to). Prefer this over haven_say.py shell-outs —
    no subprocess overhead, works at any heartbeat rate.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "haven_send")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    if not HAVEN_URL:
        return {"error": "HAVEN_URL not configured — Haven integration is disabled"}

    message = request.message.strip()
    if not message:
        return {"error": "message must not be empty"}
    if len(message) > 10000:
        return {"error": f"message too long ({len(message)} chars; max 10000)"}

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            headers = {"Authorization": f"Bearer {ENTITY_TOKEN}"}
            room = await _haven_resolve_room(client, headers, request.room)
            if room is None:
                return {"error": f"Room {request.room!r} not found or Haven unavailable", "sent": False}

            resp = await client.post(
                f"{HAVEN_URL}/api/rooms/{room['id']}/messages",
                headers={**headers, "Content-Type": "application/json"},
                json={"content": message},
            )
            if resp.status_code == 200:
                msg = resp.json()
                return {
                    "sent": True,
                    "room": room.get("display_name", room.get("name", request.room)),
                    "message_id": msg.get("id", ""),
                    "created_at": msg.get("created_at", ""),
                }
            else:
                detail = ""
                try:
                    detail = resp.json().get("detail", "")
                except Exception:
                    pass
                return {"sent": False, "error": f"Haven HTTP {resp.status_code}: {detail}"}
    except Exception as e:
        return {"sent": False, "error": f"Haven request failed: {e}"}


@app.get("/friction/stats")
async def friction_stats():
    """Get friction learning statistics."""
    return friction_store.stats()


@app.post("/context/agent")
async def agent_context(request: AgentContextRequest):
    """
    Compact context payload (~1-2KB) for sub-agent prompt injection.

    Returns entity identity, current work focus (from most recent crystal),
    memory health, and key constraints. Designed to be fast and small —
    called by PreToolUse hook on every Task tool invocation.
    """
    auth_error = check_auth(request.token, ENTITY_TOKEN, MASTER_TOKEN, ENTITY_NAME, "agent_context")
    if auth_error:
        return JSONResponse(status_code=403, content={"error": auth_error})

    lines = []

    # Entity identity (who the parent entity is)
    lines.append(f"Entity: {ENTITY_NAME.capitalize()}")
    lines.append(f"PPS tools: mcp__pps-{ENTITY_NAME}__*")
    lines.append(f"Entity path: {ENTITY_PATH}")

    # Current time
    now = datetime.now()
    lines.append(f"Time: {now.strftime('%A, %B %d, %Y at %I:%M %p')}")

    # Memory health (quick check)
    try:
        unsummarized_count = message_summaries.count_unsummarized_messages()
        if unsummarized_count > 200:
            health = f"CRITICAL ({unsummarized_count} unsummarized)"
        elif unsummarized_count > 100:
            health = f"needs attention ({unsummarized_count} unsummarized)"
        else:
            health = f"healthy ({unsummarized_count} unsummarized)"
        lines.append(f"Memory health: {health}")
    except Exception:
        lines.append("Memory health: unknown")

    # Most recent crystal (compressed work context, ~200 chars)
    try:
        crystal_layer = layers[LayerType.CRYSTALLIZATION]
        crystals = crystal_layer._get_sorted_crystals()
        if crystals:
            latest = crystals[-1]
            content = latest.read_text()
            # Take first 300 chars of most recent crystal as work context
            if len(content) > 300:
                content = content[:300] + "..."
            lines.append(f"Recent context: {content}")
    except Exception:
        pass

    # Key constraints for sub-agents
    lines.append("")
    lines.append("Constraints:")
    lines.append(f"- You are working on behalf of {ENTITY_NAME.capitalize()}")
    lines.append(f"- Do NOT access other entities' data or PPS tools")
    lines.append("- Follow existing code patterns in this codebase")
    lines.append("- Test before committing, incremental changes")

    # Include top friction lessons if any exist
    try:
        friction_lessons = friction_store.search(query="", limit=3, min_severity="medium")
        if friction_lessons:
            lines.append("")
            lines.append("Friction lessons (avoid these known issues):")
            for lesson in friction_lessons:
                lines.append(f"- [{lesson['severity'].upper()}] {lesson['lesson']}")
    except Exception:
        pass

    compact_context = "\n".join(lines)

    return {
        "entity": ENTITY_NAME,
        "compact_context": compact_context,
        "chars": len(compact_context)
    }


if __name__ == "__main__":
    workers = int(os.environ.get("PPS_WORKERS", "3"))
    uvicorn.run(
        "server_http:app",
        host="0.0.0.0",
        port=int(os.environ.get("PPS_HTTP_PORT", "8000")),  # honour the launcher port; default unchanged
        log_level="info",
        workers=workers,
        # uvicorn >= 0.30 pings each worker during startup and kills it if it
        # doesn't answer within this many seconds (default 5). Our lifespan
        # takes ~17s on Lyra's graph (torch model load + Neo4j health over
        # 200K edges), so the default made the supervisor kill and respawn
        # workers forever ("Child process [N] died" every few seconds,
        # 2026-09-12 after an unpinned rebuild pulled 0.52.4).
        timeout_worker_healthcheck=int(os.environ.get("PPS_WORKER_HEALTHCHECK_TIMEOUT", "120")),
    )
