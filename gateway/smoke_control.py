"""Local gateway smoke-control channel.

This is intentionally loopback-only and token-protected. It lets local
diagnostics inject a synthetic platform MessageEvent into the *running*
GatewayRunner, so the normal gateway/session/agent/tool pipeline executes
without needing Telegram polling or another real user account.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home
from utils import atomic_json_write

CONTROL_FILENAME = "gateway_smoke_control.json"
CONTROL_HOST = "127.0.0.1"


def control_file_path() -> Path:
    return get_hermes_home() / CONTROL_FILENAME


def read_control_file() -> dict[str, Any]:
    path = control_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Gateway smoke control is not available. Restart the gateway after "
            "this update, then run the smoke again."
        ) from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid gateway smoke control file: {path}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid gateway smoke control payload: {path}")
    return data


async def send_smoke_request(payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    control = read_control_file()
    host = str(control.get("host") or CONTROL_HOST)
    port = int(control.get("port") or 0)
    token = str(control.get("token") or "")
    if not port or not token:
        raise RuntimeError("Gateway smoke control file is missing host/port/token.")

    request = dict(payload)
    request["token"] = token

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port),
        timeout=min(max(timeout, 1.0), 10.0),
    )
    try:
        writer.write((json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    if not line:
        raise RuntimeError("Gateway smoke control closed without a response.")
    try:
        response = json.loads(line.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Gateway smoke control returned invalid JSON.") from exc
    if not isinstance(response, dict):
        raise RuntimeError("Gateway smoke control returned a non-object response.")
    return response


class GatewaySmokeControlServer:
    """Small JSON-line control server owned by the live GatewayRunner."""

    def __init__(self, runner: Any) -> None:
        self.runner = runner
        self.token = secrets.token_urlsafe(32)
        self._server: asyncio.AbstractServer | None = None
        self._path = control_file_path()

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_client,
            host=CONTROL_HOST,
            port=0,
        )
        sockets = self._server.sockets or []
        if not sockets:
            raise RuntimeError("gateway smoke control server did not bind a socket")
        port = int(sockets[0].getsockname()[1])
        atomic_json_write(
            self._path,
            {
                "pid": os.getpid(),
                "host": CONTROL_HOST,
                "port": port,
                "token": self.token,
                "created_at": time.time(),
            },
            mode=0o600,
        )

    async def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        try:
            current = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(current, dict) and int(current.get("pid") or 0) == os.getpid():
                self._path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except Exception:
            # Best-effort cleanup only; shutdown must not be blocked by this.
            pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not line:
                return
            try:
                request = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                response = {"ok": False, "error": "invalid_json"}
            else:
                response = await self._dispatch(request)
            writer.write((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as exc:
            try:
                writer.write(
                    (
                        json.dumps(
                            {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:500]},
                            separators=(",", ":"),
                        )
                        + "\n"
                    ).encode("utf-8")
                )
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"ok": False, "error": "invalid_request"}
        if request.get("token") != self.token:
            return {"ok": False, "error": "unauthorized"}

        action = str(request.get("action") or "turn").strip().lower()
        if action == "ping":
            return {"ok": True, "pid": os.getpid()}
        if action != "turn":
            return {"ok": False, "error": f"unknown_action:{action}"}
        return await self._run_turn(request)

    async def _run_turn(self, request: dict[str, Any]) -> dict[str, Any]:
        from gateway.config import Platform
        from gateway.platforms.base import MessageEvent, MessageType
        from gateway.session import SessionSource

        platform_name = str(request.get("platform") or "telegram").strip().lower()
        try:
            platform = Platform(platform_name)
        except Exception:
            return {"ok": False, "error": f"unknown_platform:{platform_name}"}

        text = str(request.get("message") or "")
        media_urls = [
            str(item)
            for item in (request.get("media_urls") or [])
            if str(item or "").strip()
        ]
        media_types = [
            str(item)
            for item in (request.get("media_types") or [])
            if str(item or "").strip()
        ]
        if not text.strip() and not media_urls:
            return {"ok": False, "error": "empty_message"}
        message_type_raw = str(request.get("message_type") or MessageType.TEXT.value).strip().lower()
        try:
            message_type = MessageType(message_type_raw)
        except Exception:
            return {"ok": False, "error": f"unknown_message_type:{message_type_raw}"}

        chat_id = str(request.get("chat_id") or "").strip()
        thread_id_raw = request.get("thread_id")
        thread_id = str(thread_id_raw).strip() if thread_id_raw not in (None, "") else None

        if not chat_id:
            home = self.runner.config.get_home_channel(platform)
            if home is not None:
                chat_id = str(home.chat_id)
                thread_id = thread_id or (str(home.thread_id) if home.thread_id else None)
        if not chat_id:
            return {"ok": False, "error": "missing_chat_id"}

        user_id = str(request.get("user_id") or "").strip()
        if not user_id and platform == Platform.TELEGRAM and chat_id.isdigit():
            user_id = chat_id

        chat_type = str(request.get("chat_type") or ("thread" if thread_id else "dm")).strip() or "dm"
        source = SessionSource(
            platform=platform,
            chat_id=chat_id,
            chat_name=str(request.get("chat_name") or "Smoke"),
            chat_type=chat_type,
            user_id=user_id or None,
            user_name=str(request.get("user_name") or "Smoke"),
            thread_id=thread_id,
        )
        deliver_response = bool(request.get("deliver_response"))
        event = MessageEvent(
            text=text,
            message_type=message_type,
            source=source,
            message_id=str(request.get("message_id") or f"smoke-{int(time.time() * 1000)}"),
            media_urls=media_urls,
            media_types=media_types,
            internal=bool(request.get("internal", False)),
            suppress_platform_delivery=not deliver_response,
        )

        started = time.time()
        response = await self.runner._handle_message(event)
        elapsed = time.time() - started

        session_id = None
        session_key = None
        try:
            session_entry = self.runner.session_store.get_or_create_session(source)
            session_id = session_entry.session_id
            session_key = session_entry.session_key
        except Exception:
            pass

        if deliver_response and response:
            adapter = self.runner.adapters.get(platform)
            if adapter is None:
                return {
                    "ok": False,
                    "error": "missing_adapter",
                    "platform": platform.value,
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "session_id": session_id,
                    "session_key": session_key,
                    "elapsed_seconds": round(elapsed, 3),
                    "response": str(response),
                }
            metadata = {}
            if thread_id:
                metadata["thread_id"] = thread_id
            send_result = await adapter.send(chat_id, str(response), metadata=metadata or None)
            if getattr(send_result, "success", True) is False:
                return {
                    "ok": False,
                    "error": "delivery_failed",
                    "detail": getattr(send_result, "error", None),
                    "platform": platform.value,
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "session_id": session_id,
                    "session_key": session_key,
                    "elapsed_seconds": round(elapsed, 3),
                    "response": str(response),
                }

        return {
            "ok": True,
            "platform": platform.value,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "session_id": session_id,
            "session_key": session_key,
            "elapsed_seconds": round(elapsed, 3),
            "response": None if response is None else str(response),
        }
