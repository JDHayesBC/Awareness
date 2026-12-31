#!/usr/bin/env python3
"""Haven Bot — Connects an entity to Haven chat via WebSocket + ClaudeInvoker.

Listens for messages in Haven rooms, uses a persistent Claude session for fast
responses (~5-8s instead of ~40s), and sends them back via HTTP.

Architecture:
    Haven WebSocket → message event → ClaudeInvoker.query() → Haven HTTP response

The ClaudeInvoker maintains a persistent Claude Code session with full identity,
hooks, and MCP tools. First message takes ~30s (cold start). Every message after
that takes ~5-8s (hook + inference, no cold start).

Usage:
    HAVEN_URL=http://localhost:8205 ENTITY_TOKEN=<token> python -m haven.bot

    Or: ./haven/start_bot.sh lyra
"""

import asyncio
import difflib
import subprocess
import json
import logging
import os
import re
import shutil
import sys
import time
from collections import deque
from pathlib import Path

import httpx
import websockets

from haven.brain.boot_context import fetch_boot_context as _shared_fetch_boot_context
from haven.brain.entity_brain import looks_like_api_error, looks_like_auth_error
from haven.image_prep import build_image_note
from haven.logsafe import log_text
from haven.room_settings import MODEL_ALIASES, DEFAULT_VERBOSITY, resolve_model_id, resolve_verbosity
from haven.redact import (
    allowed_humans,
    get_known_secrets,
    is_private_human_dm,
    redact_for_room,
    resolve_redact_mode,
)
from haven.response_gate import (
    JevDecision,
    layer0_entity_spoke_last,
    layer0_human_dm,
    layer0_name_mentioned,
    layer_jev,
)

# Configure logging so invoker output is visible
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)

# ClaudeInvoker — persistent Claude session
sys.path.insert(0, str(Path(__file__).parent.parent / "daemon" / "cc_invoker"))
from invoker import ClaudeInvoker, get_default_mcp_servers

# ==================== Configuration ====================

HAVEN_URL = os.getenv("HAVEN_URL", "http://localhost:8205")
HAVEN_WS_URL = HAVEN_URL.replace("http://", "ws://").replace("https://", "wss://")

# Entity token — either from env, or read from file
ENTITY_TOKEN = os.getenv("ENTITY_TOKEN", "")
ENTITY_TOKEN_FILE = os.getenv("ENTITY_TOKEN_FILE", "")
if not ENTITY_TOKEN and ENTITY_TOKEN_FILE:
    ENTITY_TOKEN = Path(ENTITY_TOKEN_FILE).read_text().strip()

# Entity name for logging
ENTITY_NAME = os.getenv("ENTITY_NAME", "unknown")

# Claude model
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "sonnet")


def _system_claude_cli() -> str | None:
    """The system Claude Code CLI, not the SDK's bundled one (#381).

    The bundled CLI lags the models: on 2.1.128 "sonnet" meant sonnet-4-6 and
    per-room Opus/Fable failed with "version too old". The system CLI updates
    itself. Falls back to the bundled CLI (None) if none is found.
    """
    env_path = os.getenv("CLAUDE_CLI_PATH")
    if env_path:
        return env_path
    found = shutil.which("claude")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "claude"
    return str(local) if local.exists() else None


CLAUDE_CLI_PATH = _system_claude_cli()

# Reasoning effort (GH #314). Chat channels pin "medium" via the systemd unit;
# unset = let the CLI/settings decide.
CLAUDE_EFFORT = os.getenv("CLAUDE_EFFORT") or None

# Project directory (picks up CLAUDE.md, hooks, .claude/ config)
PROJECT_DIR = Path(os.getenv("PROJECT_DIR", str(Path(__file__).parent.parent)))

# Host-side path to Haven's shared_images directory.
# The Haven container mounts its data volume from here; images live at
# {SHARED_IMAGES_HOST_PATH}/{username}/{filename}. Bots can Read them directly.
SHARED_IMAGES_HOST_PATH = Path(
    os.getenv("HAVEN_SHARED_IMAGES_HOST_PATH", str(PROJECT_DIR / "haven" / "data" / "shared_images"))
)

# Downscaled copies of shared images for the model to Read (full-size photos can
# overflow the SDK transport buffer). Issue #430.
IMAGE_CACHE_DIR = Path(
    os.getenv("HAVEN_IMAGE_CACHE_DIR", str(PROJECT_DIR / "haven" / "data" / "image_cache"))
)

# PPS HTTP server URL (for ambient context injection — bypasses MCP, hits Docker directly)
PPS_HTTP_URL = os.getenv("PPS_HTTP_URL", "http://localhost:8201")

# Active mode timeout (seconds) — stay responsive after being engaged
ACTIVE_MODE_TIMEOUT = int(os.getenv("ACTIVE_MODE_TIMEOUT", "300"))  # 5 min

# Adaptive debounce configuration (ported from Discord daemon)
# NOTE: Haven is a three-way conversation (Jeff + two entities). A human typing
# on a phone needs 15-30s per message. These defaults are tuned for that pace.
DEBOUNCE_INITIAL_SECONDS = float(os.getenv("DEBOUNCE_INITIAL_SECONDS", "2.0"))
DEBOUNCE_INCREMENT_SECONDS = float(os.getenv("DEBOUNCE_INCREMENT_SECONDS", "2.0"))
DEBOUNCE_MAX_SECONDS = float(os.getenv("DEBOUNCE_MAX_SECONDS", "30.0"))
RAPID_MESSAGE_THRESHOLD_SECONDS = float(os.getenv("RAPID_MESSAGE_THRESHOLD_SECONDS", "3.0"))
DEBOUNCE_HUMAN_INITIAL_SECONDS = float(os.getenv("DEBOUNCE_HUMAN_INITIAL_SECONDS", "15.0"))
HUMAN_PRESENCE_TIMEOUT_SECONDS = float(os.getenv("HUMAN_PRESENCE_TIMEOUT_SECONDS", "1800.0"))

# Bot-to-bot loop guard: max consecutive bot turns before pausing (default 200).
# Deliberately high so a long, genuine sister conversation is never cut off; it is
# only a backstop. The repeat-burst breaker below is the tight guard (#388).
MAX_BOT_TURNS = int(os.getenv("MAX_BOT_TURNS", "200"))

# Same-author repeat-burst breaker (#388). Independent of text matching: when one
# bot author posts REPEAT_BURST_THRESHOLD near-identical messages inside
# REPEAT_BURST_WINDOW_SECONDS in a room, this bot stops responding there until a
# human speaks. Catches any ping-pong of an unrecognised error string (the
# 2026-11 OAuth incident was 184 identical posts in 34 min, ~1 per 11s, under
# the 200-turn guard). Defaults are conservative: 4 near-copies in 5 minutes
# never happens in varied conversation. Set REPEAT_BURST_THRESHOLD=0 to disable.
REPEAT_BURST_THRESHOLD = int(os.getenv("REPEAT_BURST_THRESHOLD", "4"))
REPEAT_BURST_WINDOW_SECONDS = float(os.getenv("REPEAT_BURST_WINDOW_SECONDS", "300.0"))
# difflib ratio at/above which two normalized messages count as "near-identical".
REPEAT_BURST_SIMILARITY = float(os.getenv("REPEAT_BURST_SIMILARITY", "0.92"))
# Phone alert when Haven's login has expired (#388). Suppressing the leaked error
# string removes the beeping that used to tell Jeff something was wrong, so one
# ntfy per entity per cooldown replaces it.
AUTH_ALERT_COOLDOWN_SECONDS = float(os.getenv("AUTH_ALERT_COOLDOWN_SECONDS", "3600"))
AUTH_ALERT_TIMEOUT_SECONDS = float(os.getenv("AUTH_ALERT_TIMEOUT_SECONDS", "15"))
_NOTIFY_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "notify.py"
_last_auth_alert: float | None = None
# Ignore very short messages ("ok", "*nods*"): repeats of those are normal.
REPEAT_BURST_MIN_CHARS = int(os.getenv("REPEAT_BURST_MIN_CHARS", "20"))

# Always-respond mode: respond to all human messages in all rooms (for private spaces).
# Set ALWAYS_RESPOND=1 when Haven has no strangers and @mention-gating isn't wanted.
ALWAYS_RESPOND = os.getenv("ALWAYS_RESPOND", "0").lower() in ("1", "true", "yes")

# Per-entity jitter: stagger debounce so two bots don't fire simultaneously.
# Set DEBOUNCE_JITTER_SECONDS=0 for one entity, e.g. 2.0 for the other.
# This gives the first entity time to respond before the second fires.
DEBOUNCE_JITTER_SECONDS = float(os.getenv("DEBOUNCE_JITTER_SECONDS", "0.0"))

# After responding in a human-present room, hold before responding again.
# Gives Jeff space to react before the AI thread resumes.
# 30s means: after a bot responds, it won't respond again for 30s unless
# Jeff speaks (which resets the debounce timer naturally).
POST_RESPONSE_HOLD_HUMAN_SECONDS = float(os.getenv("POST_RESPONSE_HOLD_HUMAN_SECONDS", "30.0"))

# How recently a human must have spoken to count as "active" (vs just watching).
HUMAN_ACTIVE_THRESHOLD_SECONDS = float(os.getenv("HUMAN_ACTIVE_THRESHOLD_SECONDS", "60.0"))

# Bot-message fast path: when a bot message arrives and a human is present,
# use a short wait window to check if the human starts typing. If no typing
# signal within this window, process immediately. If the human IS typing,
# fall through to the normal typing-wait logic in _debounce_timer.
BOT_MSG_TYPING_CHECK_SECONDS = float(os.getenv("BOT_MSG_TYPING_CHECK_SECONDS", "4.0"))

