"""Bounded page/session state and CDP event collection."""
from __future__ import annotations

import base64
import copy
import itertools
import logging
import threading
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .cdp import CDPConnection, CDPError, PendingCommand

log = logging.getLogger(__name__)


def remote_value(value: dict) -> Any:
    if "value" in value:
        return value["value"]
    if "unserializableValue" in value:
        return {"type": value.get("type"), "value": value["unserializableValue"]}
    if value.get("subtype") == "null":
        return None
    return {k: value[k] for k in ("type", "subtype", "description", "objectId", "preview") if k in value}


@dataclass
class SessionState:
    id: str | None
    target: dict = field(default_factory=dict)
    contexts: dict[int, dict] = field(default_factory=dict)
    scripts: OrderedDict[str, dict] = field(default_factory=OrderedDict)
    breakpoints: dict[str, dict] = field(default_factory=dict)
    xhr_breakpoints: set[str] = field(default_factory=set)
    injections: dict[str, str] = field(default_factory=dict)
    paused: dict | None = None
    pause_version: int = 0
    ready: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None


class PageState:
    def __init__(self, target: dict, websocket_url: str, timeout: float = 10, max_records: int = 2000,
                 max_payload: int = 1_000_000):
        self.target = target
        self.max_records = max_records
        self.max_payload = max_payload
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.sessions: dict[str | None, SessionState] = {None: SessionState(None, target)}
        self.selected_frame: str | None = None
        self.frames: list[dict] = []
        self.navigation = 0
        self.lifecycle: deque[dict] = deque(maxlen=200)
        self.requests: OrderedDict[int, dict] = OrderedDict()
        self.request_keys: dict[tuple, int] = {}
        self.messages: OrderedDict[int, dict] = OrderedDict()
        self.sockets: OrderedDict[int, dict] = OrderedDict()
        self.socket_keys: dict[tuple, int] = {}
        self._ids = itertools.count(1)
        self.evaluations: OrderedDict[int, PendingCommand] = OrderedDict()
        self._workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="python-cdp-events")
        self.connection = CDPConnection(websocket_url, self._event, timeout)
        try:
            self._initialize(None)
        except Exception:
            self.close()
            raise

    def command(self, method: str, params: dict | None = None, session: SessionState | None = None,
                timeout: float | None = None) -> dict:
        return self.connection.command(method, params, session.id if session else None, timeout)

    def _initialize(self, sid: str | None) -> None:
        session = self.sessions[sid]
        try:
            for method, params in (
                ("Page.enable", {}), ("Page.setLifecycleEventsEnabled", {"enabled": True}),
                ("Runtime.enable", {}), ("Debugger.enable", {"maxScriptsCacheSize": 10_000_000}),
                ("Network.enable", {"maxTotalBufferSize": 50_000_000, "maxResourceBufferSize": 5_000_000}),
                ("Log.enable", {}), ("Audits.enable", {}),
                ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}),
            ):
                try:
                    self.command(method, params, session)
                except CDPError:
                    if method in ("Runtime.enable", "Debugger.enable"):
                        raise
                    log.debug("Optional domain unavailable: %s", method)
        except Exception as exc:
            session.error = exc
            if sid is None:
                raise
            log.warning("Child target initialization failed: %s", exc)
        finally:
            session.ready.set()

    def _trim(self, records: OrderedDict) -> None:
        while records and (len(records) > self.max_records or next(iter(records.values()))["navigation"] < self.navigation - 2):
            records.popitem(last=False)

    def _message(self, kind: str, args: list, params: dict, sid: str | None) -> None:
        msgid = next(self._ids)
        self.messages[msgid] = {
            "msgid": msgid, "type": kind, "args": [remote_value(arg) for arg in args],
            "timestamp": params.get("timestamp"), "stackTrace": params.get("stackTrace"),
            "sessionId": sid, "navigation": self.navigation,
        }
        self._trim(self.messages)

    def _event(self, method: str, p: dict, sid: str | None) -> None:
        with self.changed:
            session = self.sessions.get(sid)
            if not session:
                return
            if method == "Target.attachedToTarget":
                child_id = p["sessionId"]
                self.sessions[child_id] = SessionState(child_id, p["targetInfo"])
                self._workers.submit(self._initialize, child_id)
            elif method == "Target.detachedFromTarget":
                self.sessions.pop(p["sessionId"], None)
            elif method == "Runtime.executionContextCreated":
                context = p["context"]
                session.contexts[context["id"]] = context
            elif method == "Runtime.executionContextDestroyed":
                session.contexts.pop(p["executionContextId"], None)
            elif method == "Runtime.executionContextsCleared":
                session.contexts.clear()
                session.scripts.clear()
                session.paused = None
            elif method == "Debugger.scriptParsed":
                session.scripts[p["scriptId"]] = p
                while len(session.scripts) > self.max_records:
                    session.scripts.popitem(last=False)
            elif method == "Debugger.globalObjectCleared":
                session.scripts.clear()
                session.paused = None
            elif method == "Debugger.paused":
                session.paused = p
                session.pause_version += 1
            elif method == "Debugger.resumed":
                session.paused = None
            elif method == "Debugger.breakpointResolved":
                bp = session.breakpoints.get(p["breakpointId"])
                if bp and p["location"] not in bp["locations"]:
                    bp["locations"].append(p["location"])
            elif method == "Page.frameNavigated" and sid is None and not p["frame"].get("parentId"):
                self.navigation += 1
                self.target["url"] = p["frame"]["url"]
                self.selected_frame = None
                self.frames = []
                for request in self.requests.values():
                    if request.get("loaderId") == p["frame"].get("loaderId"):
                        request["navigation"] = self.navigation
                for records in (self.requests, self.messages, self.sockets):
                    self._trim(records)
                self._workers.submit(self._restore_xhr, session)
            elif method == "Page.lifecycleEvent":
                self.lifecycle.append({**p, "sessionId": sid})
            elif method == "Runtime.consoleAPICalled":
                self._message({"warning": "warn"}.get(p["type"], p["type"]), p.get("args", []), p, sid)
            elif method == "Runtime.exceptionThrown":
                details = p["exceptionDetails"]
                self._message("error", [details.get("exception", {"value": details.get("text")})],
                              {**p, "stackTrace": details.get("stackTrace")}, sid)
            elif method == "Log.entryAdded":
                entry = p["entry"]
                # Runtime already reports JS console/errors; avoid duplicate records.
                if entry.get("source") != "javascript":
                    self._message({"warning": "warn"}.get(entry["level"], entry["level"]),
                                  [{"value": entry["text"]}], entry, sid)
            elif method == "Audits.issueAdded":
                self._message("issue", [{"value": p["issue"]}], p, sid)
            elif method.startswith("Network.webSocket"):
                self._socket_event(method, p, sid)
            elif method.startswith("Network."):
                self._network_event(method, p, sid)
            self.changed.notify_all()

    def _restore_xhr(self, session: SessionState) -> None:
        with self.lock:
            urls = list(session.xhr_breakpoints)
        for url in urls:
            try:
                self.command("DOMDebugger.setXHRBreakpoint", {"url": url}, session)
            except Exception:
                log.debug("Could not restore XHR breakpoint", exc_info=True)

    def _network_event(self, method: str, p: dict, sid: str | None) -> None:
        key = (sid, p.get("requestId"))
        if method == "Network.requestWillBeSent":
            previous = self.requests.get(self.request_keys.get(key))
            if previous and "redirectResponse" in p:
                previous.update(response=p["redirectResponse"], finished=True, redirected=True)
            reqid = next(self._ids)
            self.request_keys[key] = reqid
            self.requests[reqid] = {
                "reqid": reqid, "cdpRequestId": p["requestId"], "sessionId": sid,
                "navigation": self.navigation, "request": p["request"], "resourceType": p.get("type", "Other").lower(),
                "initiator": p.get("initiator", {}), "timestamp": p.get("timestamp"),
                "loaderId": p.get("loaderId"), "frameId": p.get("frameId"), "finished": False,
            }
            self._trim(self.requests)
            self.request_keys = {k: v for k, v in self.request_keys.items() if v in self.requests}
        else:
            request = self.requests.get(self.request_keys.get(key))
            if not request:
                return
            if method == "Network.responseReceived":
                request["response"] = p["response"]
                request["resourceType"] = p.get("type", "Other").lower()
            elif method == "Network.requestWillBeSentExtraInfo":
                request["requestHeaders"] = p.get("headers", {})
            elif method == "Network.responseReceivedExtraInfo":
                request["responseHeaders"] = p.get("headers", {})
            elif method == "Network.loadingFinished":
                request.update(finished=True, encodedDataLength=p.get("encodedDataLength"))
            elif method == "Network.loadingFailed":
                request.update(finished=True, errorText=p.get("errorText"), canceled=p.get("canceled", False))

    def _socket_event(self, method: str, p: dict, sid: str | None) -> None:
        key = (sid, p.get("requestId"))
        if method == "Network.webSocketCreated":
            wsid = next(self._ids)
            self.socket_keys[key] = wsid
            self.sockets[wsid] = {
                "wsid": wsid, "url": p["url"], "sessionId": sid, "navigation": self.navigation,
                "status": "connecting", "initiator": p.get("initiator"), "frames": deque(maxlen=self.max_records),
                "nextFrameIndex": 0,
            }
            self._trim(self.sockets)
            self.socket_keys = {k: v for k, v in self.socket_keys.items() if v in self.sockets}
            return
        socket = self.sockets.get(self.socket_keys.get(key))
        if not socket:
            return
        if method == "Network.webSocketHandshakeResponseReceived":
            socket.update(status="open", response=p.get("response"))
        elif method == "Network.webSocketClosed":
            socket["status"] = "closed"
        elif method == "Network.webSocketFrameError":
            socket["error"] = p.get("errorMessage")
        elif method in ("Network.webSocketFrameSent", "Network.webSocketFrameReceived"):
            response = p["response"]
            payload = response.get("payloadData", "")
            try:
                raw = base64.b64decode(payload) if response["opcode"] != 1 else payload.encode("utf-8")
            except ValueError:
                raw = payload.encode("utf-8")
            socket["frames"].append({
                "frameIndex": socket["nextFrameIndex"], "direction": "sent" if method.endswith("Sent") else "received",
                "timestamp": p["timestamp"] * 1000, "opcode": response["opcode"], "mask": response.get("mask"),
                "payloadData": payload[:self.max_payload], "size": len(raw), "head4B": raw[:4].hex(),
                "truncated": len(payload) > self.max_payload,
            })
            socket["nextFrameIndex"] += 1

    def active_session(self) -> SessionState:
        with self.lock:
            if self.selected_frame:
                for session in self.sessions.values():
                    if session.target.get("targetId") == self.selected_frame or any(
                        c.get("auxData", {}).get("frameId") == self.selected_frame for c in session.contexts.values()
                    ):
                        return session
                raise ValueError("Selected frame was detached or navigated. Call list_frames/select_frame again.")
            return self.sessions[None]

    def snapshot(self, records: OrderedDict, preserved: bool) -> list[dict]:
        with self.lock:
            return copy.deepcopy([v for v in records.values() if preserved or v["navigation"] == self.navigation])

    def close(self) -> None:
        self.connection.close()
        self._workers.shutdown(wait=True, cancel_futures=True)
