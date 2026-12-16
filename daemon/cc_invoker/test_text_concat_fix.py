#!/usr/bin/env python3
"""
Unit tests for the text concatenation fix in ClaudeInvoker.

Tests that:
1. receive_messages() is used instead of receive_response() — handles multi-turn flows
2. TextBlocks from AssistantMessages that contain ToolUseBlocks are skipped (filler)
3. TextBlocks from tool-free AssistantMessages are collected (real response)

Does NOT require a live Claude connection — mocks _client.receive_messages().
"""

import asyncio
import sys
from pathlib import Path

# Add invoker directory to path
sys.path.insert(0, str(Path(__file__).parent))

from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)
from invoker import ClaudeInvoker


# ==================== Mock infrastructure ====================


class MockClient:
    """Mock ClaudeSDKClient that returns pre-programmed messages."""

    def __init__(self, messages):
        self._messages = messages

    async def query(self, prompt):
        pass  # No-op

    async def receive_messages(self):
        for msg in self._messages:
            yield msg


def make_result_message(num_turns=1):
    """Create a ResultMessage."""
    return ResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=num_turns,
        session_id="test-session",
        total_cost_usd=0.001,
    )


def make_invoker_with_messages(messages):
    """Create a ClaudeInvoker with a mocked _client returning given messages."""
    invoker = ClaudeInvoker(mcp_servers={})
    invoker._connected = True
    invoker._client = MockClient(messages)
    return invoker


# ==================== Tests ====================