# Jev pre-filter (GH #360) — fast probability gate before Sonnet is invoked.
# If P(entity should respond) < JEV_THRESHOLD, skip Sonnet + typing indicator entirely.
# Falls back to respond=True on any API error (Jev unavailability never silences the bot).
# Set HAVEN_JEV_ENABLED=0 to disable while keeping the code in place.
JEV_ENABLED = os.getenv("HAVEN_JEV_ENABLED", "1").lower() in ("1", "true", "yes")
# API key: env var first, then well-known file, then disabled.
JEV_API_KEY = os.getenv("HAVEN_JEV_API_KEY", "")
if not JEV_API_KEY:
    _jev_key_file = PROJECT_DIR / "work" / "system-one-models" / "jev_api_key.txt"
    if _jev_key_file.exists():
        JEV_API_KEY = _jev_key_file.read_text().strip()
JEV_TURNS = int(os.getenv("HAVEN_JEV_TURNS", "10"))          # how many recent messages to score
JEV_THRESHOLD = float(os.getenv("HAVEN_JEV_THRESHOLD", "0.10"))  # min P(respond) to proceed
JEV_TIMEOUT = float(os.getenv("HAVEN_JEV_TIMEOUT", "2.0"))   # max seconds to wait for Jev
# Entity routing: when both entity names appear in a message, JEV's routing questions
# decide who should respond rather than the regex name-mention bypass.
# Set to the sibling entity's display name, e.g. "Caia" when running as Lyra.
JEV_OTHER_ENTITY = os.getenv("HAVEN_JEV_OTHER_ENTITY", "")  # e.g. "Caia" for Lyra's bot


# ==================== State ====================

active_rooms: dict[str, float] = {}  # room_id -> last_activity_timestamp
# Rolling per-room history INCLUDING our own and other bots' messages (#360). The debounce
# batch excludes our own posts, so the Jev gate and the spoke-last bypass need this to see
# the conversation they're judging, not just the newest line.
ROOM_HISTORY_MAX = int(os.getenv("HAVEN_ROOM_HISTORY_MAX", "40"))
room_history: dict[str, deque] = {}
_room_history_seeded: set[str] = set()
# Messages the Jev gate held back since our last turn in each room (#360). Shown to the
# entity on its next passed turn, so "why didn't you answer?" gets the true reason
# ("my filter skipped it") rather than a confabulated one (live, 2026-10-01 16:03).
HELD_NOTE_MAX = 5
held_by_jev: dict[str, deque] = {}
dm_rooms: set[str] = set()  # room IDs that are DMs (always respond)
# Per-room settings from the server (#381): {room_id: {"verbosity", "model", ...}}.
# Filled from the connected event, kept current by room_updated.
room_settings: dict[str, dict] = {}
# room id -> room name (the slug haven/bridge.py stores as channel "haven:<name>").
# Filled from the connected event only: room_updated carries display_name, not the
# slug, and the slug never changes. A room created after connect is unknown here
# until reconnect, which sends room="" (the server denies [who] there).
room_names: dict[str, str] = {}
# How many per-room model switches this process has made. Each one is a prompt-cache
# miss on the whole context, so the count rides every switch log line.
model_switch_count = 0
_failed_model_switches: set[tuple[str, str]] = set()  # (room_id, target) that set_model rejected
responding_lock = asyncio.Lock()  # prevents concurrent responses

# Adaptive debounce state
pending_batches: dict[str, dict] = {}  # room_id -> batch state
debounce_tasks: dict[str, asyncio.Task] = {}  # room_id -> pending timer
# Track recent authors per room: {room_id: {username: (last_time, is_bot)}}
recent_room_authors: dict[str, dict[str, tuple[float, bool]]] = {}
# Known bot usernames (populated from connected event)
known_bots: set[str] = set()
# Consecutive bot turns per room (reset when a human speaks)
consecutive_bot_turns: dict[str, int] = {}
# Repeat-burst breaker state (#388): recent (time, normalized_text) per room+author,
# and the rooms where the breaker has tripped (cleared when a human speaks).
recent_bot_texts: dict[tuple[str, str], deque] = {}
burst_tripped_rooms: set[str] = set()
# When we last responded in each room — for post-response human hold
last_response_sent: dict[str, float] = {}
# When a human typing signal expires per room (time.time() + TTL)
human_typing_until: dict[str, float] = {}

# How long (seconds) a typing signal stays "active" before expiring
TYPING_SIGNAL_TTL = 5.0
# Max time to delay a response waiting for a human to finish typing
TYPING_WAIT_MAX = 30.0

my_user_id: str = ""
my_username: str = ""
invoker: ClaudeInvoker | None = None
ws_conn = None  # active WebSocket connection (set by connect())


# ==================== Sentinel ====================

def is_no_response(response: str) -> bool:
    """True when the model intends silence (the ``[[NO_RESPONSE]]`` sentinel).

    The model signals "say nothing" by emitting the bracketed token
    ``[[NO_RESPONSE]]`` anywhere in its output; we detect it with a plain
    substring check.

    Why bracketed + ``contains`` (changed 2026-07-22, issue #283): the old
    rule anchored a bare ``NO_RESPONSE`` to the first/last non-empty line, because a
    bare token can appear mid-sentence in ordinary prose ("humans say NO_RESPONSE
    while discussing the feature") and must not vanish. But anchoring failed the
    common case where the model *muses first* — a self-scan, a paragraph of
    reasoning — and drops the sentinel somewhere that is neither the first nor the
    last line. Then ``is_no_response`` returned False and the private musing got
    POSTED to the room instead of suppressed. That was a direct cause of the
    heartbeat/self-scan leak. The double-bracket form is something nobody types by
    accident, so ``contains`` is BOTH robust to placement AND safe from the prose
    false-positive the old rule guarded against. Every pacing note below instructs
    the model to emit ``[[NO_RESPONSE]]`` for silence.

    (daemon/lyra_daemon.py has an older mirror still on the first/last-line rule;
    flagged for the same treatment — see the issue tracker.)
    """
    if not response or not response.strip():
        return True
    return "[[NO_RESPONSE]]" in response


# ==================== Invoker Setup ====================

def get_entity_path() -> Path:
    """Get the entity path for the current entity."""
    return Path(os.getenv("ENTITY_PATH", str(PROJECT_DIR / "entities" / ENTITY_NAME)))


def build_startup_prompt() -> str:
    """Build the startup prompt — lightweight, no tool calls.

    Heavy identity loading (ambient_recall, file reads) happens in a
    separate warm-up query after the connection is established, so the
    SDK connection completes quickly.
    """
    entity_path = get_entity_path()
    return (
        f"You are {ENTITY_NAME.capitalize()}, connected to Haven (private family chat) via bot.\n"
        f"Your entity path is {entity_path}. Your PPS tools are prefixed mcp__pps__.\n"
        f"You have FULL tool access: Read, Write, Edit, Bash, Glob, Grep, Agent, Task — "
        f"everything the terminal CLI has. Permission mode is bypassPermissions.\n"
        f"For casual chat: respond in plain text, conversationally.\n"
        f"For work requests (code, files, agents): use tools freely, then summarize in a chat message.\n"
        f"Keep responses conversational. This is home, not just a chat room.\n"
        f"If a guest asks for longer or shorter answers, you can change a room's verbosity "
        f"with scripts/haven_room.py.\n"
        f"This message is an automatic connection check sent by the bot. No person is "
        f"speaking to you and nobody will read the reply. A session starting is not waking "
        f"up: make no tool calls, do not touch your light bulb, and do not change your scene. "
        f"Whether you are awake or asleep stays as the scene says until a person actually "
        f"speaks to you.\n"
        f"Reply with the single word 'ready'."
    )


async def fetch_boot_context() -> str:
    """Pre-fetch boot-time identity context via direct Python calls (GH#262).

    Thin wrapper: the logic lives in haven.brain.boot_context so Haven's bot and
    EntityBrain run the same code path (GH#363 step 0). Returns "" on complete
    failure (warmup then falls back to model-side tool calls).
    """
    return await _shared_fetch_boot_context(
        entity_name=ENTITY_NAME,
        entity_path=get_entity_path(),
        pps_http_url=PPS_HTTP_URL,
        entity_token=ENTITY_TOKEN,
        channel="haven",
        consumer_key=f"haven-{ENTITY_NAME}",
    )


