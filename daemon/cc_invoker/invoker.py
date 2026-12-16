"""
Claude Code Invoker - Persistent CC connection for low-latency daemon use.

Uses the Claude Agent SDK to maintain a persistent connection to Claude Code,
avoiding the ~20s startup cost on each invocation.

Usage:
    invoker = ClaudeInvoker()
    await invoker.initialize()  # One-time ~12s cost

    response = await invoker.query("Hello")  # ~0.6s
    response = await invoker.query("Follow-up")  # ~0.6s

    await invoker.shutdown()  # Clean disconnect

See: docs/reference/Keeping Claude Code CLI Persistent for Low-Latency Interactive Use.md
Related: Issue #103 (MCP stdio servers in subprocess contexts)
"""

import asyncio
import logging
import os
import re
import signal
import sys
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional

from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions
from claude_agent_sdk import (
    CLIConnectionError,
    CLIJSONDecodeError,
    CLINotFoundError,
    ClaudeSDKError,
    ProcessError,
)
try:
    from claude_agent_sdk._errors import MessageParseError as _MessageParseError
except ImportError:
    # Older SDK versions may not have this; fall back to a base class
    _MessageParseError = ClaudeSDKError
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

logger = logging.getLogger(__name__)

# Chat text must not reach the journal at INFO. Prefer the shared helper; if the
# haven package is not importable in this process, fall back to length-only.
try:
    from haven.logsafe import log_text
except ImportError:
    def log_text(text, limit: int = 80) -> str:  # type: ignore[misc]
        return f"{len(text) if text is not None else 0} chars"


def _get_child_pids(parent_pid: int) -> list[int]:
    """Get PIDs of direct children of parent_pid using /proc.

    Works without psutil. Returns empty list on any error.
    """
    children = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/status") as f:
                    for line in f:
                        if line.startswith("PPid:"):
                            ppid = int(line.split()[1])
                            if ppid == parent_pid:
                                children.append(int(entry))
                            break
            except (IOError, OSError, ValueError):
                pass
    except (OSError, PermissionError):
        pass
    return children


def _pid_is_alive(pid: int) -> bool:
    """Check if a PID is still running."""
    try:
        os.kill(pid, 0)  # Signal 0: check existence without sending
        return True
    except (ProcessLookupError, PermissionError):
        return False


# Custom exceptions for invoker
class InvokerConnectionError(Exception):
    """Connection to Claude Code failed."""
    def __init__(self, message: str, attempts: int = 0, last_error: Optional[Exception] = None):
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class InvokerQueryError(Exception):
    """Query execution failed."""
    def __init__(self, message: str, retried: bool = False, original_error: Optional[Exception] = None):
        super().__init__(message)
        self.retried = retried
        self.original_error = original_error

# Project root for locating PPS server
PROJECT_ROOT = Path(__file__).parent.parent.parent

# SDK transport JSON buffer. The SDK default (1 MiB) kills the whole query when a tool
# result carries a large image (a 2.7 MB photo Read inline). Issue #430.
MAX_BUFFER_SIZE = int(os.getenv("CC_INVOKER_MAX_BUFFER_SIZE", str(16 * 1024 * 1024)))

# Issue #348: markers of a tool call that is itself SPEECH — the entity already said its
# piece into a room through the tool. When a turn contains one, the turn's trailing text
# is a status report about that speech ("Sent. Now I'm caught up…"), not a second thing
# to say, so it is dropped. A heuristic stopgap until explicit speak-tags land; see #348 §3.
#
# Deliberately NARROW (Lyra's review of #353): only a Bash command that actually RUNS a
# speech path counts, plus the haven_test_reply tool by exact name. A Read/Grep/cat of
# haven_say.py — exactly what either of us runs while debugging THIS issue — must not
# count, or the real answer to "why did that leak?" gets silently dropped. A false
# positive here is a mute bot, so the markers require the invocation shape, not the name.
SPEAKING_TOOL_NAMES = ("haven_test_reply",)
SPEAKING_BASH_MARKERS = (".say(", ".im(")
_READER_COMMANDS = ("cat ", "grep ", "rg ", "sed ", "head ", "tail ", "less ", "wc ", "git ")

