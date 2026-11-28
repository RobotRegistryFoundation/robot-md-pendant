import asyncio, json, sys
from pathlib import Path
import pytest, websockets
from pendantd.server import Server
from pendantd.mcp_bridge import MCPBridge
from pendantd.protocol import validate

MOCK = str(Path(__file__).parent / "fixtures" / "mcp_mock.py")


class _NoEstopMCP:
    """An MCP server with the tools robot-md-mcp actually registers today."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_tools(self) -> list[dict]:
        return [{"name": "validate"}, {"name": "render"}, {"name": "doctor_summary"}]

    async def call_tool(self, name: str, args: dict) -> dict:
        self.calls.append(name)
        raise AssertionError(f"pendant called unregistered tool {name!r}")


class _FailingEstopMCP:
    """Registers estop, but the call blows up (transport dead, server crashed)."""

    async def list_tools(self) -> list[dict]:
        return [{"name": "estop"}]

    async def call_tool(self, name: str, args: dict) -> dict:
        raise TimeoutError("no answer from the robot")


@pytest.mark.asyncio
async def test_soft_stop_calls_estop_and_marks_session():
    bridge = MCPBridge(command=[sys.executable, MOCK])
    await bridge.start()
    try:
        server = Server(host="127.0.0.1", port=0, mcp=bridge)
        async with server.run() as addr:
            async with websockets.connect(f"ws://{addr}?id=t") as ws:
                await ws.recv()  # hello
                await ws.send(json.dumps({"v": 1, "type": "soft_stop"}))
                status = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                assert status["type"] == "status"
                assert status["estopped"] is True
                assert status["stop"] == "stopped"
                validate(status)
        assert server.sessions["t"].estopped is True
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_soft_stop_without_estop_tool_reports_stop_not_confirmed():
    """No estop tool registered: say so, never display a stop that did not happen."""
    mcp = _NoEstopMCP()
    server = Server(host="127.0.0.1", port=0, mcp=mcp)
    async with server.run() as addr:
        async with websockets.connect(f"ws://{addr}?id=t") as ws:
            await ws.recv()  # hello
            await ws.send(json.dumps({"v": 1, "type": "soft_stop"}))
            status = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
    assert status["type"] == "status"
    assert status["stop"] == "stop_not_confirmed"
    assert status["estopped"] is False
    assert status["reason"] == "estop_tool_not_registered"
    validate(status)
    assert mcp.calls == []  # never call a tool the server does not register
    assert server.sessions["t"].estopped is False


@pytest.mark.asyncio
async def test_soft_stop_reports_the_exception_class_when_the_call_fails():
    server = Server(host="127.0.0.1", port=0, mcp=_FailingEstopMCP())
    async with server.run() as addr:
        async with websockets.connect(f"ws://{addr}?id=t") as ws:
            await ws.recv()  # hello
            await ws.send(json.dumps({"v": 1, "type": "soft_stop"}))
            status = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
    assert status["stop"] == "stop_not_confirmed"
    assert status["estopped"] is False
    assert status["reason"] == "TimeoutError"
    validate(status)
    assert server.sessions["t"].estopped is False


@pytest.mark.asyncio
async def test_watchdog_timeout_invokes_mcp_estop_and_latches():
    """Missed heartbeats must actually invoke MCP `estop` (best-effort software
    boundary stop, NOT an ISO 13850 hardware E-stop) and mark stop_confirmed."""
    calls: list[tuple[str, dict]] = []

    class _TrackingEstopMCP:
        async def list_tools(self) -> list[dict]:
            return [{"name": "estop"}, {"name": "estop_clear"}, {"name": "execute_capability"}]

        async def call_tool(self, name: str, args: dict) -> dict:
            calls.append((name, args))
            return {"content": [{"type": "text", "text": "ok"}]}

    mcp = _TrackingEstopMCP()
    server = Server(host="127.0.0.1", port=0, mcp=mcp)
    async with server.run() as addr:
        async with websockets.connect(f"ws://{addr}?id=wd") as ws:
            await ws.recv()  # hello
            # Exceed 300 ms watchdog without sending heartbeat
            status = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.5))
    assert status["type"] == "status"
    assert status["estopped"] is True
    assert status["stop"] == "stopped"
    assert status["reason"] == "heartbeat_timeout"
    validate(status)
    assert ("estop", {}) in calls
    assert server.sessions["wd"].estopped is True
    assert server.sessions["wd"].stop_confirmed is True


@pytest.mark.asyncio
async def test_estopped_session_blocks_buttons_prompts_and_voice():
    """While `session.estopped` is True, direct MCP buttons, prompt buttons,
    chat prompts, and pendant voice utterances must all be refused."""
    mcp_calls: list[str] = []
    agent_prompts: list[str] = []

    class _TrackingMCP:
        async def list_tools(self) -> list[dict]:
            return [{"name": "estop"}, {"name": "estop_clear"}, {"name": "execute_capability"}]

        async def call_tool(self, name: str, args: dict) -> dict:
            mcp_calls.append(name)
            return {"content": [{"type": "text", "text": "ok"}]}

    class _FakeAgent:
        async def run_turn(self, prompt: str):
            agent_prompts.append(prompt)
            if False:
                yield None

    class _FakeWhisper:
        async def transcribe(self, data: bytes) -> str:
            return "move arm"

    buttons = [
        {"label": "Home", "type": "direct_mcp", "tool": "execute_capability", "args": {"capability": "arm.home"}},
        {"label": "Wave", "type": "prompt", "prompt": "wave hello"},
    ]
    server = Server(
        host="127.0.0.1",
        port=0,
        mcp=_TrackingMCP(),
        buttons=buttons,
        agent_factory=lambda _pid: _FakeAgent(),
        whisper=_FakeWhisper(),
    )
    async with server.run() as addr:
        async with websockets.connect(f"ws://{addr}?id=latch") as ws:
            await ws.recv()  # hello
            await ws.send(json.dumps({"v": 1, "type": "soft_stop"}))
            stopped = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert stopped["estopped"] is True

            # Direct MCP button refused
            await ws.send(json.dumps({"v": 1, "type": "button_press", "id": 0}))
            err1 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert err1["type"] == "error" and err1["code"] == "estopped"
            validate(err1)

            # Prompt button refused
            await ws.send(json.dumps({"v": 1, "type": "button_press", "id": 1}))
            err2 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert err2["type"] == "error" and err2["code"] == "estopped"
            validate(err2)

            # Chat prompt refused
            await ws.send(json.dumps({"v": 1, "type": "chat_prompt", "text": "pick up brick"}))
            err3 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert err3["type"] == "error" and err3["code"] == "estopped"
            validate(err3)

            # Pendant voice refused
            await ws.send(json.dumps({"v": 1, "type": "voice_state", "state": "recording"}))
            err4 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert err4["type"] == "error" and err4["code"] == "estopped"
            validate(err4)

            assert mcp_calls == ["estop"]
            assert agent_prompts == []

            # Clear stop with confirm:true -> direct MCP button now executes
            await ws.send(json.dumps({"v": 1, "type": "stop_clear", "confirm": True}))
            cleared = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert cleared["estopped"] is False

            await ws.send(json.dumps({"v": 1, "type": "button_press", "id": 0}))
            started = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            finished = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            assert started["type"] == "tool_call" and finished["status"] == "ok"
            assert "execute_capability" in mcp_calls


@pytest.mark.asyncio
async def test_voice_loop_refuses_utterance_when_estopped():
    from pendantd.voice.loop import VoiceLoop

    class _DummyRouter:
        active_input = None
        active_output = None
        async def read(self) -> bytes:
            return b"\x00" * 320
        async def write(self, chunk: bytes) -> None:
            pass

    class _DummyWake:
        vocabulary = ["claude"]
        def feed(self, pcm: bytes) -> list[dict]:
            return []
        def set_vocabulary(self, v: list[str]) -> None:
            self.vocabulary = list(v)

    class _DummyWhisper:
        async def transcribe(self, data: bytes) -> str:
            raise AssertionError("whisper should not run while estopped")

    class _DummyAgent:
        async def query(self, text: str) -> str:
            raise AssertionError("agent should not run while estopped")

    class _DummyPiper:
        async def synthesize(self, text: str):
            if False:
                yield b""

    loop = VoiceLoop(
        router=_DummyRouter(),
        wake=_DummyWake(),
        endpoint_factory=lambda cb: None,
        whisper=_DummyWhisper(),
        agent=_DummyAgent(),
        piper=_DummyPiper(),
        is_estopped=lambda: True,
    )
    await loop._handle_utterance()


def test_default_mcp_command_uses_robot_md_mcp_entrypoint(monkeypatch):
    from pendantd.__main__ import _mcp_command

    monkeypatch.delenv("PENDANTD_MCP_CMD", raising=False)
    assert _mcp_command("/etc/robot/ROBOT.md") == ["robot-md", "mcp", "/etc/robot/ROBOT.md"]

    monkeypatch.setenv("PENDANTD_MCP_CMD", "python3 -m robot_md mcp")
    assert _mcp_command("/etc/robot/ROBOT.md") == ["python3", "-m", "robot_md", "mcp", "/etc/robot/ROBOT.md"]