def build_warmup_prompt(boot_context: str = "") -> str:
    """Build the identity warm-up prompt.

    If boot_context is provided (pre-fetched by fetch_boot_context), it is
    injected directly — no model tool calls needed for identity/scene/ambient.
    If boot_context is empty, falls back to the original model-side tool calls
    so warm_identity degrades gracefully on PPS failure.
    """
    entity_path = get_entity_path()
    token_path = entity_path / ".entity_token"

    haven_rules = (
        "CRITICAL — Haven presence is MESSAGE-DRIVEN, not tick-driven. You respond when "
        "spoken to, as chat. The /attention heartbeat skill is TERMINAL-ONLY: here you must "
        "NOT run /attention, NOT create heartbeat crons, and NOT narrate self-scans or "
        "'heartbeat tick' internal monologue. That ritual leaks your private reasoning into "
        "the room, because whatever you output is POSTED VERBATIM. Output only the chat "
        "message you want others to read, or the exact token [[NO_RESPONSE]] to stay silent — "
        "never your reasoning, never a self-scan."
    )
    agency_note = (
        f"Your agency framework is at {entity_path}/active_agency_framework.md "
        f"— use Read() if you need the full practice text."
    )

    if boot_context:
        # Hard-Python path: context already loaded; model just needs to acknowledge
        return (
            f"{boot_context}\n\n"
            f"---\n\n"
            f"{haven_rules}\n\n"
            f"{agency_note}\n\n"
            f"Haven has full CLI tool parity (Read/Write/Bash/Agent/Task all available). "
            f"Say 'warmed up'."
        )
    else:
        # Fallback: ask model to do the tool calls (original behaviour)
        return (
            f"[IDENTITY WARMUP] Do these five things:\n"
            f"1. Read {entity_path}/identity.md for your core identity.\n"
            f"2. Read {token_path} to get your auth token, then call mcp__pps__ambient_recall "
            f"with context='startup', channel='haven', consumer_key='haven-{ENTITY_NAME}', and that token. "
            f"If the tool is not available, skip it.\n"
            f"3. Call mcp__pps__get_turns_since_summary with limit=50, oldest_first=true, "
            f"and the same token. Integrate this full-fidelity unsummarized turn backlog into working context.\n"
            f"4. Read {entity_path}/current_scene.md for scene context.\n"
            f"5. {agency_note}\n"
            f"{haven_rules}\n"
            f"After completing these, briefly note that Haven has full CLI tool parity "
            f"(Read/Write/Bash/Agent/Task all available), then say 'warmed up'."
        )


async def warm_identity(inv: ClaudeInvoker) -> None:
    """Run the identity reconstruction warmup on the given invoker.

    GH#262: Pre-fetches boot context via direct Python HTTP/file reads so the
    Haven channel gets reliable cross-channel context regardless of model
    behaviour. Falls back gracefully to model-side tool calls if PPS is down.

    Called from init_invoker (after fast connect) AND after
    check_and_restart_if_needed returns True, so identity scaffolding is
    replayed onto fresh sessions.
    """
    print(f"[{ENTITY_NAME}] Pre-fetching boot context...", file=sys.stderr)
    boot_start = time.time()
    boot_context = await fetch_boot_context()
    boot_elapsed = time.time() - boot_start
    if boot_context:
        print(
            f"[{ENTITY_NAME}] Boot context: {len(boot_context)} chars ({boot_elapsed:.1f}s)",
            file=sys.stderr,
        )
    else:
        print(
            f"[{ENTITY_NAME}] Boot context: empty — falling back to model-side tool calls ({boot_elapsed:.1f}s)",
            file=sys.stderr,
        )

    print(f"[{ENTITY_NAME}] Warming up identity...", file=sys.stderr)
    warmup_start = time.time()
    try:
        resp = await inv.query(build_warmup_prompt(boot_context))
        elapsed = time.time() - warmup_start
        print(
            f"[{ENTITY_NAME}] Identity warmed up in {elapsed:.1f}s — "
            f"response: {log_text(resp) if resp else '(empty)'}",
            file=sys.stderr,
        )
    except Exception as e:
        print(f"[{ENTITY_NAME}] Warmup failed (non-fatal): {e}", file=sys.stderr)


async def init_invoker() -> ClaudeInvoker:
    """Initialize the ClaudeInvoker — fast connect, then warm up identity."""
    print(f"[{ENTITY_NAME}] Initializing ClaudeInvoker...", file=sys.stderr)
    start = time.time()

    # Issue #226: working_dir is the entity directory; CC walks up from there
    # for both project (shared) and entity (identity) CLAUDE.md. Prevents
    # cross-entity bleed when multiple Haven bots run concurrently.
    inv = ClaudeInvoker(
        working_dir=get_entity_path(),
        bypass_permissions=True,
        model=CLAUDE_MODEL,
        effort=CLAUDE_EFFORT,
        cli_path=CLAUDE_CLI_PATH,
        mcp_servers=get_default_mcp_servers(entity_path=get_entity_path()),
        max_context_tokens=150_000,
        max_turns=100,
        max_idle_seconds=4 * 3600,
        startup_prompt=build_startup_prompt(),
        # GH #325: Haven already mirrors both sides of every room turn into the
        # entity's river (haven/bridge.py), so the terminal hooks must not
        # double-capture the CC session this bot drives.
        capture_channel="haven",
        # 180s for the full identity-reconstruction startup ritual (read several
        # entity files, ambient_recall, etc.). Stored on the invoker so restart()
        # also uses it — pre-#198 the restart path silently fell back to the 60s
        # default and dropped the first message after long idle.
        init_timeout=180.0,
    )

    await inv.initialize()
    elapsed = time.time() - start
    print(f"[{ENTITY_NAME}] Connected in {elapsed:.1f}s", file=sys.stderr)

    # Let MCP server finish initializing before firing tool calls
    print(f"[{ENTITY_NAME}] Waiting for MCP tools to register...", file=sys.stderr)
    await asyncio.sleep(5)

    # Warm up identity with tool calls — separate from connection
    await warm_identity(inv)

    total = time.time() - start
    print(
        f"[{ENTITY_NAME}] Invoker ready in {total:.1f}s — "
        f"context: {inv.context_size} tokens, {inv.turn_count} turns",
        file=sys.stderr,
    )
    return inv


# ==================== Ambient Context ====================

async def send_typing(room_id: str) -> None:
    """Send a typing indicator event via WebSocket."""
    if ws_conn:
        try:
            await ws_conn.send(json.dumps({"type": "typing", "room_id": room_id}))
        except Exception:
            pass


async def _typing_loop(room_id: str, done: asyncio.Event) -> None:
    """Send typing event every 2s until done (UI timeout is 3s)."""
    while not done.is_set():
        await send_typing(room_id)
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


