"""Claude Code as labb's model: the reply comes from Claude Code itself, on a Claude plan
(Pro/Max), with labb's own tools handed to it as an in-process MCP server (the Claude Agent
SDK). See docs/guide.md#claude-code.

Anthropic takes an OAuth token only from Claude Code, which is why this goes through the CLI
and not the API (llm.ClaudePlanChat): Claude Code brings its own agent loop and its own
billing, so labb's tools are given to it, and they run here (`tool.invoke`, as tool_node does),
with the run's config.

Only the toolsets in TOOLSETS are given: those that need nobody's approval. Edits, shell and
the browser ask the user first, and inside one model call there is no one to answer.
"""

import asyncio
import contextlib
import json
import os
import threading
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from labb import tool_calls

# What Claude Code's models are called here
MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")
# The toolsets Claude Code may use: the ones that run without asking the user. An app's chat also
# has its app's (apps: its files, builds, logs), its workflows' and its database's, which never ask; offered_for
# still gives them only there. Not the app tester, which asks before changing the app's data.
TOOLSETS = ("files", "web", "documents", "memory", "skills", "notes", "todo", "history", "apps", "app_workflows", "app_database")
# How many turns Claude Code may take inside one reply
MAX_TURNS = 40
MAX_RESULT_CHARS = 60_000


def available() -> bool:
    """Whether Claude Code can run here: the SDK importable and its CLI on the path"""
    import shutil

    try:
        import claude_agent_sdk  # noqa: F401
    except Exception:
        return False
    return shutil.which(os.getenv("CLAUDE_CLI", "claude")) is not None


def safe_tools(tools: list) -> list:
    """The tools labb may give Claude Code: its own toolsets that need no approval, whatever
    else the run allows"""
    from labb import tools as toolsets

    names = {tool.name for module in toolsets.TOOLSETS
             if module.__name__.rpartition(".")[2] in TOOLSETS for tool in module.TOOLS}
    return [tool for tool in tools if tool.name in names]


def _said(message: BaseMessage) -> str:
    """What a message says, as text for Claude Code (the tools it called included)"""
    content = message.content
    text = content if isinstance(content, str) else "\n".join(
        str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content).strip()
    if isinstance(message, AIMessage) and message.tool_calls:
        calls = "; ".join(f"{call['name']}({json.dumps(call.get('args'), ensure_ascii=False)})" for call in message.tool_calls)
        text = f"{text}\n[called: {calls}]".strip()
    if isinstance(message, ToolMessage):
        text = f"[{message.name} returned]\n{text}"
    return text


def prompt_of(messages: list[BaseMessage]) -> tuple[str, str]:
    """The system prompt and the conversation, as Claude Code takes them"""
    system = "\n\n".join(_said(message) for message in messages if isinstance(message, SystemMessage))
    turns = [f"{'The user' if isinstance(message, HumanMessage) else 'You'}: {_said(message)}"
             for message in messages if not isinstance(message, SystemMessage)]
    return system, "\n\n".join(turns) or "(no message)"


def _config() -> dict:
    """The run's config, for the tools (the working directory, the person's rules)"""
    try:
        from langgraph.config import get_config
        return get_config()
    except Exception:
        return {}


def _writer():
    """Where the reply's progress goes: the run's `custom` stream, which runner.run_reply passes
    on as the UIs' events (`progress`). Claude Code's whole loop is one model call, so without
    this the chat would show nothing until it ended."""
    try:
        from langgraph.config import get_stream_writer
        writer = get_stream_writer()
    except Exception:
        return lambda event: None

    def say(event: dict):
        try:
            writer({"progress": event})
        except Exception:
            pass

    return say


def _stopped(config: dict) -> bool:
    stop = (config.get("configurable") or {}).get("stop_requested")
    return stop is not None and stop.is_set()


def _mcp_tool(tool, config: dict, say=lambda event: None):
    """One of labb's tools, as an MCP tool for Claude Code. Its call and result are told to the
    chat as they happen, as labb's own tool calls are."""
    from claude_agent_sdk import tool as sdk_tool

    @sdk_tool(tool.name, (tool.description or tool.name)[:1000], tool_calls.schema_of(tool))
    async def call(args):
        call_id = f"cc-{uuid4().hex[:12]}"
        say({"type": "tool_call", "id": call_id, "name": tool.name, "args": args})
        try:
            if _stopped(config):
                raise RuntimeError("the reply was stopped")
            text = str(await asyncio.to_thread(tool.invoke, args, config))
            failed = text.startswith("Error:")
        except Exception as e:
            text, failed = f"Error: {e}", True
        say({"type": "tool_result", "id": call_id, "name": tool.name, "chars": len(text),
             "lines": len(text.splitlines()), "first_line": text.partition("\n")[0][:200], "error": failed})
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n[cut at {MAX_RESULT_CHARS} characters]"
        return {"content": [{"type": "text", "text": text}], **({"isError": True} if failed else {})}

    return call


