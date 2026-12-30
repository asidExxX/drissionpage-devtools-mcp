"""Small, multiplexed CDP transport. No Node runtime or browser automation bridge."""
from __future__ import annotations

import itertools
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

import websocket

log = logging.getLogger(__name__)


class CDPError(RuntimeError):
    pass


class CDPDisconnected(CDPError):
    pass


@dataclass
class PendingCommand:
    id: int
    method: str
    done: threading.Event = field(default_factory=threading.Event)
    response: dict[str, Any] | None = None
    error: Exception | None = None

    def result(self, timeout: float | None = None) -> dict[str, Any]:
        if not self.done.wait(timeout):
            raise TimeoutError(f"CDP {self.method} timed out; execution may still be running.")
        if self.error:
            raise self.error
        message = self.response or {}
        if "error" in message:
            error = message["error"]
            raise CDPError(f"{self.method}: {error.get('message', error)}")
        return message.get("result", {})


class CDPConnection:
    """One reader dispatches replies independently of paused/waiting tool calls.

    Event callbacks must only update state or enqueue work: never wait for CDP
    replies on the reader thread. Flattened child sessions share this transport.
    """

    def __init__(self, url: str, on_event: Callable[[str, dict, str | None], None], timeout: float = 10):
        self.timeout = timeout
        self._on_event = on_event
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._pending: dict[int, PendingCommand] = {}
        self._closed = threading.Event()
        self._ws = websocket.create_connection(
            url, timeout=timeout, suppress_origin=True,
            http_no_proxy=["localhost", "127.0.0.1", "::1"], enable_multithread=True,
        )
        self._ws.settimeout(1)
        self._reader = threading.Thread(target=self._read, name="python-cdp-reader", daemon=True)
        self._reader.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def start(self, method: str, params: dict | None = None, session_id: str | None = None) -> PendingCommand:
        with self._lock:
            if self.closed:
                raise CDPDisconnected("Browser CDP connection is closed. List/select pages to reconnect.")
            pending = PendingCommand(next(self._ids), method)
            self._pending[pending.id] = pending
            message: dict[str, Any] = {"id": pending.id, "method": method, "params": params or {}}
            if session_id:
                message["sessionId"] = session_id
            try:
                self._ws.send(json.dumps(message))
            except Exception as exc:
                self._pending.pop(pending.id, None)
                raise CDPDisconnected(str(exc)) from exc
            return pending

    def command(self, method: str, params: dict | None = None, session_id: str | None = None,
                timeout: float | None = None) -> dict:
        pending = self.start(method, params, session_id)
        try:
            return pending.result(self.timeout if timeout is None else timeout)
        finally:
            self.forget(pending)

    def forget(self, pending: PendingCommand) -> None:
        with self._lock:
            self._pending.pop(pending.id, None)

    def _read(self) -> None:
        error: Exception = CDPDisconnected("Browser closed the CDP connection.")
        try:
            while not self.closed:
                try:
                    raw = self._ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    break
                message = json.loads(raw)
                if "id" in message:
                    with self._lock:
                        pending = self._pending.pop(message["id"], None)
                    if pending:
                        pending.response = message
                        pending.done.set()
                elif "method" in message:
                    try:
                        self._on_event(message["method"], message.get("params", {}), message.get("sessionId"))
                    except Exception:
                        log.exception("CDP event handler failed: %s", message["method"])
        except Exception as exc:
            error = CDPDisconnected(str(exc))
        finally:
            self._closed.set()
            with self._lock:
                pending_commands = list(self._pending.values())
                self._pending.clear()
            for pending in pending_commands:
                pending.error = error
                pending.done.set()

    def close(self) -> None:
        self._closed.set()
        self._ws.close()
        if threading.current_thread() is not self._reader:
            self._reader.join(timeout=2)
