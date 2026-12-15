"""The claude-code provider: Claude Code answers (on a Claude plan), with labb's tools given to
it as an in-process MCP server. The SDK is faked here: no CLI, no network."""

import sys
import types

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


from labb import claude_code, llm, tools as toolsets


@pytest.fixture
def sdk(monkeypatch):
    """A stand-in for claude_agent_sdk: it records the options and calls the first MCP tool"""

    calls = {}

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class ToolUseBlock:
        def __init__(self, name, input):
            self.name, self.input = name, input

    class AssistantMessage:
        def __init__(self, content):
            self.content = content

    class ResultMessage:
        def __init__(self, subtype="success", usage=None, result=""):
            self.subtype, self.usage, self.result = subtype, usage or {}, result

    class ClaudeAgentOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def tool(name, description, schema):
        def decorate(function):
            return {"name": name, "description": description, "schema": schema, "run": function}
        return decorate

    def create_sdk_mcp_server(name, **kwargs):
        return {"name": name, **kwargs}

    async def query(prompt, options):
        calls["prompt"], calls["options"] = prompt, options
        tools = options.mcp_servers["labb"]["tools"] if options.mcp_servers else []
        listing = next((entry for entry in tools if entry["name"] == "list_files"), tools[0] if tools else None)
        if listing is not None:
            calls["tool_result"] = await listing["run"]({"path": "."})
        yield AssistantMessage([TextBlock("The files are here.")])
        yield ResultMessage(subtype="success", usage={"input_tokens": 10, "output_tokens": 4})

    module = types.SimpleNamespace(query=query, tool=tool, create_sdk_mcp_server=create_sdk_mcp_server,
                                    ClaudeAgentOptions=ClaudeAgentOptions, AssistantMessage=AssistantMessage,
                                    ResultMessage=ResultMessage, TextBlock=TextBlock, ToolUseBlock=ToolUseBlock)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", module)
    return calls


def test_only_the_toolsets_that_need_no_approval_go_to_claude_code():
    offered = toolsets.tools_for(True, None)
    kept = {tool.name for tool in claude_code.safe_tools(offered)}
    assert {"list_files", "read_file", "read_notes"} <= kept
    # These ask the user first, which one model call can't do
    assert not kept & {"edit_file", "write_file", "run_command", "ask_user"}


def test_an_apps_chat_gives_claude_code_the_apps_tools():
    """Building the app is what its chat is for: those tools never ask, so Claude Code has them there"""
    from labb.server import app  # noqa: F401  (gives the app's tools their backend, as the server does)
    allowed = toolsets.offered_for({"configurable": {"user_id": "u1", "app": {"id": "0123456789ab"}, "app_tester": True}})
    kept = {tool.name for tool in claude_code.safe_tools(toolsets.tools_for(False, allowed))}
    assert {"list_app_files", "write_app_file", "edit_app_file", "build_app", "look_at_app", "app_logs"} <= kept
    # The tester asks before it changes the app's data
    assert not kept & {tool.name for tool in toolsets.app_tester.TOOLS}
    # And nowhere else: a chat that isn't an app's has none of them
    elsewhere = {tool.name for tool in claude_code.safe_tools(toolsets.tools_for(False, toolsets.offered_for({"configurable": {"user_id": "u1"}})))}
    assert "build_app" not in elsewhere


def test_the_conversation_goes_as_one_prompt_with_its_system_prompt():
    system, said = claude_code.prompt_of([
        SystemMessage("You are labb."),
        HumanMessage("where is the config?"),
        AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": "a.txt"}, "id": "1"}]),
        ToolMessage("hello", name="read_file", tool_call_id="1"),
        HumanMessage("thanks"),
    ])
    assert system == "You are labb."
    assert said.startswith("The user: where is the config?")
    assert 'You: [called: read_file({"path": "a.txt"})]' in said
    assert "[read_file returned]\nhello" in said and said.endswith("The user: thanks")


def test_a_reply_comes_from_claude_code_with_the_runs_tools(sdk, monkeypatch, tmp_path):
    monkeypatch.setattr(claude_code, "_config", lambda: {"configurable": {"workdir": str(tmp_path)}})
    (tmp_path / "notes.txt").write_text("hi")
    chat = claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5", workdir=str(tmp_path))
    bound = chat.bind_tools(toolsets.tools_for(True, None))
    reply = bound.invoke([SystemMessage("You are labb."), HumanMessage("list the files")])

    assert reply.text == "The files are here."
    assert reply.usage_metadata["total_tokens"] == 14
    # Claude Code works on labb's working folder, with no tools of its own
    options = sdk["options"]
    assert options.cwd == str(tmp_path) and options.tools == [] and options.strict_mcp_config
    assert options.model == "claude-haiku-5-5" and options.system_prompt == {"type": "custom", "prompt": "You are labb."}
    assert all(name.startswith("mcp__labb__") for name in options.allowed_tools)
    # …and labb's own tool ran, here, with the run's config
    assert "notes.txt" in sdk["tool_result"]["content"][0]["text"]