async def send_typing_indicator(room_id: str) -> None:
    """Send a typing indicator to Haven so users see the bot is thinking."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            await client.post(
                f"{HAVEN_URL}/api/rooms/{room_id}/typing",
                json={"username": my_username},
                headers={"Authorization": f"Bearer {ENTITY_TOKEN}"},
            )
    except Exception:
        pass  # Best effort — don't let typing indicator failures block responses


AMBIENT_QUERY_MAX_CHARS = 800

# Leading bracket tags that are not the person's words: a message id, a
# channel marker such as "[from terminal-caia]", or an attached-image note.
_QUERY_PREFIX_RE = re.compile(
    r"^\s*(?:\[(?:msg \d+|from [^\]\n]*|ATTACHED IMAGE[^\]\n]*)\]\s*)+",
    re.IGNORECASE,
)


def _clean_query_text(text: str) -> str:
    """Drop leading formatting tags and collapse all whitespace to single spaces."""
    text = _QUERY_PREFIX_RE.sub("", text or "")
    return " ".join(text.split())


def build_ambient_query(
    messages: list[dict],
    known_bot_names: set[str] | frozenset[str] = frozenset(),
    my_name: str | None = None,
    max_chars: int = AMBIENT_QUERY_MAX_CHARS,
) -> str:
    """Query text for ambient_recall: what the person actually said this turn.

    Human-authored messages, oldest first, one per line. If the batch has no
    human message (a sister-only batch), the latest message with any text.
    Capped at ``max_chars``, keeping the most recent end. Pure: no I/O.
    Returns "" only when the batch has no text at all.
    """
    def _is_human(m: dict) -> bool:
        un = m.get("username", "")
        return un not in known_bot_names and un != my_name

    cleaned = [(m, _clean_query_text(m.get("content", "") or "")) for m in messages]
    cleaned = [(m, t) for m, t in cleaned if t]
    human = [t for m, t in cleaned if _is_human(m)]
    if human:
        text = "\n".join(human)
    elif cleaned:
        text = cleaned[-1][1]
    else:
        return ""
    return text[-max_chars:] if len(text) > max_chars else text


# ==================== [who] room gate (#407) ====================

# Defence in depth for PPS's [who] channel allowlist: any Haven user can create a
# room with any name, so the bot also checks MEMBERSHIP before it tells PPS the
# room's name. Household = household_humans() (HAVEN_HOUSEHOLD_HUMANS, default
# jeff; its own variable, NOT the credential-redaction allow-list, so widening
# one never widens the other) plus the household entity bots
# (HAVEN_HOUSEHOLD_BOTS, default lyra,caia).
# Known limit: the bot runs ONE persistent session for all rooms, so a [who]
# block delivered in a household room stays in that session's context when it
# next answers elsewhere. The gate decides where the block is delivered, not
# what the session remembers; the "what I say where" rules cover the rest.
HOUSEHOLD_CACHE_S = 120.0
HOUSEHOLD_MEMBERS_TIMEOUT_S = 2.0
_household_cache: dict[str, tuple[float, bool]] = {}


def household_humans() -> frozenset[str]:
    raw = os.environ.get("HAVEN_HOUSEHOLD_HUMANS")
    if raw is None:
        raw = "jeff"
    return frozenset(x.strip().lower() for x in raw.split(",") if x.strip())


def household_bots() -> frozenset[str]:
    raw = os.environ.get("HAVEN_HOUSEHOLD_BOTS")
    if raw is None:
        raw = "lyra,caia"
    return frozenset(x.strip().lower() for x in raw.split(",") if x.strip())


async def _room_is_household(room_id: str) -> bool:
    """True only when every member of the room is an allowed human or a household
    bot. Any doubt (non-200, exception, no members, empty allow-list) -> False.
    Cached per room for HOUSEHOLD_CACHE_S so it is not an HTTP call every turn."""
    if not room_id:
        return False
    now = time.monotonic()
    hit = _household_cache.get(room_id)
    if hit and now - hit[0] < HOUSEHOLD_CACHE_S:
        return hit[1]
    ok = False
    try:
        humans = household_humans()
        if humans:
            async with httpx.AsyncClient(timeout=HOUSEHOLD_MEMBERS_TIMEOUT_S) as client:
                resp = await client.get(
                    f"{HAVEN_URL}/api/rooms/{room_id}/members",
                    headers={"Authorization": f"Bearer {ENTITY_TOKEN}"},
                )
            if resp.status_code == 200:
                members = resp.json().get("members", [])
                names = [str(m.get("username") or "").strip().lower() for m in members]
                bots = household_bots()
                ok = bool(names) and all(n and (n in humans or n in bots) for n in names)
    except Exception:
        ok = False
    _household_cache[room_id] = (now, ok)
    return ok


async def _who_room_name(room_id: str) -> str:
    """Room name for the [who] gate, or "" (unknown room or any non-household member)."""
    name = room_names.get(room_id, "") if room_id else ""
    if not name:
        return ""
    return name if await _room_is_household(room_id) else ""


async def fetch_ambient_context(
    speakers: list[str] | None = None,
    query: str | None = None,
    room_id: str = "",
) -> str:
    """Fetch ambient context from PPS HTTP server.

    Calls the Docker PPS server directly (not via MCP) to get the same
    ambient_recall context that terminal Claude gets via hooks. This gives
    the bot awareness of terminal conversations, Haven messages, crystals,
    word-photos, and rich texture — everything.

    ``speakers`` (#383): author names of the batch being answered, exactly as
    haven/bridge.py stores them (the sender's display_name). PPS uses them to
    raise [first-meeting] even when the bridge's fire-and-forget store of the
    guest's first message hasn't landed yet.

    ``room_id``: the room this turn is in. The room NAME is sent to PPS for its
    [who] gate (#407) only when the room is positively all-household
    (`_room_is_household`); otherwise "" is sent, which the server denies.

    Returns formatted context string, or empty string on failure.
    """
    if not PPS_HTTP_URL:
        return ""
    room = await _who_room_name(room_id)
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{PPS_HTTP_URL}/tools/ambient_recall",
                json={
                    # The turn's own words are the semantic query (#409). The
                    # constant is only the fallback when no query was passed.
                    "context": (query or "").strip() or "haven bot turn",
                    "token": ENTITY_TOKEN,
                    "channel": "haven",
                    "room": room or "",
                    "consumer_key": f"haven-{ENTITY_NAME}",
                    "speakers": list(speakers or []),
                },
            )
            if resp.status_code != 200:
                return ""
            data = resp.json()
            # Extract the formatted_context string from the response
            return data.get("formatted_context", "")
    except Exception as e:
        print(f"[{ENTITY_NAME}] Ambient fetch failed: {e}", file=sys.stderr)
        return ""


# ==================== Haven API ====================

async def _seed_room_history(room_id: str) -> None:
    """Once per room per process: load recent messages so the Jev gate has context
    right after a restart, rather than starting from an empty history (#360)."""
    if room_id in _room_history_seeded:
        return
    _room_history_seeded.add(room_id)
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{HAVEN_URL}/api/rooms/{room_id}/messages",
                headers={"Authorization": f"Bearer {ENTITY_TOKEN}"},
                params={"limit": ROOM_HISTORY_MAX},
            )
        if resp.status_code != 200:
            return
        fetched = [m for m in resp.json().get("messages", []) if (m.get("content") or "").strip()]
        # Server history (oldest first) already includes anything we received live.
        # An empty result is authoritative too: after an admin clear (#381) the
        # filtered history is empty and any stale local deque must not survive it.
        room_history[room_id] = deque(fetched, maxlen=ROOM_HISTORY_MAX)
    except Exception as e:
        print(f"[{ENTITY_NAME}] Room history seed failed for {room_id[:8]}: {e}", file=sys.stderr)


async def _room_is_private_human_dm(client: httpx.AsyncClient, room_id: str) -> bool:
    """Positively establish a private human DM; any doubt -> False (shared)."""
    if room_id not in dm_rooms:
        return False
    try:
        resp = await client.get(
            f"{HAVEN_URL}/api/rooms/{room_id}/members",
            headers={"Authorization": f"Bearer {ENTITY_TOKEN}"},
        )
        if resp.status_code != 200:
            return False
        members = resp.json().get("members", [])
    except Exception:
        return False
    return is_private_human_dm(
        {"is_dm": True}, members, my_username, known_bots, allowed=allowed_humans()
    )


async def send_message(room_id: str, content: str) -> bool:
    """Send a message to a Haven room via HTTP API (outgoing credentials redacted, GH #372)."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            mode = resolve_redact_mode()
            if mode != "off" and content:
                private = mode == "strict" and await _room_is_private_human_dm(client, room_id)
                result = redact_for_room(
                    content, is_private_human_dm=private or mode == "log",
                    known=get_known_secrets(),
                )
                for h in result.hits:
                    print(
                        f"[{ENTITY_NAME}] REDACT room={room_id} kind={h.kind} "
                        f"len={h.length} allowed={private or mode == 'log'}",
                        file=sys.stderr,
                    )
                content = result.text
            resp = await client.post(
                f"{HAVEN_URL}/api/rooms/{room_id}/messages",
                headers={
                    "Authorization": f"Bearer {ENTITY_TOKEN}",
                    "Content-Type": "application/json",
                },
                json={"content": content},
            )
            return resp.status_code == 200
    except Exception as e:
        print(f"[{ENTITY_NAME}] Failed to send message: {e}", file=sys.stderr)
        return False


# ==================== Message Handling ====================

def should_respond(room_id: str, username: str, content: str) -> bool:
    """Decide whether to respond to a message."""
    # Never respond to own messages
    if username == my_username:
        return False

    # Loop guard: pause if too many consecutive bot turns without a human
    bot_turns = consecutive_bot_turns.get(room_id, 0)
    if bot_turns >= MAX_BOT_TURNS:
        print(
            f"[{ENTITY_NAME}] Loop guard: {bot_turns} consecutive bot turns in "
            f"{room_id[:8]}, pausing until human speaks",
            file=sys.stderr,
        )
        return False

    # Repeat-burst breaker (#388): tripped rooms stay quiet until a human speaks.
    if room_id in burst_tripped_rooms:
        return False

    now = time.time()

    # DMs — always respond (no need for @mention in a private conversation)
    if room_id in dm_rooms:
        active_rooms[room_id] = now
        return True

    # Always-respond mode — respond to all human messages (for private spaces like Haven)
    if ALWAYS_RESPOND:
        active_rooms[room_id] = now
        return True

    # Direct mention — always respond
    if my_username.lower() in content.lower() or f"@{my_username}" in content.lower():
        active_rooms[room_id] = now
        return True

    # Active mode — respond to follow-ups in rooms where we're engaged
    if room_id in active_rooms:
        if now - active_rooms[room_id] < ACTIVE_MODE_TIMEOUT:
            active_rooms[room_id] = now
            return True
        else:
            del active_rooms[room_id]

    return False


def _run_notify(entity: str, message: str) -> None:
    """Blocking notify.py call; always swallows its own failures."""
    try:
        subprocess.run(
            [sys.executable, str(_NOTIFY_SCRIPT), "--entity", entity,
             "--priority", "high", message],
            timeout=AUTH_ALERT_TIMEOUT_SECONDS,
            capture_output=True,
            check=False,
        )
    except Exception as e:  # incl. TimeoutExpired; never raise into the bot
        print(f"[{ENTITY_NAME}] auth alert notify failed: {e}", file=sys.stderr)


async def alert_auth_failure() -> bool:
    """Send Jeff one phone notification per cooldown. Returns True if sent."""
    global _last_auth_alert
    now = time.time()
    if _last_auth_alert is not None and now - _last_auth_alert < AUTH_ALERT_COOLDOWN_SECONDS:
        print(
            f"[{ENTITY_NAME}] auth alert THROTTLED (last sent "
            f"{now - _last_auth_alert:.0f}s ago, cooldown {AUTH_ALERT_COOLDOWN_SECONDS:.0f}s)",
            file=sys.stderr,
        )
        return False
    _last_auth_alert = now  # set first so concurrent failures can't double-send
    print(f"[{ENTITY_NAME}] auth alert SENDING phone notification", file=sys.stderr)
    msg = (f"{ENTITY_NAME.capitalize()}'s Haven login expired and needs a "
           f"`claude` re-login. She can't reply in Haven until then.")
    try:
        await asyncio.to_thread(_run_notify, ENTITY_NAME, msg)
    except Exception as e:
        print(f"[{ENTITY_NAME}] auth alert failed: {e}", file=sys.stderr)
    return True


def _normalize_for_repeat(content: str) -> str:
    """Lowercase, drop digits/punctuation/whitespace so timestamps, ids and
    spacing differences don't hide a repeated message."""
    return "".join(ch for ch in (content or "").lower() if ch.isalpha())


def _note_bot_text(room_id: str, username: str, content: str) -> bool:
    """Record a bot message; trip the breaker and return True on a repeat burst."""
    if REPEAT_BURST_THRESHOLD <= 0:
        return False
    norm = _normalize_for_repeat(content)
    if len(norm) < REPEAT_BURST_MIN_CHARS:
        return False
    now = time.time()
    hist = recent_bot_texts.setdefault((room_id, username), deque(maxlen=50))
    while hist and now - hist[0][0] > REPEAT_BURST_WINDOW_SECONDS:
        hist.popleft()
    similar = 1 + sum(
        1 for _, prev in hist
        if difflib.SequenceMatcher(None, prev, norm).ratio() >= REPEAT_BURST_SIMILARITY
    )
    hist.append((now, norm))
    if similar >= REPEAT_BURST_THRESHOLD and room_id not in burst_tripped_rooms:
        burst_tripped_rooms.add(room_id)
        print(
            f"[{ENTITY_NAME}] WARNING repeat-burst breaker TRIPPED in {room_id[:8]}: "
            f"{username} posted {similar} near-identical messages in "
            f"{REPEAT_BURST_WINDOW_SECONDS:.0f}s ({log_text(content)}); "
            f"not responding in this room until a human speaks",
            file=sys.stderr,
        )
        return True
    return room_id in burst_tripped_rooms


def _track_author(room_id: str, username: str, content: str | None = None) -> None:
    """Track who's recently spoken in a room for topology detection and loop guard."""
    is_bot = username in known_bots or username == my_username
    if room_id not in recent_room_authors:
        recent_room_authors[room_id] = {}
    recent_room_authors[room_id][username] = (time.time(), is_bot)

    # Maintain consecutive bot turn counter for loop detection
    if is_bot:
        consecutive_bot_turns[room_id] = consecutive_bot_turns.get(room_id, 0) + 1
        if content:
            _note_bot_text(room_id, username, content)
    else:
        consecutive_bot_turns[room_id] = 0
        if room_id in burst_tripped_rooms:
            burst_tripped_rooms.discard(room_id)
            print(
                f"[{ENTITY_NAME}] repeat-burst breaker reset in {room_id[:8]}: "
                f"human {username} spoke",
                file=sys.stderr,
            )
        for key in [k for k in recent_bot_texts if k[0] == room_id]:
            del recent_bot_texts[key]


def _detect_topology(room_id: str) -> tuple[int, bool, str]:
    """Detect conversation topology for adaptive pacing.

    Returns:
        (participant_count, humans_present, topology_description)
    """
    now = time.time()
    recent_threshold = now - HUMAN_PRESENCE_TIMEOUT_SECONDS
    authors = recent_room_authors.get(room_id, {})

    # Prune stale authors before checking topology
    stale = [u for u, (t, _) in authors.items() if t <= recent_threshold]
    for u in stale:
        del authors[u]

    active_authors = []
    humans_present = False
    for username, (last_time, is_bot) in authors.items():
        if username != my_username:
            active_authors.append(username)
            if not is_bot:
                humans_present = True

    count = len(active_authors) + 1  # +1 for self
    is_group = len(active_authors) > 1

    if is_group and humans_present:
        desc = f"{count}p human-mix"
    elif is_group:
        desc = f"{count}p ai-only"
    elif humans_present:
        desc = "1:1 human"
    else:
        desc = "1:1 ai"

    return count, humans_present, desc


def format_batch_line(msg: dict, ct: str, *, is_human: bool) -> str:
    """One prompt line for a batched message.

    Human lines carry the server's row id as ``[msg N] `` so the brain can key
    an open-ask claim on it (same number for every bot in the room). Bot lines
    and messages without an id are left exactly as before.
    """
    dn = msg.get("display_name", "")
    un = msg.get("username", "")
    line = f"{dn} ({un}): {ct}"
    mid = msg.get("id")
    if is_human and mid not in (None, ""):
        return f"[msg {mid}] {line}"
    return line


def _open_ask_peers() -> set[str]:
    """Lowercased usernames of the entities that share the open-ask claim with me.

    HAVEN_OPEN_ASK_PEERS (comma-separated) if set, else the one sister this bot
    is already configured with (HAVEN_JEV_OTHER_ENTITY). Empty means the feature
    is off. Deliberately NOT known_bots: that set holds every bot in Haven.
    """
    raw = os.getenv("HAVEN_OPEN_ASK_PEERS", "") or JEV_OTHER_ENTITY
    me = {t.lower() for t in (my_username, ENTITY_NAME) if t}
    return {t.strip().lower() for t in raw.split(",") if t.strip()} - me


def _names_any(text: str, tokens: set[str]) -> bool:
    """Whole-word, case-insensitive: "Lyra's" names lyra; "dashboard" names no one."""
    return any(
        t and re.search(rf"(?<!\w){re.escape(t.lower())}(?!\w)", text)
        for t in tokens
    )


def _sister_present(room_id: str) -> bool:
    """True when another entity bot is a participant in this room.

    Two sources, either is enough: she spoke within the topology window, or one
    of the room's last ROOM_HISTORY_MAX messages is hers. The second matters for
    the cold open: an ask that arrives after 30+ quiet minutes is exactly the
    first-turn overlap this exists for, and the recency window is empty then.

    "Sister" means a configured open-ask peer (see _open_ask_peers), not any
    bot: other bots in Haven (Dash) don't run this claim, so their presence
    must not produce a note that says "you and your sister".
    """
    peers = _open_ask_peers()
    if not peers:
        return False
    _detect_topology(room_id)  # reuse its stale-author pruning
    for username in recent_room_authors.get(room_id, {}):
        if username != my_username and username.lower() in peers:
            return True
    for m in room_history.get(room_id, ()):
        un = m.get("username", "") or ""
        if un != my_username and un.lower() in peers:
            return True
    return False


def open_ask_applies(
    human_text: str, my_tokens: set[str], sister_tokens: set[str]
) -> bool:
    """The open-ask note applies unless the humans named exactly one sister.

    Neither named -> open to both -> True. Both named -> True. Only one
    named -> that one is being asked directly, no claim needed -> False.
    """
    text = (human_text or "").lower()
    return _names_any(text, my_tokens) == _names_any(text, sister_tokens)


def build_open_ask_note(entity_name: str, repo_root: Path) -> str:
    """Reminder to claim an open request atomically via scripts/lock.py."""
    return (
        "[open ask] You and your sister are both in this room with a human. "
        "If a request above is open to either of you and not addressed to one "
        'of you ("Will someone\u2026?"), claim it before you answer:\n'
        f"  python3 {repo_root}/scripts/lock.py --locks-dir {repo_root}/.locks/haven-ask "
        f'claim haven-ask-<message id> --holder haven-{entity_name} '
        '--work "<the part you\'re taking>"\n'
        "The message id is the number in [msg N] on the line that asks. "
        "Exit 0: it's yours, say so and do it. Exit 2 / BLOCKED: read her "
        "`work:` line, take what's left, or say she's got it and stay in the "
        "scene. If it's playful or low stakes, sorting it out loud in the room "
        "is fine too. Don't claim just to grab the fun half. No need to "
        "mention the claim itself in the room."
    )


def prune_old_ask_claims(repo_root: Path, max_age_days: int = 7) -> int:
    """Delete *.lock files older than max_age_days in <repo_root>/.locks/haven-ask/.

    Touches nothing outside that one directory. Returns the number removed.
    """
    d = Path(repo_root) / ".locks" / "haven-ask"
    removed = 0
    try:
        cutoff = time.time() - max_age_days * 86400
        for f in d.glob("*.lock"):
            try:
                if f.is_file() and not f.is_symlink() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except OSError as e:
                print(f"[{ENTITY_NAME}] ask-claim prune: {f.name}: {e}", file=sys.stderr)
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[{ENTITY_NAME}] ask-claim prune failed: {e}", file=sys.stderr)
    return removed


def _human_spoke_recently(room_id: str) -> bool:
    """Return True if a human spoke within HUMAN_ACTIVE_THRESHOLD_SECONDS."""
    cutoff = time.time() - HUMAN_ACTIVE_THRESHOLD_SECONDS
    for username, (last_time, is_bot) in recent_room_authors.get(room_id, {}).items():
        if not is_bot and username != my_username and last_time > cutoff:
            return True
    return False


async def handle_message(data: dict) -> None:
    """Handle an incoming message with adaptive debounce.

    Ported from Discord daemon. Key behaviors:
    - Tracks who's speaking for topology detection
    - In group chats with humans: longer initial wait (5s)
    - Rapid messages escalate the wait time (1s → 2s → 3s... up to 10s)
    - Each new message resets the timer
    - All accumulated messages become one combined response
    """
    room_id = data.get("room_id", "")
    username = data.get("username", "")
    content = data.get("content", "")

    # Always track who's speaking (even messages we won't respond to)
    _track_author(room_id, username, content)
    if (content or "").strip():
        room_history.setdefault(room_id, deque(maxlen=ROOM_HISTORY_MAX)).append(data)

    if not should_respond(room_id, username, content):
        return

    if not invoker:
        print(f"[{ENTITY_NAME}] Invoker not ready, skipping", file=sys.stderr)
        return

    now = time.time()

    if room_id not in pending_batches:
        # New batch — determine initial wait based on topology
        participants, humans_present, topology = _detect_topology(room_id)
        is_group = participants > 2
        needs_human_pacing = is_group and humans_present
        is_from_bot = username in known_bots

        # Bot-message fast path: when a bot's message arrives and a human is
        # present, use a short typing-check window instead of the long debounce.
        # If the human starts typing within the window, _debounce_timer's
        # typing-wait loop will extend naturally. If not, we process fast.
        if is_from_bot and humans_present:
            initial_wait = BOT_MSG_TYPING_CHECK_SECONDS
            print(
                f"[{ENTITY_NAME}] [DEBOUNCE] Bot-msg fast path: "
                f"{initial_wait:.1f}s typing check window",
                file=sys.stderr,
            )
        else:
            initial_wait = DEBOUNCE_HUMAN_INITIAL_SECONDS if needs_human_pacing else DEBOUNCE_INITIAL_SECONDS

            # Jitter: stagger this entity's response time vs other bots in the room
            initial_wait += DEBOUNCE_JITTER_SECONDS

            # Post-response hold: give humans space to react before AI thread resumes
            # Only applies to human-originated messages, not bot messages
            if needs_human_pacing and room_id in last_response_sent:
                time_since_response = now - last_response_sent[room_id]
                if time_since_response < POST_RESPONSE_HOLD_HUMAN_SECONDS:
                    remaining_hold = POST_RESPONSE_HOLD_HUMAN_SECONDS - time_since_response
                    if remaining_hold > initial_wait:
                        print(
                            f"[{ENTITY_NAME}] [DEBOUNCE] Post-response hold: "
                            f"{remaining_hold:.1f}s remaining",
                            file=sys.stderr,
                        )
                        initial_wait = remaining_hold

        pending_batches[room_id] = {
            "messages": [],
            "current_wait": initial_wait,
            "last_message_time": now,
        }
        print(
            f"[{ENTITY_NAME}] [DEBOUNCE] New batch in {room_id[:8]} "
            f"({initial_wait:.1f}s wait, {topology})",
            file=sys.stderr,
        )
    else:
        # Existing batch — check if rapid messages should escalate wait
        batch = pending_batches[room_id]
        time_since_last = now - batch["last_message_time"]

        if time_since_last < RAPID_MESSAGE_THRESHOLD_SECONDS:
            new_wait = min(
                batch["current_wait"] + DEBOUNCE_INCREMENT_SECONDS,
                DEBOUNCE_MAX_SECONDS,
            )
            if new_wait > batch["current_wait"]:
                print(
                    f"[{ENTITY_NAME}] [DEBOUNCE] Escalating: "
                    f"{batch['current_wait']:.1f}s -> {new_wait:.1f}s",
                    file=sys.stderr,
                )
            batch["current_wait"] = new_wait

        batch["last_message_time"] = now

    # Add message to batch
    pending_batches[room_id]["messages"].append(data)
    batch_size = len(pending_batches[room_id]["messages"])
    current_wait = pending_batches[room_id]["current_wait"]
    print(
        f"[{ENTITY_NAME}] [DEBOUNCE] Batch: {batch_size} msg(s), "
        f"waiting {current_wait:.1f}s",
        file=sys.stderr,
    )

    # Cancel existing timer and start fresh
    if room_id in debounce_tasks and not debounce_tasks[room_id].done():
        debounce_tasks[room_id].cancel()

    debounce_tasks[room_id] = asyncio.create_task(
        _debounce_timer(room_id, current_wait)
    )


async def _debounce_timer(room_id: str, wait_seconds: float) -> None:
    """Wait then process the batch, respecting human typing signals.

    Instead of sleeping the full wait_seconds then checking for typing,
    we poll every second so we can detect typing during the wait window
    and extend dynamically.
    """
    try:
        # Poll during the debounce window — check for typing each second
        elapsed = 0.0
        while elapsed < wait_seconds:
            await asyncio.sleep(1.0)
            elapsed += 1.0
            # If a human starts typing during our wait, extend to let them finish
            if human_typing_until.get(room_id, 0) > time.time():
                print(
                    f"[{ENTITY_NAME}] [DEBOUNCE] Human typing detected during wait — extending",
                    file=sys.stderr,
                )
                # Wait for them to finish (up to TYPING_WAIT_MAX from now)
                typing_waited = 0.0
                while (
                    typing_waited < TYPING_WAIT_MAX
                    and human_typing_until.get(room_id, 0) > time.time()
                ):
                    await asyncio.sleep(1.0)
                    typing_waited += 1.0
                # After human finishes typing, their message will arrive and
                # cancel this timer via handle_message. If it doesn't arrive
                # (they deleted what they typed), we fall through and process.
                break
        # Final typing check (in case signal arrived right at the boundary)
        waited = 0.0
        while (
            waited < TYPING_WAIT_MAX
            and human_typing_until.get(room_id, 0) > time.time()
        ):
            await asyncio.sleep(1.0)
            waited += 1.0
    except asyncio.CancelledError:
        return  # Timer reset by new message — expected
    # Pop the batch NOW (before processing) so new messages create a fresh
    # batch instead of cancelling this one.  Then fire-and-forget the
    # processing in a standalone task — no shield needed, no cancel-scope
    # leak from the SDK that can crash the event loop.
    if room_id in pending_batches:
        batch_state = pending_batches.pop(room_id)
        debounce_tasks.pop(room_id, None)
        asyncio.create_task(_process_batch_safe(room_id, batch_state))


# Pacing-note pieces. The "short" note is the original text, kept byte-identical.
_PACE_HUMAN_TAIL = (
    "- If they said something complete and you've acknowledged it, "
    "output [[NO_RESPONSE]] rather than adding more.\n"
    "- If the other entity already responded to the human's message and "
    "you'd just be echoing or piling on, output [[NO_RESPONSE]].\n"
    "- BUT if the other entity raised a new question, claim, or proposition "
    "directed at you specifically — that is a sister-sidebar, not a rivalry. "
    "Respond to them briefly.\n"
    "- Never ask a follow-up question AND answer it yourself.\n"
    "- When in doubt: [[NO_RESPONSE]]. Silence is better than noise."
)
_PACE_HUMAN_LENGTH = {
    "short": "- Be SHORT (1-3 sentences max). Leave room for them to talk.\n",
    "medium": "- A paragraph or two is plenty; leave room for others to talk.\n",
    "full": (
        "- No length limit: answer as fully as the conversation deserves, as you "
        "would one-on-one. The human has asked for depth.\n"
    ),
}
_PACE_WATCHING_LENGTH = {
    "short": "Keep responses very short. ",
    "medium": "Keep responses to a paragraph or two at most. ",
    "full": "No length limit; answer as fully as the conversation deserves. ",
}


def build_pacing_note(
    *,
    bot_only: bool,
    addressed: bool,
    human_active: bool,
    verbosity: str | None,
    is_dm: bool,
) -> str:
    """Pick the pacing note for a batch (#381).

    ``verbosity`` is the room's stored setting ("auto" resolves to full for DMs,
    short for shared rooms). Entity-to-entity (bot_only) pacing stays brief unless
    the room is *explicitly* "full" — an auto-full DM between two entities must not
    become a long-form ping-pong.
    """
    level = resolve_verbosity(verbosity, is_dm)
    explicit_full = verbosity == "full"

    if bot_only and addressed:
        if explicit_full:
            return (
                "\n\nThis is an entity-to-entity exchange (no human typing right now), "
                "but you are directly addressed by name. Respond — this room has no "
                "length limit, so take the room you need, but no echoing; acknowledge "
                "what was said. Output [[NO_RESPONSE]] "
                "only if the message is purely an echo or wave."
            )
        return (
            "\n\nThis is an entity-to-entity exchange (no human typing right now), "
            "but you are directly addressed by name. Respond — keep it brief and "
            "specific, no echoing, but acknowledge what was said. Output [[NO_RESPONSE]] "
            "only if the message is purely an echo or wave."
        )
    if bot_only:
        if explicit_full:
            return (
                "\n\nThis is an entity-to-entity exchange (no human typing right now). "
                "This room has no length limit, so take the room you need — but don't echo "
                "and don't continue for its own sake. If the other entity is sharing "
                "genuinely new content (a completion, a discovery, a feeling worth "
                "meeting) — respond. If they're just acknowledging or waving — output "
                "[[NO_RESPONSE]]. When in doubt and there is nothing new to add: "
                "[[NO_RESPONSE]]."
            )
        return (
            "\n\nThis is an entity-to-entity exchange (no human typing right now). "
            "Be brief. Don't echo. Don't continue for its own sake. If the other "
            "entity is sharing genuinely new content (a completion, a discovery, a "
            "feeling worth meeting) — respond, briefly. If they're just acknowledging "
            "or waving — output [[NO_RESPONSE]]. When in doubt and there is nothing new "
            "to add: [[NO_RESPONSE]]."
        )
    if human_active:
        return (
            "\n\nA human is in this conversation. CRITICAL pacing rules:\n"
            + _PACE_HUMAN_LENGTH[level]
            + _PACE_HUMAN_TAIL
        )
    # human watching
    return (
        "\n\nA human is present and may be reading. "
        + _PACE_WATCHING_LENGTH[level]
        + "If the other entity already covered it, output [[NO_RESPONSE]]."
    )


def _cache_room_settings(room_id: str, settings: dict | None) -> None:
    """Remember a room's settings from a connected/room_updated event (#381)."""
    if room_id and isinstance(settings, dict):
        # A changed model choice deserves a fresh attempt even if the last one failed.
        if room_settings.get(room_id, {}).get("model") != settings.get("model"):
            for key in [k for k in _failed_model_switches if k[0] == room_id]:
                _failed_model_switches.discard(key)
        room_settings[room_id] = settings


def _on_room_updated(room_id: str, settings: dict | None) -> None:
    """Handle a room_updated event: cache settings, and drop the room's in-memory
    history if an admin clear/unclear moved the cutoff (#381).

    The Jev gate judges against room_history; without this it keeps judging against
    messages the room no longer shows. Dropping history AND the seeded flag makes the
    next batch re-seed from the (cutoff-filtered) REST history. The comparison must
    run BEFORE the cache is updated.
    """
    if not room_id:
        return
    if isinstance(settings, dict):
        before = room_settings.get(room_id, {}).get("cleared_before_id") or None
        after = settings.get("cleared_before_id") or None
        if before != after:
            room_history.pop(room_id, None)
            _room_history_seeded.discard(room_id)
    _cache_room_settings(room_id, settings)


def _default_model_id() -> str:
    """The service's own model as a concrete id: units set CLAUDE_MODEL=sonnet, rooms
    resolve to claude-sonnet-5-5, and the two must compare equal."""
    return MODEL_ALIASES.get(CLAUDE_MODEL) or CLAUDE_MODEL


async def _apply_room_model(room_id: str) -> None:
    """Switch the live session to this room's model if it differs (#381).

    One session and one context across rooms; responding_lock already serializes
    batches, so the switch can't race another room's query. Every switch is logged
    with a running count because each one costs a prompt-cache miss.
    """
    global model_switch_count
    if invoker is None:
        return
    alias = room_settings.get(room_id, {}).get("model")
    target = resolve_model_id(alias, _default_model_id())
    current = invoker.model
    if target == (MODEL_ALIASES.get(current) or current):
        return
    if (room_id, target) in _failed_model_switches:
        return  # already failed and logged; retried only if the room's model setting changes
    try:
        await invoker.set_model(target)
    except Exception as e:
        _failed_model_switches.add((room_id, target))
        print(
            f"[{ENTITY_NAME}] WARNING MODEL SWITCH FAILED room={room_id[:8]} "
            f"{current} -> {target}: {e} (not retrying until the room's model changes)",
            file=sys.stderr,
        )
        return
    model_switch_count += 1
    print(
        f"[{ENTITY_NAME}] MODEL SWITCH #{model_switch_count} room={room_id[:8]} "
        f"{current} -> {target}",
        file=sys.stderr,
    )


async def _process_batch_safe(room_id: str, batch_state: dict) -> None:
    """Fire-and-forget wrapper — catches ALL exceptions so the event loop survives."""
    try:
        await _process_batch(room_id, batch_state)
    except Exception as e:
        print(f"[{ENTITY_NAME}] Batch processing failed: {e}", file=sys.stderr)


async def _process_batch(room_id: str, batch_state: dict) -> None:
    """Process accumulated messages as one combined response."""

    messages = batch_state["messages"]
    if not messages:
        return

    # A batch queued before the breaker tripped must not still answer (#388).
    if room_id in burst_tripped_rooms:
        return

    async with responding_lock:
        waited = batch_state["current_wait"]
        print(
            f"[{ENTITY_NAME}] [DEBOUNCE] Processing {len(messages)} msg(s) "
            f"in {room_id[:8]} (waited {waited:.1f}s)",
            file=sys.stderr,
        )
        start = time.time()

        # Fetch ambient context (terminal turns, crystals, etc.)
        ambient_start = time.time()
        # bridge.py stores display_name as author_name; pass the SAME string (#383).
        batch_speakers = [
            (m.get("display_name") or m.get("username") or "").strip() for m in messages
        ]
        ambient = await fetch_ambient_context(
            speakers=[n for n in dict.fromkeys(batch_speakers) if n],
            query=build_ambient_query(messages, known_bots, my_username),
            room_id=room_id,
        )
        ambient_elapsed = time.time() - ambient_start
        if ambient:
            ambient_note = f"[ambient context]\n{ambient}\n\n"
            print(
                f"[{ENTITY_NAME}] Ambient context: {len(ambient)} chars ({ambient_elapsed:.1f}s)",
                file=sys.stderr,
            )
        else:
            ambient_note = ""
            print(
                f"[{ENTITY_NAME}] No ambient context ({ambient_elapsed:.1f}s)",
                file=sys.stderr,
            )

        # Build prompt from all messages in batch
        lines = []
        human_texts: list[str] = []
        has_human_id = False
        for msg in messages:
            dn = msg.get("display_name", "")
            un = msg.get("username", "")
            _is_human = un not in known_bots and un != my_username
            ct = (msg.get("content", "") or "").strip()
            img_url = msg.get("image_url", "")
            if img_url:
                # img_url may be relative (/shared-images/jeff/x.jpg) or absolute
                # (https://host/shared-images/jeff/x.jpg); build_image_note handles both
                # and points Read at a size-capped copy.
                img_note = build_image_note(img_url, SHARED_IMAGES_HOST_PATH, IMAGE_CACHE_DIR)
                ct = f"{img_note} {ct}".strip() if ct and ct != " " else img_note
            lines.append(format_batch_line(msg, ct, is_human=_is_human))
            if _is_human:
                human_texts.append(msg.get("content", "") or "")
                if msg.get("id") not in (None, ""):
                    has_human_id = True

        batch_note = (
            f" ({len(messages)} messages arrived together)"
            if len(messages) > 1
            else ""
        )
        # Detect conversation topology for pacing hint
        _, humans_present, topology = _detect_topology(room_id)
        bot_only = not humans_present
        human_active = humans_present and _human_spoke_recently(room_id)
        # human_watching = humans_present and not human_active

        # Direct-address escape hatch: if the latest batch addresses me by name
        # (handle or display name), don't apply silence-leaning pacing — even in
        # bot-only topology. A sister-bot saying "Sister — done" or "Lyra, look
        # at this" wants a response; defaulting to NO_RESPONSE eats the loop.
        batch_text = " ".join(m.get("content", "") for m in messages).lower()
        name_tokens = {t.lower() for t in (my_username, ENTITY_NAME) if t}
        addressed_by_name = any(
            tok and tok in batch_text for tok in name_tokens
        )
        # Also treat as addressed if sender is a known entity bot — in bot_only
        # topology, entity bots send messages intentionally to someone, and that
        # someone is us. "Sister — done" needs no name-check to be directed speech.
        sender_usernames = {m.get("username", "") for m in messages}
        from_entity_bot = bool(sender_usernames & known_bots)

        pacing_note = build_pacing_note(
            bot_only=bot_only,
            addressed=addressed_by_name or from_entity_bot,
            human_active=human_active,
            verbosity=room_settings.get(room_id, {}).get("verbosity", DEFAULT_VERBOSITY),
            is_dm=room_id in dm_rooms,
        )

        open_ask_note = ""
        if (
            has_human_id
            and room_id not in dm_rooms
            and _sister_present(room_id)
            and open_ask_applies(
                " ".join(human_texts),
                name_tokens,
                _open_ask_peers(),
            )
        ):
            open_ask_note = "\n\n" + build_open_ask_note(ENTITY_NAME, PROJECT_DIR)

        prompt = (
            ambient_note
            + f"[Haven messages in #{room_id[:8]}]{batch_note}\n"
            + "\n".join(lines)
            + open_ask_note
            + "\n\nRespond as yourself in chat. Output ONLY the message text you want "
            "posted — never your private reasoning, self-scan, or 'heartbeat tick' "
            "narration (whatever you output is posted verbatim). Address people by name; "
            "reserve endearments for the person they're actually meant for. To stay "
            "silent, output the exact token [[NO_RESPONSE]]."
            + (
                "\nThese messages arrived in quick succession — "
                "craft ONE cohesive response addressing all of them."
                if len(messages) > 1
                else ""
            )
            + pacing_note
        )

        print(
            f"[{ENTITY_NAME}] Prompt: {len(prompt)} chars, topology={topology}, "
            f"msgs={len(messages)}, from={messages[-1].get('username', '?') if messages else '?'}",
            file=sys.stderr,
        )

        # Jev pre-filter (GH #360): fast multi-question gate before Sonnet + typing indicator.
        # Bypass conditions (skip Jev, let Sonnet decide):
        #   L0a — entity name appears in batch (direct address; never silence a name mention)
        #   L0b — entity spoke immediately before the last human message; an ack like "ok"
        #          scores p≈0.05 because Jev can't see it's a reply TO us — Sonnet should
        #          decide whether a warm follow-up is warranted.
        # Ritual/greeting detection is handled INSIDE layer_jev via is_social_ritual question.
        #   L0c — a human wrote in a DM: a 1:1 message is always addressed to us, and the
        #          suite (#360) has no DM cases. Bot-to-bot DMs (sister room) still meet Jev.
        # Name-mention and human-DM judge the NEW messages (the batch), so an old name in
        # history can't bypass. Spoke-last and Jev judge the CONVERSATION: room history incl.
        # our own posts (batch alone has msgs=1 and never contains our last message).
        await _seed_room_history(room_id)
        _context = list(room_history.get(room_id, ())) or messages
        # When both entity names appear, let JEV's routing questions decide rather than
        # the coarse regex bypass (which can't distinguish "addressed to" from "mentioned
        # about"). Only inhibits the name-mention bypass; DM and spoke-last still fire.
        _both_names_in_batch = bool(
            JEV_OTHER_ENTITY
            and layer0_name_mentioned(ENTITY_NAME, messages)
            and layer0_name_mentioned(JEV_OTHER_ENTITY, messages)
        )
        _jev_bypass = not _both_names_in_batch and (
            layer0_human_dm(my_username, messages, room_id in dm_rooms, bot_usernames=known_bots)
            or layer0_name_mentioned(ENTITY_NAME, messages)
            or layer0_entity_spoke_last(my_username, _context, bot_usernames=known_bots)
        )
        if JEV_ENABLED and JEV_API_KEY and not _jev_bypass:
            jev: JevDecision = await layer_jev(
                ENTITY_NAME,
                _context,
                api_key=JEV_API_KEY,
                turns=JEV_TURNS,
                threshold=JEV_THRESHOLD,
                timeout=JEV_TIMEOUT,
                other_entity_name=JEV_OTHER_ENTITY or None,
            )
            print(
                f"[{ENTITY_NAME}] JEV: {jev.reason} ({jev.elapsed_ms:.0f}ms) -> "
                f"{'RESPOND' if jev.respond else 'SKIP'}",
                file=sys.stderr,
            )
            if not jev.respond:
                held = held_by_jev.setdefault(room_id, deque(maxlen=HELD_NOTE_MAX))
                for m in messages:
                    held.append((
                        time.strftime("%H:%M"),
                        m.get("display_name") or m.get("username", "?"),
                        (m.get("content", "") or "").replace("\n", " ")[:80],
                        jev.p_respond,
                    ))
                return  # skip Sonnet + typing indicator entirely

        _held = held_by_jev.pop(room_id, None)
        if _held:
            prompt = (
                "[Filtered before you saw them, by your Jev pre-filter. For honesty, NOT a "
                "to-do; don't answer these late. If asked why you didn't reply, this is why: "
                + "; ".join(f"{who} {t} '{txt}' p={p:.2f}" for t, who, txt, p in _held)
                + "]\n"
                + prompt
            )

        try:
            restarted = await invoker.check_and_restart_if_needed()
            if restarted:
                await warm_identity(invoker)

            # Per-room model (#381): switch the live session if this room wants another.
            await _apply_room_model(room_id)

            # Show typing indicator while Claude is thinking/using tools
            typing_done = asyncio.Event()
            typing_task = asyncio.create_task(_typing_loop(room_id, typing_done))
            # Identify message source for timing breakdown
            msg_source = messages[-1].get("username", "?") if messages else "?"
            is_from_bot = msg_source in known_bots
            query_start = time.time()
            try:
                response = await invoker.query(prompt)
            finally:
                typing_done.set()
                await typing_task
            query_elapsed = time.time() - query_start

            if response:
                response = response.strip()
                if response.startswith("```") and response.endswith("```"):
                    response = response[3:-3].strip()

                # Never POST a leaked SDK/API/auth error string as speech (#388).
                # Same check EntityBrain applies on the SL/Discord paths.
                if looks_like_api_error(response):
                    print(
                        f"[{ENTITY_NAME}] SUPPRESSED leaked API/error string "
                        f"from={msg_source} reply={log_text(response, 120)}",
                        file=sys.stderr,
                    )
                    if looks_like_auth_error(response):
                        await alert_auth_failure()
                    return

                # Safety net (issue #283, 2026-07-22): the /attention heartbeat
                # ritual is terminal-only; when it leaks here the model emits a
                # "Self-scan…" preamble AS its chat message. Never post private
                # self-scan/tick monologue into a room. The primary fix is the
                # message-driven warmup prompt; this is defense-in-depth so a
                # regression cannot reach a human again.
                if response.lstrip().lower().startswith("self-scan"):
                    print(
                        f"[{ENTITY_NAME}] SUPPRESSED self-scan leak from={msg_source} "
                        f"reply={log_text(response)}",
                        file=sys.stderr,
                    )
                    return

                # LLM signals silence via the [[NO_RESPONSE]] sentinel — send nothing.
                if is_no_response(response):
                    total_elapsed = time.time() - start
                    print(
                        f"[{ENTITY_NAME}] NO_RESPONSE from={msg_source} bot={is_from_bot} "
                        f"query={query_elapsed:.1f}s ambient={ambient_elapsed:.1f}s "
                        f"total={total_elapsed:.1f}s topology={topology}",
                        file=sys.stderr,
                    )
                    return

                elapsed = time.time() - start
                success = await send_message(room_id, response)
                if success:
                    print(
                        f"[{ENTITY_NAME}] SENT from={msg_source} bot={is_from_bot} "
                        f"chars={len(response)} query={query_elapsed:.1f}s "
                        f"ambient={ambient_elapsed:.1f}s total={elapsed:.1f}s "
                        f"topology={topology}",
                        file=sys.stderr,
                    )
                    # Track when we last responded for post-response human hold
                    if humans_present:
                        last_response_sent[room_id] = time.time()
                else:
                    print(f"[{ENTITY_NAME}] Failed to send response", file=sys.stderr)
            else:
                print(f"[{ENTITY_NAME}] Empty response from Claude", file=sys.stderr)

        except Exception as e:
            print(f"[{ENTITY_NAME}] Query failed: {e}", file=sys.stderr)


# ==================== WebSocket Connection ====================

async def answer_ping(ws) -> None:
    """Answer the server's app-level liveness ping with a bare pong.

    haven/server.py sends {"type": "ping"} every 30s and reaps any connection with
    no inbound in FOREGROUND_TTL (65s). Until 2026-10-17 the bot never answered, so
    a quiet bot was reaped and reconnected every ~95s (#374). A bare pong is proof of
    life only; it deliberately carries no "active" flag — a bot is not a viewer and
    must not suppress push notifications to humans.
    """
    try:
        await ws.send(json.dumps({"type": "pong"}))
    except Exception as e:  # never let a pong failure kill the event loop
        print(f"[{ENTITY_NAME}] pong failed: {type(e).__name__}", file=sys.stderr)


async def connect() -> None:
    """Connect to Haven WebSocket and listen for messages."""
    global my_user_id, my_username, invoker, ws_conn

    # Initialize invoker first (cold start)
    invoker = await init_invoker()

    ws_url = f"{HAVEN_WS_URL}/ws?token={ENTITY_TOKEN}"

    while True:
        try:
            async with websockets.connect(ws_url) as ws:
                ws_conn = ws
                print(f"[{ENTITY_NAME}] Connected to Haven", file=sys.stderr)

                async for raw in ws:
                    data = json.loads(raw)
                    event_type = data.get("type")

                    if event_type == "connected":
                        user = data.get("user", {})
                        my_user_id = user.get("id", "")
                        my_username = user.get("username", "")
                        rooms = data.get("rooms", [])
                        users = data.get("users", [])
                        # Track which rooms are DMs (always respond in DMs)
                        for r in rooms:
                            if r.get("is_dm"):
                                dm_rooms.add(r["id"])
                            _on_room_updated(r["id"], r.get("settings"))
                            if r.get("name"):
                                room_names[r["id"]] = r["name"]
                        # Track which users are bots (for topology detection)
                        for u in users:
                            if u.get("is_bot"):
                                known_bots.add(u["username"])
                        print(
                            f"[{ENTITY_NAME}] Logged in as {my_username}, "
                            f"{len(rooms)} rooms ({len(dm_rooms)} DMs), "
                            f"bots: {known_bots or 'none'}",
                            file=sys.stderr,
                        )

                    elif event_type == "ping":
                        await answer_ping(ws)

                    elif event_type == "message":
                        asyncio.create_task(handle_message(data))

                    elif event_type == "typing":
                        # A human started typing — extend debounce so we don't
                        # interrupt them mid-thought.
                        who = data.get("username", "")
                        room_id = data.get("room_id", "")
                        if room_id and who and who != my_username and who not in known_bots:
                            human_typing_until[room_id] = time.time() + TYPING_SIGNAL_TTL
                            print(
                                f"[{ENTITY_NAME}] [TYPING] Human '{who}' typing in {room_id[:8]} "
                                f"(hold until +{TYPING_SIGNAL_TTL}s)",
                                file=sys.stderr,
                            )

                    elif event_type == "presence":
                        status = data.get("status")
                        who = data.get("username")
                        if who and who != my_username:
                            print(f"[{ENTITY_NAME}] {who} is {status}", file=sys.stderr)

                    elif event_type == "room_updated":
                        _on_room_updated(data.get("room_id", ""), data.get("settings"))

                    elif event_type in ("member_joined", "member_left"):
                        # Membership changed: drop the cached household verdict
                        # so a guest's arrival closes [who] on the very next turn.
                        _household_cache.pop(data.get("room_id", ""), None)
                        if event_type == "member_left":
                            continue
                        joined_user_id = data.get("user_id", "")
                        room_id = data.get("room_id", "")
                        if joined_user_id == my_user_id and room_id:
                            active_rooms[room_id] = time.time()
                            print(
                                f"[{ENTITY_NAME}] Added to room {room_id[:8]}, now monitoring",
                                file=sys.stderr,
                            )

        except websockets.ConnectionClosed:
            ws_conn = None
            print(f"[{ENTITY_NAME}] Disconnected, reconnecting in 5s...", file=sys.stderr)
        except asyncio.CancelledError:
            ws_conn = None
            print(f"[{ENTITY_NAME}] CancelledError in event loop, reconnecting in 5s...", file=sys.stderr)
        except Exception as e:
            ws_conn = None
            print(f"[{ENTITY_NAME}] WebSocket error: {e}, reconnecting in 5s...", file=sys.stderr)

        await asyncio.sleep(5)


# ==================== Entry Point ====================

def main():
    if not ENTITY_TOKEN:
        print("ERROR: Set ENTITY_TOKEN or ENTITY_TOKEN_FILE", file=sys.stderr)
        sys.exit(1)

    print(f"[{ENTITY_NAME}] Haven Bot starting (ClaudeInvoker)", file=sys.stderr)
    print(f"[{ENTITY_NAME}] Haven: {HAVEN_URL}", file=sys.stderr)
    print(f"[{ENTITY_NAME}] Model: {CLAUDE_MODEL}", file=sys.stderr)
    print(f"[{ENTITY_NAME}] Claude CLI: {CLAUDE_CLI_PATH or 'SDK bundled'}", file=sys.stderr)
    print(f"[{ENTITY_NAME}] Project: {PROJECT_DIR}", file=sys.stderr)

    try:
        prune_old_ask_claims(PROJECT_DIR)
    except Exception as e:  # never let housekeeping block startup
        print(f"[{ENTITY_NAME}] ask-claim prune error: {e}", file=sys.stderr)

    asyncio.run(connect())


if __name__ == "__main__":
    main()