class ClaudeCodeChat:
    """The model labb's loop sees. `bind_tools` keeps the tools to give Claude Code; `invoke`
    asks it for the reply, which comes back whole: Claude Code ran its own loop meanwhile."""

    kind = "claude_code"
    strict = False
    profile: dict = {}

    def __init__(self, model: str, workdir: str | None = None):
        self.model = model.split(":", 1)[1] if model.startswith(("claude-code:", "claude_code:")) else model
        self.workdir = workdir

    def bind_tools(self, tools, **kwargs):
        return Bound(self, safe_tools(tools))

    def with_config(self, *args, **kwargs):
        return self

    async def _ask(self, prompt: str, options, say=lambda event: None, config: dict | None = None) -> AIMessage:
        import claude_agent_sdk as sdk

        # The text as it streamed (partial messages), which is the reply when there is some, so
        # what the chat showed is what's saved
        said, streamed, usage, failure = [], [], {}, None
        stream_event = getattr(sdk, "StreamEvent", None)
        thinking_block = getattr(sdk, "ThinkingBlock", None)
        async with contextlib.aclosing(sdk.query(prompt=prompt, options=options)) as messages:
            async for message in messages:
                if config and _stopped(config):
                    # Closing the query ends Claude Code; runner sees the stop and keeps what streamed
                    raise RuntimeError("the reply was stopped")
                if stream_event is not None and isinstance(message, stream_event):
                    if message.parent_tool_use_id is None:
                        self._streamed(message.event or {}, streamed, say)
                elif isinstance(message, sdk.AssistantMessage):
                    for block in message.content:
                        if isinstance(block, sdk.TextBlock) and block.text:
                            said.append(block.text)
                            if stream_event is None or not streamed:
                                # No partial messages: each text comes whole
                                say({"type": "token", "content": ("\n\n" if len(said) > 1 else "") + block.text.strip()})
                        elif thinking_block is not None and isinstance(block, thinking_block) and not streamed and block.thinking:
                            # Without partial messages, the thinking comes whole
                            say({"type": "thinking", "content": block.thinking})
                elif isinstance(message, sdk.ResultMessage):
                    usage = message.usage or {}
                    if message.subtype != "success":
                        failure = message.result or message.subtype
        if failure and not said:
            raise RuntimeError(f"Claude Code: {failure}")
        text = "".join(streamed).strip() or "\n\n".join(part.strip() for part in said if part.strip())
        return AIMessage(content=text,
                         usage_metadata={"input_tokens": usage.get("input_tokens", 0),
                                         "output_tokens": usage.get("output_tokens", 0),
                                         "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
                                         "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0)},
                         response_metadata={"provider": "claude-code", "model": self.model})

    @staticmethod
    def _streamed(event: dict, streamed: list[str], say):
        """One of the API's stream events, told to the chat: text as tokens (a blank line between
        texts, as between turns), thinking as thinking"""
        kind = event.get("type")
        if kind == "content_block_start" and (event.get("content_block") or {}).get("type") == "text" and streamed:
            streamed.append("\n\n")
            say({"type": "token", "content": "\n\n"})
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                streamed.append(delta["text"])
                say({"type": "token", "content": delta["text"]})
            elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                say({"type": "thinking", "content": delta["thinking"]})


class Bound:
    """A model with its tools, as `bind_tools` returns it"""

    def __init__(self, chat: ClaudeCodeChat, tools: list):
        self.chat, self.tools = chat, tools

    def invoke(self, messages: list[BaseMessage], **options) -> AIMessage:
        from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server

        system, said = prompt_of(messages)
        config = _config()
        say = _writer()
        tools = [_mcp_tool(tool, config, say) for tool in self.tools]
        options = ClaudeAgentOptions(
            mcp_servers={"labb": create_sdk_mcp_server("labb", tools=tools)},
            allowed_tools=[f"mcp__labb__{tool.name}" for tool in self.tools],
            # Nothing of Claude Code's own: its tools would work on its own idea of the project
            tools=[], strict_mcp_config=True, setting_sources=[],
            permission_mode="bypassPermissions",
            system_prompt={"type": "custom", "prompt": system or "You are labb."},
            model=self.chat.model,
            cwd=self.chat.workdir or os.getcwd(),
            max_turns=MAX_TURNS,
            # Text and thinking as they're written, for the chat to show
            include_partial_messages=True,
        )
        return run(self.chat._ask(said, options, say, config))


def run(coroutine):
    """Runs the SDK's async query to the end, whatever thread labb's loop is on"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    # A loop already runs in this thread, so the query gets one of its own
    answer: dict = {}

    def work():
        try:
            answer["value"] = asyncio.run(coroutine)
        except BaseException as e:  # noqa: BLE001 - handed back to the caller
            answer["error"] = e

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join()
    if "error" in answer:
        raise answer["error"]
    return answer["value"]