async def test_no_tool_calls():
    """Single AssistantMessage with one TextBlock — returned as-is."""
    print("TEST: No tool calls")
    messages = [
        AssistantMessage(
            content=[TextBlock("Hello, I'm here.")],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Hello")
    assert response == "Hello, I'm here.", f"Expected 'Hello, I'm here.' got {response!r}"
    print("  PASSED")


async def test_single_tool_call_returns_post_tool_text():
    """
    AssistantMessage with [TextBlock+ToolUseBlock] followed by
    AssistantMessage with [TextBlock] — only post-tool text returned.
    """
    print("TEST: Single tool call — post-tool text returned")
    messages = [
        # Turn 1: pre-tool filler + tool call
        AssistantMessage(
            content=[
                TextBlock("Let me check the bedroom..."),
                ToolUseBlock(id="tu_1", name="enter_space", input={"space": "bedroom"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=1),  # intermediate ResultMessage
        # Turn 2: real response after tool result
        AssistantMessage(
            content=[TextBlock("The bedroom is cozy and warm.")],
            model="claude-test",
        ),
        make_result_message(num_turns=2),  # final ResultMessage
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Describe the bedroom")
    assert response == "The bedroom is cozy and warm.", f"Got unexpected response: {response!r}"
    print("  PASSED")


async def test_filler_text_not_in_response():
    """Pre-tool filler text must NOT appear in the response."""
    print("TEST: Filler text excluded from response")
    messages = [
        AssistantMessage(
            content=[
                TextBlock("Let me search for that..."),
                ToolUseBlock(id="tu_1", name="search", input={"query": "test"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
        AssistantMessage(
            content=[TextBlock("I found the answer: 42.")],
            model="claude-test",
        ),
        make_result_message(num_turns=2),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("What is the answer?")
    assert "Let me search" not in response, f"Filler text leaked into response: {response!r}"
    assert "42" in response, f"Real answer missing from response: {response!r}"
    print("  PASSED")


async def test_multiple_tool_calls():
    """Multiple sequential tool calls — only final text-only AssistantMessage returned."""
    print("TEST: Multiple tool calls")
    messages = [
        # Turn 1: first tool call with filler
        AssistantMessage(
            content=[
                TextBlock("Let me first look here..."),
                ToolUseBlock(id="tu_1", name="read_file", input={"path": "a.txt"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
        # Turn 2: second tool call, no text
        AssistantMessage(
            content=[
                ToolUseBlock(id="tu_2", name="read_file", input={"path": "b.txt"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=2),
        # Turn 3: final answer
        AssistantMessage(
            content=[TextBlock("Both files contain the configuration.")],
            model="claude-test",
        ),
        make_result_message(num_turns=3),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Read the config files")
    assert response == "Both files contain the configuration.", f"Got: {response!r}"
    assert "Let me first" not in response, f"Filler text in response: {response!r}"
    print("  PASSED")


async def test_empty_response_no_text_blocks():
    """No TextBlocks at all — returns empty string."""
    print("TEST: Empty response (no TextBlocks)")
    messages = [
        AssistantMessage(
            content=[
                ToolUseBlock(id="tu_1", name="bash", input={"command": "ls"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
        # ResultMessage with no further AssistantMessage
        make_result_message(num_turns=1),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Run ls")
    assert response == "", f"Expected empty string, got: {response!r}"
    print("  PASSED")


async def test_tool_call_only_no_final_text():
    """Tool call with filler but no post-tool text — response is empty."""
    print("TEST: Tool call only, no post-tool response text")
    messages = [
        AssistantMessage(
            content=[
                TextBlock("Executing..."),
                ToolUseBlock(id="tu_1", name="bash", input={"command": "exit 0"}),
            ],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Do the thing")
    assert response == "", f"Expected empty (all filler), got: {response!r}"
    print("  PASSED")


async def test_multiple_text_only_messages_joined():
    """Multiple text-only AssistantMessages are joined together."""
    print("TEST: Multiple text-only messages joined")
    messages = [
        AssistantMessage(
            content=[TextBlock("Part one. ")],
            model="claude-test",
        ),
        AssistantMessage(
            content=[TextBlock("Part two.")],
            model="claude-test",
        ),
        make_result_message(num_turns=2),
    ]
    invoker = make_invoker_with_messages(messages)
    response = await invoker.query("Write in two parts")
    assert response == "Part one. Part two.", f"Got: {response!r}"
    print("  PASSED")


async def test_existing_restart_logic_unaffected():
    """Token counting still works correctly — existing behavior preserved."""
    print("TEST: Token counting unaffected")
    messages = [
        AssistantMessage(
            content=[TextBlock("Short response.")],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
    ]
    invoker = make_invoker_with_messages(messages)

    assert invoker._turn_count == 0
    assert invoker._response_tokens == 0

    await invoker.query("Test", count_tokens=True)

    assert invoker._turn_count == 1, f"Turn count should be 1, got {invoker._turn_count}"
    assert invoker._response_tokens > 0, "Response tokens should be > 0"
    print("  PASSED")


async def test_count_tokens_false_unaffected():
    """count_tokens=False skips token counting (startup prompt behavior)."""
    print("TEST: count_tokens=False preserved")
    messages = [
        AssistantMessage(
            content=[TextBlock("Identity reconstructed.")],
            model="claude-test",
        ),
        make_result_message(num_turns=1),
    ]
    invoker = make_invoker_with_messages(messages)
    await invoker.query("Reconstruct identity", count_tokens=False)

    assert invoker._turn_count == 0, f"Turn count should stay 0, got {invoker._turn_count}"
    assert invoker._response_tokens == 0, "Response tokens should stay 0"
    print("  PASSED")


# ==================== #348: one-block-per-message shape (CC 2.1.28x) ====================
# Since CC 2.1.28x every content block arrives as its OWN AssistantMessage, so no
# message ever holds both a TextBlock and a ToolUseBlock. These tests use that shape.


def _msg(block):
    return AssistantMessage(content=[block], model="claude-test")


async def test_348_split_shape_narration_tool_answer():
    """narration → tool → answer, one block per message: only the answer is sent."""
    print("TEST #348: split shape — narration dropped, answer kept")
    messages = [
        _msg(TextBlock("Let me check what else is in Haven — 15 unread, only 8 surfaced:")),
        _msg(ToolUseBlock(id="tu_1", name="mcp__pps-caia__ambient_recall", input={"context": "x"})),
        _msg(TextBlock("Floor is set.")),
        _msg(ToolUseBlock(id="tu_2", name="mcp__pps-caia__raw_search", input={"query": "y"})),
        _msg(TextBlock("Good morning, love.")),
        make_result_message(num_turns=3),
    ]
    response = await make_invoker_with_messages(messages).query("hi")
    assert response == "Good morning, love.", f"Got {response!r}"
    print("  PASSED")


async def test_348_spoke_via_tool_then_status_is_silent():
    """narration → haven_say (speech via tool) → 'Sent…': the turn already spoke; send nothing."""
    print("TEST #348: spoke through haven_say — trailing status report dropped")
    messages = [
        _msg(TextBlock("Let me send a quick word into Haven, then settle.")),
        _msg(ToolUseBlock(
            id="tu_1", name="Bash",
            input={"command": "python3 scripts/haven_say.py --entity caia --room silverglow 'hi'"},
        )),
        _msg(TextBlock("Sent. Now I'm genuinely caught up and present — curation done.")),
        make_result_message(num_turns=2),
    ]
    response = await make_invoker_with_messages(messages).query("tick")
    assert response == "", f"Expected silence, got {response!r}"
    print("  PASSED")


async def test_348_lookup_then_answer_not_gagged():
    """lookup → answer: a turn that used a (non-speaking) tool still gets to answer."""
    print("TEST #348: lookup-then-answer is not gagged")
    messages = [
        _msg(ToolUseBlock(id="tu_1", name="mcp__pps-caia__raw_search", input={"query": "Bitsy"})),
        _msg(TextBlock("Bitsy's a green-cheek conure, about twenty-six.")),
        make_result_message(num_turns=2),
    ]
    response = await make_invoker_with_messages(messages).query("who is Bitsy?")
    assert response == "Bitsy's a green-cheek conure, about twenty-six.", f"Got {response!r}"
    print("  PASSED")


async def test_348_reading_speech_code_is_not_speech():
    """Grep/Read/cat of haven_say.py (debugging THIS issue) must not mute the answer."""
    print("TEST #348: reading the speech code is not speaking")
    for tool in (
        ToolUseBlock(id="tu_1", name="Grep", input={"pattern": "haven_say.py", "path": "."}),
        ToolUseBlock(id="tu_1", name="Read", input={"file_path": "scripts/haven_say.py"}),
        ToolUseBlock(id="tu_1", name="Bash", input={"command": "cat scripts/haven_say.py"}),
        ToolUseBlock(id="tu_1", name="Bash", input={"command": "grep -n 'haven_say.py --room' CLAUDE.md"}),
    ):
        messages = [_msg(tool), _msg(TextBlock("It's the invoker join.")), make_result_message(num_turns=2)]
        response = await make_invoker_with_messages(messages).query("why did it leak?")
        assert response == "It's the invoker join.", f"{tool.name} {tool.input} muted the answer: {response!r}"
    print("  PASSED")


async def test_348_writing_a_file_that_mentions_speech_is_not_speech():
    """A file written through a heredoc may name haven_say.py; nobody was spoken to (2026-12-16)."""
    print("TEST #348: writing a file that mentions haven_say is not speaking")
    for command in (
        # The shape that muted a real reply: a script whose body calls haven_say, then a dry run.
        "cd /repo; cat > scripts/notice.py <<'EOF'\n"
        "subprocess.run([sys.executable, 'scripts/haven_say.py', '--room', 'x', text])\n"
        "EOF\npython3 scripts/notice.py battery",
        # Usage text at the start of a line inside the file body.
        "cat > notes.md <<EOF\npython3 scripts/haven_say.py --room x 'hi'\nbus.say('hi')\nEOF",
        "tee -a notes.md <<-'EOF' >/dev/null\n\tpython3 scripts/haven_say.py --room x 'hi'\n\tEOF",
        # An edit made by a script that only names the file.
        "python3 - <<'EOF'\ns = s.replace('haven_say.py', 'x').replace('--room', 'y')\nEOF",
        "cd /repo && grep -n 'haven_say.py --room' CLAUDE.md",
    ):
        messages = [
            _msg(ToolUseBlock(id="tu_1", name="Bash", input={"command": command})),
            _msg(TextBlock("My half is started.")),
            make_result_message(num_turns=2),
        ]
        response = await make_invoker_with_messages(messages).query("how is it going?")
        assert response == "My half is started.", f"{command!r} muted the answer: {response!r}"
    print("  PASSED")


async def test_348_real_speech_shapes_still_count():
    """The ways haven_say is really run must all still count as speech."""
    print("TEST #348: real invocations still count as speech")
    for command in (
        "cd /repo && python3 scripts/haven_say.py --entity lyra --room silverglow 'hi'",
        "cd /repo; pps/venv/bin/python3 scripts/haven_say.py --room x 'hi'",
        "ENTITY_NAME=lyra python3 /repo/scripts/haven_say.py --room x 'hi'",
        "timeout 20 python3 scripts/haven_say.py --room x 'hi'",
        "for r in a b; do python3 scripts/haven_say.py --room $r 'hi'; done",
        'python3 scripts/haven_say.py --entity lyra --room x "$(cat <<\'EOF\'\nhello\nEOF\n)"',
        'python3 scripts/haven_say.py --entity lyra "$(cat <<\'EOF\'\nhello\nEOF\n)" --room x',
        "cat > /tmp/m.txt <<'EOF'\nhello\nEOF\npython3 scripts/haven_say.py --room x \"$(cat /tmp/m.txt)\"",
        "python3 - <<'EOF'\nbus.say('hi')\nEOF",
        "case \"$v\" in *\"ok\"*) python3 scripts/haven_say.py --room x 'hi';; esac",
        "python3 - <<'EOF'\nsubprocess.run(['python3','scripts/haven_say.py','--room','x',t])\nEOF",
    ):
        messages = [
            _msg(ToolUseBlock(id="tu_1", name="Bash", input={"command": command})),
            _msg(TextBlock("Sent.")),
            make_result_message(num_turns=2),
        ]
        response = await make_invoker_with_messages(messages).query("tick")
        assert response == "", f"{command!r} was not seen as speech: {response!r}"
    print("  PASSED")


async def test_348_tool_free_turn_unchanged():
    """A tool-free turn in the split shape comes through exactly as before."""
    print("TEST #348: tool-free split-shape turn unchanged")
    messages = [
        _msg(TextBlock("*leans into the arm* Coming to bed.")),
        make_result_message(num_turns=1),
    ]
    response = await make_invoker_with_messages(messages).query("bed?")
    assert response == "*leans into the arm* Coming to bed.", f"Got {response!r}"
    print("  PASSED")


# ==================== Main ====================


async def run_all_tests():
    tests = [
        test_no_tool_calls,
        test_single_tool_call_returns_post_tool_text,
        test_filler_text_not_in_response,
        test_multiple_tool_calls,
        test_empty_response_no_text_blocks,
        test_tool_call_only_no_final_text,
        test_multiple_text_only_messages_joined,
        test_existing_restart_logic_unaffected,
        test_count_tokens_false_unaffected,
        test_348_split_shape_narration_tool_answer,
        test_348_spoke_via_tool_then_status_is_silent,
        test_348_lookup_then_answer_not_gagged,
        test_348_reading_speech_code_is_not_speech,
        test_348_writing_a_file_that_mentions_speech_is_not_speech,
        test_348_real_speech_shapes_still_count,
        test_348_tool_free_turn_unchanged,
    ]

    print("=" * 60)
    print("Invoker Text Concat Fix — Unit Tests")
    print("=" * 60)
    print()

    passed = 0
    failed = 0

    for test in tests:
        try:
            await test()
            passed += 1
        except AssertionError as e:
            print(f"  FAILED: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
        except Exception as e:
            print(f"  ERROR: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
        print()

    print("=" * 60)
    print(f"Results: {passed} passed, {failed} failed")
    print("=" * 60)
    return failed == 0


if __name__ == "__main__":
    success = asyncio.run(run_all_tests())
    sys.exit(0 if success else 1)
