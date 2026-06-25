from types import SimpleNamespace

import pytest

from gateway.smoke_control import (
    GatewaySmokeControlServer,
    control_file_path,
    send_smoke_request,
)
from gateway.config import Platform
from gateway.platforms.base import SendResult


class _FakeConfig:
    def get_home_channel(self, platform):
        return None


@pytest.mark.asyncio
async def test_smoke_control_runs_turn_in_live_runner(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    calls = []

    class FakeRunner:
        config = _FakeConfig()
        adapters = {}

        def __init__(self):
            self.session_store = SimpleNamespace(
                get_or_create_session=lambda _source: SimpleNamespace(
                    session_id="sess-smoke",
                    session_key="telegram:927418123",
                )
            )

        async def _handle_message(self, event):
            calls.append(event)
            return f"ok:{event.text}"

    server = GatewaySmokeControlServer(FakeRunner())
    await server.start()
    try:
        assert control_file_path().exists()
        result = await send_smoke_request(
            {
                "action": "turn",
                "platform": "telegram",
                "chat_id": "927418123",
                "message": "smoke hello",
            },
            timeout=3,
        )
    finally:
        await server.stop()

    assert result["ok"] is True
    assert result["response"] == "ok:smoke hello"
    assert result["session_id"] == "sess-smoke"
    assert calls
    assert calls[0].source.platform.value == "telegram"
    assert calls[0].source.chat_id == "927418123"
    assert calls[0].source.user_id == "927418123"
    assert calls[0].internal is False
    assert calls[0].suppress_platform_delivery is True
    assert not control_file_path().exists()


@pytest.mark.asyncio
async def test_smoke_control_can_inject_photo_event(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    calls = []

    class FakeRunner:
        config = _FakeConfig()
        adapters = {}

        def __init__(self):
            self.session_store = SimpleNamespace(
                get_or_create_session=lambda _source: SimpleNamespace(
                    session_id="sess-image-smoke",
                    session_key="telegram:990104350",
                )
            )

        async def _handle_message(self, event):
            calls.append(event)
            return "ok:image"

    server = GatewaySmokeControlServer(FakeRunner())
    await server.start()
    try:
        result = await send_smoke_request(
            {
                "action": "turn",
                "platform": "telegram",
                "chat_id": "990104350",
                "message": "smoke image",
                "message_type": "photo",
                "media_urls": ["/tmp/hermes-smoke-image.png"],
                "media_types": ["image/png"],
            },
            timeout=3,
        )
    finally:
        await server.stop()

    assert result["ok"] is True
    assert result["response"] == "ok:image"
    assert calls[0].message_type.value == "photo"
    assert calls[0].media_urls == ["/tmp/hermes-smoke-image.png"]
    assert calls[0].media_types == ["image/png"]


@pytest.mark.asyncio
async def test_smoke_control_deliver_response_uses_adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    sends = []

    class FakeAdapter:
        async def send(self, chat_id, content, metadata=None):
            sends.append((chat_id, content, metadata))
            return SendResult(success=True, message_id="sent-1")

    class FakeRunner:
        config = _FakeConfig()
        adapters = {Platform.TELEGRAM: FakeAdapter()}

        def __init__(self):
            self.session_store = SimpleNamespace(
                get_or_create_session=lambda _source: SimpleNamespace(
                    session_id="sess-smoke",
                    session_key="telegram:927418123",
                )
            )

        async def _handle_message(self, event):
            assert event.suppress_platform_delivery is False
            return f"ok:{event.text}"

    server = GatewaySmokeControlServer(FakeRunner())
    await server.start()
    try:
        result = await send_smoke_request(
            {
                "action": "turn",
                "platform": "telegram",
                "chat_id": "927418123",
                "message": "smoke hello",
                "deliver_response": True,
            },
            timeout=3,
        )
    finally:
        await server.stop()

    assert result["ok"] is True
    assert result["response"] == "ok:smoke hello"
    assert sends == [("927418123", "ok:smoke hello", None)]


@pytest.mark.asyncio
async def test_smoke_control_deliver_response_reports_send_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    class FakeAdapter:
        async def send(self, chat_id, content, metadata=None):
            return SendResult(success=False, error="chat not found")

    class FakeRunner:
        config = _FakeConfig()
        adapters = {Platform.TELEGRAM: FakeAdapter()}

        def __init__(self):
            self.session_store = SimpleNamespace(
                get_or_create_session=lambda _source: SimpleNamespace(
                    session_id="sess-smoke",
                    session_key="telegram:927418123",
                )
            )

        async def _handle_message(self, event):
            return f"ok:{event.text}"

    server = GatewaySmokeControlServer(FakeRunner())
    await server.start()
    try:
        result = await send_smoke_request(
            {
                "action": "turn",
                "platform": "telegram",
                "chat_id": "927418123",
                "message": "smoke hello",
                "deliver_response": True,
            },
            timeout=3,
        )
    finally:
        await server.stop()

    assert result["ok"] is False
    assert result["error"] == "delivery_failed"
    assert result["detail"] == "chat not found"
    assert result["response"] == "ok:smoke hello"


@pytest.mark.asyncio
async def test_smoke_control_rejects_bad_token(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    class FakeRunner:
        config = _FakeConfig()
        adapters = {}
        session_store = SimpleNamespace()

        async def _handle_message(self, event):
            raise AssertionError("must not dispatch with bad token")

    server = GatewaySmokeControlServer(FakeRunner())
    await server.start()
    try:
        control = control_file_path().read_text(encoding="utf-8")
        assert "token" in control

        import asyncio
        import json

        reader, writer = await asyncio.open_connection("127.0.0.1", server._server.sockets[0].getsockname()[1])
        writer.write(
            json.dumps(
                {
                    "token": "wrong",
                    "action": "turn",
                    "platform": "telegram",
                    "chat_id": "927418123",
                    "message": "nope",
                }
            ).encode("utf-8")
            + b"\n"
        )
        await writer.drain()
        line = await reader.readline()
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()

    result = json.loads(line.decode("utf-8"))
    assert result == {"ok": False, "error": "unauthorized"}