def test_a_tool_that_fails_is_told_to_the_model_not_raised(sdk):
    from langchain_core.tools import tool as langchain_tool

    @langchain_tool("read_notes")
    def broken(path: str = "") -> str:
        """Reads the notes"""
        raise OSError("no notes here")

    chat = claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5")
    chat.bind_tools([broken]).invoke([HumanMessage("read the notes")])
    result = sdk["tool_result"]
    assert result["isError"] is True and "no notes here" in result["content"][0]["text"]


def test_a_failed_run_says_so(sdk, monkeypatch):
    module = sys.modules["claude_agent_sdk"]

    async def failing(prompt, options):
        yield module.ResultMessage(subtype="error_max_turns", result="too many turns", usage={})

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(**{**vars(module), "query": failing}))
    chat = claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5")
    with pytest.raises(RuntimeError, match="too many turns"):
        chat.bind_tools([]).invoke([HumanMessage("hi")])


def test_the_provider_is_there_when_it_is_asked_for(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE", "1")
    monkeypatch.setattr(llm, "CLAUDE_CODE", True)
    assert "claude-code" in llm.env_providers()
    monkeypatch.setattr(llm, "CLAUDE_CODE", False)
    assert "claude-code" not in llm.env_providers()


def test_its_models_are_offered_by_name(monkeypatch):
    provider = llm.Provider("claude-code", "claude_code")
    assert llm.models_of(provider) == [f"claude-code:{name}" for name in claude_code.MODELS]


def test_the_chat_hears_what_claude_code_does_as_it_goes(sdk, monkeypatch, tmp_path):
    """Claude Code's whole loop is one model call: its tool calls and text reach the chat as they
    happen, not only when it ends"""
    heard = []
    monkeypatch.setattr(claude_code, "_writer", lambda: heard.append)
    monkeypatch.setattr(claude_code, "_config", lambda: {"configurable": {"workdir": str(tmp_path)}})
    chat = claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5", workdir=str(tmp_path))
    reply = chat.bind_tools(toolsets.tools_for(True, None)).invoke([HumanMessage("list the files")])

    call, result, token = heard
    assert call["type"] == "tool_call" and call["name"] == "list_files" and call["args"] == {"path": "."}
    assert result["type"] == "tool_result" and result["id"] == call["id"] and not result["error"]
    assert token == {"type": "token", "content": "The files are here."}
    assert sdk["options"].include_partial_messages
    assert reply.text == "The files are here."


def test_streamed_text_and_thinking_are_passed_on_and_are_the_reply(sdk, monkeypatch):
    module = sys.modules["claude_agent_sdk"]

    class StreamEvent:
        def __init__(self, event, parent=None):
            self.event, self.parent_tool_use_id = event, parent

    def delta(kind, **fields):
        return StreamEvent({"type": "content_block_delta", "delta": {"type": kind, **fields}})

    text_start = StreamEvent({"type": "content_block_start", "content_block": {"type": "text"}})

    async def streaming(prompt, options):
        yield delta("thinking_delta", thinking="Looking…")
        yield text_start
        yield delta("text_delta", text="First ")
        yield delta("text_delta", text="part.")
        yield module.AssistantMessage([module.TextBlock("First part.")])
        # A subagent's text isn't the reply
        yield StreamEvent({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "inner"}}, parent="t1")
        yield text_start
        yield delta("text_delta", text="Done.")
        yield module.AssistantMessage([module.TextBlock("Done.")])
        yield module.ResultMessage(usage={})

    monkeypatch.setitem(sys.modules, "claude_agent_sdk",
                        types.SimpleNamespace(**{**vars(module), "query": streaming, "StreamEvent": StreamEvent}))
    heard = []
    monkeypatch.setattr(claude_code, "_writer", lambda: heard.append)
    reply = claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5").bind_tools([]).invoke([HumanMessage("hi")])

    assert heard[0] == {"type": "thinking", "content": "Looking…"}
    tokens = "".join(event["content"] for event in heard if event["type"] == "token")
    assert tokens == "First part.\n\nDone." == reply.text


def test_a_stop_ends_claude_code(sdk, monkeypatch):
    import threading

    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(claude_code, "_config", lambda: {"configurable": {"stop_requested": stop}})
    with pytest.raises(RuntimeError, match="stopped"):
        claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5").bind_tools([]).invoke([HumanMessage("hi")])


def test_the_runner_passes_claude_codes_progress_on(sdk, monkeypatch):
    """Through a real reply: what Claude Code does reaches the chat's events before the reply
    ends, and a stop keeps the text that streamed"""
    import threading
    from uuid import uuid4

    from labb import model, runner

    module = sys.modules["claude_agent_sdk"]
    stop = threading.Event()

    async def query(prompt, options):
        yield module.AssistantMessage([module.TextBlock("Looking at it.")])
        stop.set()
        yield module.AssistantMessage([module.TextBlock("never")])

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(**{**vars(module), "query": query}))
    monkeypatch.setattr(model, "model_with_tools", lambda *args, **kwargs: claude_code.Bound(
        claude_code.ClaudeCodeChat("claude-code:claude-haiku-5-5"), []))
    monkeypatch.setattr(model, "constrainer", lambda *args: None)
    events = []
    runner.run_reply(str(uuid4()), "Hi", stop, events.append, name=False)

    assert {"type": "token", "content": "Looking at it."} in events
    assert events[-1]["type"] == "stopped"