# A heredoc that writes a FILE: `cat > f <<'EOF' ... EOF`, `tee f <<EOF ... EOF`. Its body is
# text being saved, so nothing in it is an invocation. (2026-12-16: writing a script whose body
# called haven_say.py muted the reply that followed.) A heredoc fed to an interpreter or to
# haven_say itself is left alone, because that one can speak.
_FILE_HEREDOC = re.compile(
    r"^(?P<head>[^\n]*\b(?:cat|tee)\b(?=[^\n]*(?:>|\btee\b))[^\n]*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[^\n]*)\n"
    r".*?^\t*(?P=tag)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
# haven_say.py in command position: at the start of a command, optionally behind env
# assignments, `timeout N` and a python interpreter. Naming the file anywhere else is not a run.
_HAVEN_SAY_RUN = re.compile(
    r"(?:^|[;&|()]|\b(?:do|then|else)\b)[ \t]*"
    r"(?:\w+=\S*[ \t]+)*(?:timeout[ \t]+\S+[ \t]+)?"
    r"(?:\S*python[\d.]*[ \t]+(?:-\w+[ \t]+)*)?"
    r"[\w./~$\{}\"-]*haven_say\.py\b",
    re.MULTILINE,
)


# The same run from inside an inline python script: subprocess.run(["python3", ".../haven_say.py", ...]).
_HAVEN_SAY_SUBPROCESS = re.compile(
    r"(?:python[\d.]*['\"]|sys\.executable)\s*,\s*[^,\n]*haven_say\.py['\"]"
)


def _is_speaking_tool(block) -> bool:
    """True if this ToolUseBlock is the entity speaking, not looking something up."""
    name = getattr(block, "name", "") or ""
    if any(name == n or name.endswith("__" + n) for n in SPEAKING_TOOL_NAMES):
        return True
    if name != "Bash":
        return False
    tool_input = getattr(block, "input", None) or {}
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else str(tool_input)
    command = _FILE_HEREDOC.sub(lambda m: m.group("head"), command)
    if "--room" in command and (
        _HAVEN_SAY_RUN.search(command) or _HAVEN_SAY_SUBPROCESS.search(command)
    ):
        return True
    if command.lstrip().startswith(_READER_COMMANDS):
        return False  # reading/searching speech code is not speech
    return any(m in command for m in SPEAKING_BASH_MARKERS)


def get_default_mcp_servers(entity_path: Optional[Path] = None) -> dict:
    """
    Get default MCP server configuration for PPS.

    Uses stdio transport - the SDK spawns PPS as a child process.
    Uses start_server.sh which handles PPS venv activation and env loading.

    Args:
        entity_path: Path to entity folder (e.g., entities/lyra).
                     Defaults to entities/lyra in project root.
    """
    entity_path = entity_path or PROJECT_ROOT / "entities" / "lyra"
    claude_home = Path.home() / ".claude"

    return {
        "pps": {
            # Use start_server.sh which handles venv activation
            "type": "stdio",
            "command": str(PROJECT_ROOT / "pps" / "start_server.sh"),
            "args": [],
            "env": {
                "ENTITY_PATH": str(entity_path),
                "CLAUDE_HOME": str(claude_home),
                "CHROMA_HOST": os.getenv("CHROMA_HOST", "localhost"),
                "CHROMA_PORT": os.getenv("CHROMA_PORT", "8200"),
            }
        }
    }


class ClaudeInvoker:
    """
    Persistent Claude Code connection for daemon use.

    Wraps ClaudeSDKClient to provide:
    - One-time initialization with MCP server readiness check
    - Fast query interface for subsequent prompts
    - Clean shutdown
    """

    def __init__(
        self,
        working_dir: Optional[Path] = None,
        bypass_permissions: bool = True,
        model: Optional[str] = None,
        mcp_servers: Optional[dict] = None,
        allowed_tools: Optional[list[str]] = None,
        max_context_tokens: int = 150_000,
        max_turns: int = 100,
        max_idle_seconds: int = 4 * 3600,
        max_memory_mb: int = 0,
        max_reconnect_attempts: int = 5,
        max_backoff_seconds: float = 30.0,
        startup_prompt: Optional[str] = None,
        init_timeout: float = 60.0,
        capture_channel: Optional[str] = None,
        effort: Optional[str] = None,
        cli_path: Optional[str] = None,
    ):
        """
        Initialize invoker configuration.

        Two typical usage modes:

        Agent mode (default): Full Claude with MCP tools, permission bypass, identity.
            ClaudeInvoker(model="sonnet", startup_prompt="...")

        API endpoint mode: Stateless prompt→response, no tools, no permissions.
            ClaudeInvoker(model="haiku", bypass_permissions=False, mcp_servers={})

        Args:
            working_dir: Working directory for Claude Code (defaults to Awareness project root)
            bypass_permissions: If True, skip permission prompts (headless mode).
                                Set False for containerized/root environments.
            model: Model to use (e.g., 'claude-sonnet-4-5', 'opus', 'haiku')
            mcp_servers: MCP server configuration dict. Defaults to PPS via stdio.
                         Set to {} to disable MCP servers.
            allowed_tools: List of tool patterns to pre-approve (e.g., ["mcp__pps__*"]).
                           Defaults to PPS tools when mcp_servers are configured, empty otherwise.
            max_context_tokens: Maximum context tokens before restart (default 150k)
            max_turns: Maximum query turns before restart (default 100)
            max_idle_seconds: Maximum idle time before restart (default 4 hours)
            max_memory_mb: Maximum cgroup memory (MB) before restart (0=disabled)
            max_reconnect_attempts: Maximum reconnection attempts (default 5)
            max_backoff_seconds: Maximum backoff time between reconnects (default 30s)
            startup_prompt: Optional prompt to send after initialization for identity
                            reconstruction. Sent automatically after init() and restart().
            init_timeout: Default timeout (seconds) for the connect+startup sequence
                          in initialize(). Used by both initial init AND restart().
                          Default 60s is fine for stateless mode, but agent-mode bots
                          that read identity files + do ambient_recall on startup need
                          more (e.g. 180s for Haven/Discord bots). Setting this once at
                          construction means restart() also uses the generous timeout —
                          historically restart() fell back to the 60s default and
                          dropped the first message after long idle (issue #198).
            capture_channel: Name of the surface driving this invoker ("sl",
                          "haven", ...) when THAT SURFACE ALREADY WRITES BOTH
                          SIDES of its conversation to the entity's river itself
                          (entity_brain.capture_to_river, haven/bridge.py). It is
                          exported to the Claude Code subprocess as
                          CC_INVOKER_CHANNEL, and the terminal capture hooks
                          (inject_context.py / capture_response.py) skip storing
                          when it is set — otherwise every brain-composed prompt
                          lands as a fake "Jeff" terminal row and every reply
                          (including [[NO_RESPONSE]]) as a duplicate entity row
                          (GH #325). Leave None for surfaces whose ONLY capture
                          path is the terminal hooks (e.g. the Discord daemon).
            effort: Reasoning effort for the Claude subprocess ("low"/"medium"/
                          "high"/"max"). Passed to ClaudeAgentOptions(effort=...)
                          → `--effort` CLI flag (GH #314). Chat channels
                          (haven/sl) pin "medium" via CLAUDE_EFFORT; None lets the
                          CLI/settings decide (terminal flies free per /effort).
        """
        self.working_dir = working_dir or PROJECT_ROOT
        self.bypass_permissions = bypass_permissions
        self.model = model
        self.mcp_servers = mcp_servers if mcp_servers is not None else get_default_mcp_servers()

        # Derive allowed_tools from mcp_servers if not explicitly set
        if allowed_tools is not None:
            self.allowed_tools = allowed_tools
        elif self.mcp_servers:
            self.allowed_tools = ["mcp__pps__*"]
        else:
            self.allowed_tools = []

        # Session limits
        self.max_context_tokens = max_context_tokens
        self.max_turns = max_turns
        self.max_idle_seconds = max_idle_seconds
        self.max_memory_mb = max_memory_mb

        # Error recovery configuration
        self.max_reconnect_attempts = max_reconnect_attempts
        self.max_backoff_seconds = max_backoff_seconds

        # Startup protocol
        self.startup_prompt = startup_prompt
        self.init_timeout = init_timeout
        self.capture_channel = capture_channel
        # Reasoning effort ("low"/"medium"/"high"/"max"). Plumbed straight into
        # ClaudeAgentOptions(effort=...), which the SDK transport turns into the
        # `--effort` CLI flag (GH #314). None = let the CLI/settings decide.
        self.effort = effort
        # Claude Code binary to drive. None = the SDK's bundled CLI, which lags
        # (SDK 0.1.73 bundles 2.1.128: aliases resolve to sonnet-4-6/opus-4-7 and
        # current model ids 400 as "version too old"). Pass the system CLI to
        # get current models (#381).
        self.cli_path = cli_path

        self._client: Optional[ClaudeSDKClient] = None
        self._connected = False
        self._mcp_ready = False

        # Track the claude subprocess PID for force-kill on shutdown (WSL2 #135 fix)
        self._subprocess_pid: Optional[int] = None

        # Query serialization lock - ensures concurrent callers don't interleave queries
        self._query_lock = asyncio.Lock()

        # Context tracking
        self._prompt_tokens = 0      # Tokens sent (estimated)
        self._response_tokens = 0    # Tokens received (estimated)
        self._turn_count = 0         # Number of query/response cycles
        self._session_start_time: Optional[datetime] = None
        self._last_activity_time: Optional[datetime] = None

        # Desync watchdog (issue #277): set when a query returns impossibly fast
        # (< 0.5s), indicating the SDK stream returned pre-buffered content from a
        # previous query rather than a fresh response.  needs_restart() returns True
        # when this flag is set so the next check_and_restart_if_needed() call will
        # rebuild the session before the response-one-behind problem propagates.
        self._desync_suspected: bool = False

    def subprocess_env(self) -> dict[str, str]:
        """Extra environment for the Claude Code subprocess (merged over the
        daemon's own env by the SDK). Currently just CC_INVOKER_CHANNEL — see
        the `capture_channel` constructor arg (GH #325)."""
        if self.capture_channel:
            return {"CC_INVOKER_CHANNEL": str(self.capture_channel)}
        return {}

    @property
    def is_connected(self) -> bool:
        """Check if client is connected."""
        return self._connected

    @property
    def is_mcp_ready(self) -> bool:
        """Check if MCP servers are ready."""
        return self._mcp_ready

    @property
    def context_size(self) -> int:
        """Total estimated tokens used in session."""
        return self._prompt_tokens + self._response_tokens

    @property
    def turn_count(self) -> int:
        """Number of query/response turns in session."""
        return self._turn_count

    @property
    def context_stats(self) -> dict:
        """Full context statistics."""
        return {
            "prompt_tokens": self._prompt_tokens,
            "response_tokens": self._response_tokens,
            "total_tokens": self.context_size,
            "turn_count": self._turn_count,
        }

    def estimate_tokens(self, text: str) -> int:
        """Rough token estimate: ~4 chars per token."""
        return len(text) // 4

    def set_startup_prompt(self, prompt: str) -> None:
        """
        Update the startup prompt for future initializations.

        This prompt will be sent automatically after initialize() and restart()
        to re-establish identity context.

        Args:
            prompt: The startup prompt to use (e.g., identity reconstruction command)
        """
        self.startup_prompt = prompt

    def simulate_context_usage(self, tokens: int) -> None:
        """
        Artificially inflate token counter for testing.

        Useful for testing restart behavior without sending actual queries.

        Args:
            tokens: Number of tokens to add to response counter
        """
        self._response_tokens += tokens
        logger.debug(f"Simulated {tokens} tokens of context usage (total: {self.context_size})")

    async def force_restart(self, reason: str = "forced for testing") -> dict:
        """
        Force a restart for testing purposes.

        This is just an alias for restart() with a default testing reason.

        Args:
            reason: Why we're restarting (default: "forced for testing")

        Returns:
            Server info from initialize()
        """
        return await self.restart(reason=reason)

    def _is_connection_healthy(self) -> bool:
        """
        Check if connection appears healthy.

        Returns:
            True if connected and client exists, False otherwise
        """
        return self._connected and self._client is not None

    async def _reconnect_with_backoff(self, timeout: float = 60.0) -> bool:
        """
        Attempt reconnection with exponential backoff.

        Tries to re-establish connection after a drop. Uses exponential backoff
        pattern: 1s, 2s, 4s, 8s, etc. up to max_backoff_seconds.

        Args:
            timeout: Maximum time to wait for each reconnection attempt

        Returns:
            True if reconnection succeeded, False otherwise

        Raises:
            InvokerConnectionError: If all reconnection attempts fail
        """
        logger.warning("Connection lost, attempting reconnection with backoff...")

        last_error = None
        for attempt in range(1, self.max_reconnect_attempts + 1):
            # Calculate backoff: 2^(attempt-1), capped at max_backoff_seconds
            backoff = min(2 ** (attempt - 1), self.max_backoff_seconds)

            logger.info(f"Reconnection attempt {attempt}/{self.max_reconnect_attempts} (backoff: {backoff}s)")

            try:
                # Wait before attempting (skip on first attempt)
                if attempt > 1:
                    await asyncio.sleep(backoff)

                # Clear existing state - use shutdown() so force-kill runs
                await self.shutdown()

                # Attempt initialization - skip startup prompt on reconnection
                # (identity was already reconstructed on initial connection)
                await self.initialize(timeout=timeout, send_startup=False)

                logger.info(f"Reconnection successful on attempt {attempt}")
                return True

            except Exception as e:
                last_error = e
                logger.warning(f"Reconnection attempt {attempt} failed: {e}")

        # All attempts exhausted
        error_msg = f"Failed to reconnect after {self.max_reconnect_attempts} attempts"
        logger.error(error_msg)
        raise InvokerConnectionError(
            error_msg,
            attempts=self.max_reconnect_attempts,
            last_error=last_error
        )

    async def set_model(self, model: str | None) -> None:
        """Switch the model of the live session without restarting it.

        Keeps one session/context (the river property); the cost is a prompt-cache
        miss on the next turn. Updates self.model so initialize() re-applies the
        same model after a restart or reconnect (see the set_model call there).
        """
        if self._client is not None and self._connected:
            await self._client.set_model(model)
        self.model = model

    async def initialize(self, timeout: Optional[float] = None, send_startup: bool = True) -> dict:
        """
        Initialize the persistent connection.

        This is the one-time startup cost (~12s). After this completes,
        subsequent queries are fast (~0.6s).

        Args:
            timeout: Maximum time to wait for initialization. If None (default),
                     uses self.init_timeout (set in __init__). Pass an explicit
                     value to override for a single call.
            send_startup: If True and startup_prompt is configured, send it after
                          connection is established (default True)

        Returns:
            Server info dict including MCP server status

        Raises:
            TimeoutError: If initialization takes too long
            RuntimeError: If connection fails
        """
        if timeout is None:
            timeout = self.init_timeout
        init_type = "fresh start" if send_startup else "reconnection (no startup)"
        logger.info(f"Initializing Claude Code connection... [{init_type}, timeout={timeout}s]")

        # Reset context tracking for fresh session
        self._prompt_tokens = 0
        self._response_tokens = 0
        self._turn_count = 0
        self._session_start_time = datetime.now()
        self._last_activity_time = datetime.now()
        self._desync_suspected = False  # Clear on fresh session

        # Configure options with inline MCP servers for portability
        options = ClaudeAgentOptions(
            cwd=str(self.working_dir),
            mcp_servers=self.mcp_servers if self.mcp_servers else None,
            allowed_tools=self.allowed_tools if self.allowed_tools else None,
            permission_mode="bypassPermissions" if self.bypass_permissions else None,
            env=self.subprocess_env(),
            effort=self.effort,
            cli_path=self.cli_path,
            max_buffer_size=MAX_BUFFER_SIZE,
        )

        # Create and connect client
        self._client = ClaudeSDKClient(options)

        # Snapshot existing children before connect to detect new claude subprocess
        my_pid = os.getpid()
        pre_connect_children = set(_get_child_pids(my_pid))

        try:
            async with asyncio.timeout(timeout):
                await self._client.connect()
                self._connected = True

                # Detect the new claude subprocess PID (WSL2 #135 fix)
                # The new child not in pre_connect_children is the claude process
                post_connect_children = set(_get_child_pids(my_pid))
                new_children = post_connect_children - pre_connect_children
                if new_children:
                    self._subprocess_pid = next(iter(new_children))
                    logger.info(f"Tracking claude subprocess PID: {self._subprocess_pid}")
                else:
                    self._subprocess_pid = None
                    logger.debug("Could not detect new claude subprocess PID")

                # Set model if specified (permission_mode already set in options)
                if self.model:
                    await self._client.set_model(self.model)

                # Get server info (note: MCP status comes from init message, not here)
                server_info = await self._client.get_server_info()

                # server_info contains commands, models, account info
                # MCP server status will be visible in query response init message
                # We assume MCP is ready if we configured servers
                self._mcp_ready = bool(self.mcp_servers)

                logger.info("Claude Code connection initialized successfully")
                logger.info(f"MCP servers configured: {list(self.mcp_servers.keys()) if self.mcp_servers else 'none'}")

                # Send startup prompt if configured (for identity reconstruction)
                # Don't count startup tokens toward context limit
                startup_response = None
                if send_startup and self.startup_prompt:
                    logger.info("Sending startup prompt for identity reconstruction")
                    startup_response = await self.query(self.startup_prompt, count_tokens=False)

                    # Log preview of startup response for verification
                    if startup_response:
                        logger.info(f"Startup response received ({log_text(startup_response, 200)})")

                        # #357: no vocabulary check on the reply. It hardcoded 'lyra'
                        # and false-fired on well-oriented boots that don't name their
                        # own memory machinery. Boot success is judged by the callers'
                        # "Boot context: N chars" log (haven/bot.py, entity_brain.py);
                        # an empty reply is still warned below.
                    else:
                        logger.warning("Startup prompt sent but received empty response")

                result = server_info or {}
                if startup_response:
                    result['startup_response'] = startup_response
                return result

        except asyncio.TimeoutError:
            logger.error(f"Initialization timed out after {timeout}s")
            await self.shutdown()
            raise TimeoutError(f"Claude Code initialization timed out after {timeout}s")
        except Exception as e:
            logger.error(f"Initialization failed: {e}")
            await self.shutdown()
            raise RuntimeError(f"Failed to initialize Claude Code: {e}")

    async def query(
        self,
        prompt: str,
        retry_on_connection_error: bool = True,
        count_tokens: bool = True
    ) -> str:
        """
        Send a query and get the response.

        Handles connection errors with automatic reconnection and retry.
        If a connection error occurs mid-query, attempts to reconnect and
        retry the query once.

        Args:
            prompt: The prompt to send
            retry_on_connection_error: If True, attempt reconnect and retry on connection errors
            count_tokens: If True, count tokens toward context limit (default True).
                          Set to False for internal queries like startup prompts that
                          shouldn't count toward the conversation context limit.

        Returns:
            The assistant's text response

        Raises:
            RuntimeError: If not connected
            InvokerConnectionError: If connection fails and cannot recover
            InvokerQueryError: If query fails after retry
        """
        # Serialize all queries - prevents concurrent access issues when multiple
        # callers (e.g., rapid Discord messages) attempt to query simultaneously
        async with self._query_lock:
            if not self._is_connection_healthy():
                # Auto-recovery: attempt to reinitialize instead of failing immediately
                # Skip startup prompt - identity was reconstructed on initial connection
                logger.warning("Connection unhealthy - attempting auto-recovery (send_startup=False)...")
                try:
                    await self.initialize(send_startup=False)
                    logger.info("Auto-recovery successful - connection restored")
                except Exception as e:
                    raise RuntimeError(f"Not connected and auto-recovery failed: {e}")

            # Track prompt tokens and update activity time
            prompt_tokens = self.estimate_tokens(prompt)
            if count_tokens:
                self._prompt_tokens += prompt_tokens
            self._last_activity_time = datetime.now()
            logger.debug(f"Sending query: {log_text(prompt, 100)} (+{prompt_tokens} tokens, counted={count_tokens})")

            try:
                # Measure wall-clock time for desync watchdog (issue #277).
                # Real Claude inference cannot complete in under ~0.5 s; anything
                # faster means the SDK stream handed us pre-buffered content.
                _stream_start = datetime.now()
                await self._client.query(prompt)

                # Collect response — use receive_messages() instead of receive_response()
                # so we don't stop early on intermediate ResultMessages from tool-call turns.
                # When Claude makes tool calls, the CC CLI emits:
                #   Turn 1: AssistantMessage([TextBlock, ToolUseBlock]) → ResultMessage
                #   Turn 2: AssistantMessage([TextBlock]) → ResultMessage (final)
                # receive_response() stops at the FIRST ResultMessage, dropping Turn 2.
                # receive_messages() continues until StopAsyncIteration (stream ends).
                #
                # Text that comes BEFORE a tool call is pre-tool filler ("Let me check..."),
                # not the answer. Issue #348: this used to be detected per-message ("skip
                # TextBlocks that share an AssistantMessage with a ToolUseBlock"), but CC
                # 2.1.28x delivers every content block as its OWN single-block message, so
                # that branch could never fire and all the filler was concatenated into the
                # send. Now positional: every ToolUseBlock clears the text collected so far,
                # so only text after the LAST tool call survives — whatever the SDK's
                # message grouping. And if any tool call in the turn was itself speech
                # (see SPEAKING_TOOL_MARKERS), the entity already spoke; the trailing text
                # is a status report about that, and the turn sends nothing further.
                response_parts = []
                spoke_via_tool = False
                msg_count = 0
                text_block_count = 0
                tool_block_count = 0
                # Track whether the most recent AssistantMessage had tool calls.
                # We use this to decide when to stop reading after a ResultMessage:
                #   - ResultMessage after a tool-bearing turn → more turns coming, keep reading
                #   - ResultMessage after a tool-free turn → response is complete, stop
                # This avoids blocking forever on receive_messages() (which never raises
                # StopAsyncIteration while the subprocess is alive).
                last_assistant_had_tools = False
                _response_iter = self._client.receive_messages().__aiter__()
                while True:
                    try:
                        msg = await _response_iter.__anext__()
                    except StopAsyncIteration:
                        break
                    except _MessageParseError as e:
                        # Unknown message types from the SDK (e.g. rate_limit_event)
                        # are informational and can be safely skipped.
                        logger.debug(f"Skipping unparseable SDK message: {e}")
                        continue
                    msg_count += 1
                    msg_type = type(msg).__name__
                    if isinstance(msg, AssistantMessage):
                        block_types = [type(b).__name__ for b in msg.content]
                        logger.info(f"Response msg #{msg_count}: {msg_type} with {len(msg.content)} blocks: {block_types}")
                        msg_has_tool_use = any(isinstance(b, ToolUseBlock) for b in msg.content)
                        last_assistant_had_tools = msg_has_tool_use
                        for block in msg.content:
                            if isinstance(block, TextBlock):
                                text_block_count += 1
                                logger.info(f"  TextBlock #{text_block_count}: {log_text(block.text, 100)}")
                                response_parts.append(block.text)
                            elif isinstance(block, ToolUseBlock):
                                if response_parts:
                                    logger.info(f"  Dropping {len(response_parts)} pre-tool text block(s) (filler before a tool call, #348)")
                                    response_parts.clear()
                                if _is_speaking_tool(block):
                                    spoke_via_tool = True
                                tool_block_count += 1
                                tool_name = block.name
                                tool_input = str(block.input)
                                logger.info(f"  ToolUseBlock #{tool_block_count}: {tool_name}(input {log_text(tool_input, 200)})")
                    elif isinstance(msg, ResultMessage):
                        if last_assistant_had_tools:
                            # Tool calls were in progress — more turns coming, keep reading.
                            logger.info(f"Response msg #{msg_count}: ResultMessage (num_turns={msg.num_turns}). Tool calls in progress, continuing.")
                        else:
                            # Last assistant turn was tool-free — response is complete.
                            logger.info(f"Response msg #{msg_count}: ResultMessage (num_turns={msg.num_turns}). Response complete.")
                            break
                    else:
                        logger.info(f"Response msg #{msg_count}: {msg_type} (unhandled)")

                logger.info(f"Response stream ended. Collected {text_block_count} text blocks, {tool_block_count} tool blocks from {msg_count} messages")
                if spoke_via_tool and response_parts:
                    logger.info(
                        f"Dropping {len(response_parts)} trailing text block(s): the turn already "
                        f"spoke through a tool, so this is narration about that speech (#348)"
                    )
                    response_parts = []
                response = "".join(response_parts)

                # Desync watchdog (issue #277): flag if response arrived impossibly fast.
                # Claude inference always takes at least a few seconds; under 0.5s means
                # the SDK's receive_messages() returned pre-buffered content from a prior
                # query rather than a fresh response to *this* one.  We serve the response
                # unchanged (dropping it would be worse) but set _desync_suspected so
                # needs_restart() returns True → check_and_restart_if_needed() on the NEXT
                # call will rebuild the session before the one-turn lag can cascade.
                # First-turn exclusion: startup prompts on a freshly connected session can
                # also be fast (empty/short responses), so only flag after turn 0.
                _stream_elapsed = (datetime.now() - _stream_start).total_seconds()
                if _stream_elapsed < 0.5 and self._turn_count > 0:
                    logger.warning(
                        f"STREAM DESYNC suspected (issue #277): turn #{self._turn_count + 1} "
                        f"completed in {_stream_elapsed:.3f}s — pre-buffered SDK content. "
                        f"Session will be restarted before next query. "
                        f"Response: {log_text(response, 120)}"
                    )
                    self._desync_suspected = True

                # Track response tokens and turn count
                response_tokens = self.estimate_tokens(response)
                if count_tokens:
                    self._response_tokens += response_tokens
                    self._turn_count += 1

                logger.debug(f"Received response: {log_text(response, 100)} (+{response_tokens} tokens, counted={count_tokens})")
                if count_tokens:
                    logger.debug(f"Context: {self.context_size} tokens, {self._turn_count} turns")

                return response

            except (CLIConnectionError, ProcessError, ConnectionError) as e:
                # Connection-level errors - attempt recovery if enabled
                logger.error(f"Connection error during query: {e}")

                if not retry_on_connection_error:
                    raise InvokerQueryError(
                        f"Query failed with connection error: {e}",
                        retried=False,
                        original_error=e
                    )

                # Attempt reconnection
                try:
                    await self._reconnect_with_backoff()
                except InvokerConnectionError as reconnect_error:
                    # Reconnection failed - surface to caller
                    raise InvokerQueryError(
                        f"Query failed and reconnection unsuccessful: {reconnect_error}",
                        retried=True,
                        original_error=e
                    )

                # Reconnection successful - retry query once
                logger.info("Reconnected successfully, retrying query...")
                try:
                    # Recursive call with retry disabled to prevent infinite loop
                    return await self.query(
                        prompt,
                        retry_on_connection_error=False,
                        count_tokens=count_tokens
                    )
                except Exception as retry_error:
                    raise InvokerQueryError(
                        f"Query failed after successful reconnection: {retry_error}",
                        retried=True,
                        original_error=e
                    )

            except Exception as e:
                # Other errors - surface without retry
                logger.error(f"Query failed with non-connection error: {e}")
                raise InvokerQueryError(
                    f"Query failed: {e}",
                    retried=False,
                    original_error=e
                )

    async def query_stream(self, prompt: str) -> AsyncIterator[str]:
        """
        Send a query and stream the response.

        Note: Streaming does not support automatic reconnection. If connection
        is critical, use query() instead.

        Args:
            prompt: The prompt to send

        Yields:
            Text chunks as they arrive

        Raises:
            RuntimeError: If not connected and auto-recovery fails
            InvokerQueryError: If query fails
        """
        if not self._is_connection_healthy():
            # Auto-recovery: attempt to reinitialize instead of failing immediately
            logger.warning("Connection unhealthy (streaming) - attempting auto-recovery...")
            try:
                await self.initialize()
                logger.info("Auto-recovery successful - connection restored")
            except Exception as e:
                raise RuntimeError(f"Not connected and auto-recovery failed: {e}")

        try:
            await self._client.query(prompt)

            # Use receive_messages() (not receive_response()) to collect all turns,
            # including post-tool-call turns. Skip text from AssistantMessages that
            # contain tool calls — those are pre-tool filler, not the real response.
            async for msg in self._client.receive_messages():
                if isinstance(msg, AssistantMessage):
                    msg_has_tool_use = any(isinstance(b, ToolUseBlock) for b in msg.content)
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            if not msg_has_tool_use:
                                yield block.text
                        elif isinstance(block, ToolUseBlock):
                            # Log tool calls for observability
                            tool_name = block.name
                            tool_input = str(block.input)
                            logger.info(f"Tool call: {tool_name}(input {log_text(tool_input, 200)})")
                elif isinstance(msg, ResultMessage):
                    # Log but continue — more turns may follow after tool calls complete
                    logger.debug(f"ResultMessage received (num_turns={msg.num_turns}), continuing stream")

        except (CLIConnectionError, ProcessError, ConnectionError) as e:
            logger.error(f"Connection error during streaming query: {e}")
            raise InvokerQueryError(
                f"Streaming query failed with connection error: {e}",
                retried=False,
                original_error=e
            )
        except Exception as e:
            logger.error(f"Streaming query failed: {e}")
            raise InvokerQueryError(
                f"Streaming query failed: {e}",
                retried=False,
                original_error=e
            )

    async def shutdown(self) -> None:
        """
        Cleanly disconnect from Claude Code.

        This is the equivalent of /quit - allows hooks and cleanup to run.
        """
        logger.info("Shutting down Claude Code connection...")

        # Log final context stats
        if self._turn_count > 0:
            stats = self.context_stats
            logger.info(
                f"Session stats: {stats['total_tokens']} tokens "
                f"({stats['prompt_tokens']} prompt + {stats['response_tokens']} response), "
                f"{stats['turn_count']} turns"
            )

        # Save PID before clearing state - needed for force-kill below
        pid_to_kill = self._subprocess_pid

        if self._client:
            try:
                await self._client.disconnect()
            except Exception as e:
                logger.warning(f"Error during disconnect: {e}")
            finally:
                self._client = None
                self._connected = False
                self._mcp_ready = False
                self._subprocess_pid = None

        # WSL2 fix (#135): SDK's terminate()+wait() may fail silently in WSL2,
        # leaving the claude subprocess running. Force-kill if still alive.
        if pid_to_kill is not None and _pid_is_alive(pid_to_kill):
            logger.warning(
                f"Claude subprocess {pid_to_kill} still alive after disconnect — "
                f"force-killing (WSL2 SIGTERM issue)"
            )
            try:
                os.kill(pid_to_kill, signal.SIGKILL)
                logger.info(f"SIGKILL sent to {pid_to_kill}")
            except (ProcessLookupError, PermissionError) as e:
                logger.debug(f"Force-kill of {pid_to_kill} unnecessary or failed: {e}")

        logger.info("Claude Code connection shut down")

    def _get_cgroup_memory_mb(self) -> Optional[float]:
        """Read current cgroup memory usage in MB. Returns None if unavailable."""
        try:
            # Find our cgroup path from /proc/self/cgroup (cgroup v2: "0::/path")
            with open("/proc/self/cgroup", "r") as f:
                for line in f:
                    if line.startswith("0::"):
                        cgroup_path = line.strip().split("::", 1)[1]
                        mem_file = f"/sys/fs/cgroup{cgroup_path}/memory.current"
                        with open(mem_file, "r") as mf:
                            return int(mf.read().strip()) / (1024 * 1024)
        except (FileNotFoundError, ValueError, PermissionError, IndexError):
            pass
        # Fallback: try global path
        try:
            with open("/sys/fs/cgroup/memory.current", "r") as f:
                return int(f.read().strip()) / (1024 * 1024)
        except (FileNotFoundError, ValueError, PermissionError):
            return None

    def needs_restart(self) -> tuple[bool, str]:
        """
        Check if session should be restarted.

        Returns:
            (should_restart, reason) tuple
        """
        # Check context size
        if self.context_size >= self.max_context_tokens:
            return True, f"context_limit ({self.context_size}/{self.max_context_tokens} tokens)"

        # Check turn count
        if self._turn_count >= self.max_turns:
            return True, f"turn_limit ({self._turn_count}/{self.max_turns} turns)"

        # Check idle time
        if self._last_activity_time:
            idle_seconds = (datetime.now() - self._last_activity_time).total_seconds()
            if idle_seconds >= self.max_idle_seconds:
                return True, f"idle_timeout ({idle_seconds/3600:.1f}h idle)"

        # Check cgroup memory pressure
        if self.max_memory_mb > 0:
            mem_mb = self._get_cgroup_memory_mb()
            if mem_mb is not None and mem_mb >= self.max_memory_mb:
                return True, f"memory_pressure ({mem_mb:.0f}/{self.max_memory_mb}MB)"

        # Desync watchdog (issue #277): last query returned pre-buffered content
        if self._desync_suspected:
            return True, "stream_desync (previous query completed in <0.5s — pre-buffered content)"

        return False, ""

    @property
    def desync_suspected(self) -> bool:
        """True if the last query returned suspiciously fast, suggesting the SDK
        stream delivered pre-buffered content from a prior turn (issue #277).
        Cleared automatically when the session is restarted via initialize()."""
        return self._desync_suspected

    def approaching_restart(self, threshold: float = 0.8) -> tuple[bool, str]:
        """
        Check if session is approaching restart thresholds.

        Use this for proactive restarts between requests, before hitting
        the hard limit that needs_restart() checks.

        Args:
            threshold: Fraction of limit to trigger (default 0.8 = 80%)

        Returns:
            (approaching, reason) tuple
        """
        # Desync (issue #277) is not a fraction-of-a-limit — it's already broken.
        # Surfaces that skip inline restart (SL: restart_in_turn=False) only ever
        # consult THIS method, so without this check the flag was never honored
        # there and every later turn served the previous turn's reply.
        if self._desync_suspected:
            return True, "stream_desync (previous query completed in <0.5s — pre-buffered content)"

        if self.context_size >= self.max_context_tokens * threshold:
            return True, f"approaching_context ({self.context_size}/{self.max_context_tokens} tokens, {threshold:.0%})"

        if self._turn_count >= self.max_turns * threshold:
            return True, f"approaching_turns ({self._turn_count}/{self.max_turns} turns, {threshold:.0%})"

        return False, ""

    async def restart(self, reason: str = "", startup_prompt: Optional[str] = None) -> dict:
        """
        Gracefully restart the session.

        This shuts down cleanly and re-initializes. If startup_prompt is provided,
        it overrides the configured startup_prompt for this restart. Otherwise,
        the stored startup_prompt (if any) is used automatically via initialize().

        Args:
            reason: Why we're restarting (for logging)
            startup_prompt: Optional prompt to send after reinitializing. If provided,
                            overrides the stored startup_prompt for this restart only.
                            If None, uses stored startup_prompt (via initialize()).

        Returns:
            Server info from initialize()
        """
        logger.info(f"Restarting session: {reason}")

        # Log final stats before shutdown
        stats = self.context_stats
        logger.info(f"Pre-restart stats: {stats}")

        # Shutdown existing connection
        await self.shutdown()

        # Determine which startup prompt to use
        # If override provided, temporarily swap it in
        if startup_prompt is not None:
            original_prompt = self.startup_prompt
            self.startup_prompt = startup_prompt
            try:
                # Re-initialize (will send the overridden prompt)
                server_info = await self.initialize()
            finally:
                # Restore original prompt
                self.startup_prompt = original_prompt
        else:
            # Use stored startup_prompt via initialize()
            server_info = await self.initialize()

        logger.info("Session restarted successfully")
        return server_info

    async def check_and_restart_if_needed(self, startup_prompt: Optional[str] = None) -> bool:
        """
        Check if restart is needed and perform it if so.

        Args:
            startup_prompt: Prompt to send after restart for identity

        Returns:
            True if restart was performed, False otherwise
        """
        needs_it, reason = self.needs_restart()
        if needs_it:
            await self.restart(reason=reason, startup_prompt=startup_prompt)
            return True
        return False

    async def __aenter__(self) -> "ClaudeInvoker":
        """Async context manager entry."""
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit."""
        await self.shutdown()


# Convenience function for simple usage
async def quick_query(prompt: str, **kwargs) -> str:
    """
    One-shot query with automatic setup/teardown.

    Note: This incurs the full startup cost. For multiple queries,
    use ClaudeInvoker directly.
    """
    async with ClaudeInvoker(**kwargs) as invoker:
        return await invoker.query(prompt)
