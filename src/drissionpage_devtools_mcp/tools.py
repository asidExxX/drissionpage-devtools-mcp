"""Python implementations for the public debugging tools."""
from __future__ import annotations

import base64
import copy
import time
from pathlib import Path

from . import debugger
from .config import LauncherConfig
from .proxy import http_request
from .state import PageState
from .websockets import analyze


def paginate(items: list, args: dict, default_size: int | None = None) -> dict:
    size = args.get("pageSize", default_size) or max(len(items), 1)
    index = args.get("pageIdx", 0)
    if size <= 0 or index < 0:
        raise ValueError("pageSize must be positive and pageIdx must be non-negative.")
    start = index * size
    return {"items": items[start:start + size], "total": len(items), "pageIdx": index, "pageSize": size,
            "hasMore": start + size < len(items)}


def navigate(page: PageState, args: dict, config: LauncherConfig) -> dict:
    kind = args.get("type", "url")
    if kind == "url" and not args.get("url"):
        raise ValueError("url is required for navigation of type=url.")
    timeout = (args.get("timeout") or config.timeout * 1000) / 1000
    if timeout <= 0:
        raise ValueError("timeout must be >= 0 milliseconds (0 uses the default).")
    root = page.sessions[None]
    for session in list(page.sessions.values()):
        if session.paused:
            page.command("Debugger.resume", session=session)
    page.selected_frame = None
    tree = page.command("Page.getFrameTree")["frameTree"]["frame"]
    with page.lock:
        marker = max((e.get("timestamp", 0) for e in page.lifecycle), default=0)
    deadline = time.monotonic() + timeout
    if kind == "url":
        response = page.command("Page.navigate", {"url": args["url"]}, timeout=timeout)
        if response.get("errorText"):
            raise RuntimeError(f"Navigation failed: {response['errorText']}")
        if response.get("isDownload"):
            return {"navigation": "download", **response}
        if not response.get("loaderId"):
            return {"navigation": "same-document", "url": args["url"], **response}
    elif kind == "reload":
        response = page.command("Page.reload", {"ignoreCache": args.get("ignoreCache", False)}, timeout=timeout)
    elif kind in ("back", "forward"):
        history = page.command("Page.getNavigationHistory")
        index = history["currentIndex"] + (-1 if kind == "back" else 1)
        if not 0 <= index < len(history["entries"]):
            return {"navigation": "history-boundary", "url": tree["url"]}
        response = page.command("Page.navigateToHistoryEntry", {"entryId": history["entries"][index]["id"]}, timeout=timeout)
    else:
        raise ValueError(f"Unsupported navigation type: {kind}")
    with page.changed:
        while True:
            if any(s.paused for s in page.sessions.values()):
                return {"navigation": "paused", "paused": True, "url": page.target.get("url"),
                        "note": "Navigation hit a breakpoint; inspect/resume to continue loading."}
            loaded = any(e["name"] == "DOMContentLoaded" and e["frameId"] == response.get("frameId", tree["id"])
                         and e.get("timestamp", 0) > marker
                         and (not response.get("loaderId") or e.get("loaderId") == response["loaderId"])
                         for e in page.lifecycle)
            if loaded:
                return {"navigation": "domcontentloaded", "url": page.target.get("url"), "paused": False}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Navigation timed out waiting for DOMContentLoaded. The page may still be loading; inspect before retrying.")
            if page.connection.closed:
                raise RuntimeError("Browser disconnected during navigation.")
            page.changed.wait(min(remaining, .1))


def list_frames(page: PageState) -> dict:
    found: dict[str, dict] = {}
    # Attached OOPIF sessions initialize on the event worker, never the reader.
    for session in list(page.sessions.values()):
        session.ready.wait(page.connection.timeout)
        if session.error:
            continue
        try:
            tree = page.command("Page.getFrameTree", session=session)["frameTree"]
        except Exception:
            if session.id is None:
                raise
            continue  # worker targets are not frames
        def visit(node: dict, depth: int, parent: str | None = None) -> None:
            frame = node["frame"]
            entry = {"frameId": frame["id"], "parentId": frame.get("parentId", parent), "depth": depth,
                     "name": frame.get("name", ""), "url": frame.get("url", ""), "sessionId": session.id}
            if frame["id"] not in found or session.id is not None:
                found[frame["id"]] = entry
            for child in node.get("childFrames", []):
                visit(child, depth + 1, frame["id"])
        visit(tree, 0)
    frames = list(found.values())
    # Child-session roots have depth=0 in their own tree; reconstruct global depth.
    for frame in frames:
        parent = frame.get("parentId")
        depth, seen = 0, set()
        while parent in found and parent not in seen:
            seen.add(parent)
            depth += 1
            parent = found[parent].get("parentId")
        frame["depth"] = depth
    with page.lock:
        page.frames = frames
        return {"frames": [{**frame, "frameIdx": i, "selected": frame["frameId"] == (page.selected_frame or frames[0]["frameId"])}
                           for i, frame in enumerate(frames)]}


def screenshot(page: PageState, args: dict) -> dict:
    if any(session.paused for session in page.sessions.values()):
        raise ValueError("Resume JavaScript before taking a screenshot.")
    fmt = args.get("format", "png")
    params = {"format": fmt, "captureBeyondViewport": args.get("fullPage", False)}
    if fmt == "jpeg" and args.get("quality") is not None:
        params["quality"] = int(args["quality"])
    if args.get("fullPage"):
        metrics = page.command("Page.getLayoutMetrics")
        rect = metrics.get("cssContentSize", metrics.get("contentSize"))
        params["clip"] = {**rect, "scale": 1}
    data = page.command("Page.captureScreenshot", params)["data"]
    if args.get("filePath"):
        path = Path(args["filePath"]).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))
        return {"filePath": str(path), "mimeType": f"image/{fmt}"}
    return {"_image": data, "mimeType": f"image/{fmt}"}


def matching_requests(page: PageState, args: dict, *, wait: bool = False) -> dict:
    """Read summaries under the event lock, without copying headers, bodies or stacks."""
    types = args.get("resourceTypes", [])
    methods = {method.upper() for method in args.get("methods", [])}
    url_filter = args.get("urlFilter", "").casefold()
    after = args.get("afterReqid", 0)
    wait_for_response = args.get("waitFor") == "response"
    timeout = (args.get("timeout") or page.connection.timeout * 1000) / 1000
    deadline = time.monotonic() + timeout
    with page.changed:
        while True:
            items = []
            for record in reversed(page.requests.values()):
                if record["reqid"] <= after:
                    break
                if not args.get("includePreservedRequests") and record["navigation"] != page.navigation:
                    continue
                req = record["request"]
                status = record.get("response", {}).get("status")
                if wait and not record["finished"] and not (wait_for_response and "response" in record):
                    continue
                if ((types and record["resourceType"] not in types)
                        or (methods and req["method"].upper() not in methods)
                        or (url_filter and url_filter not in req["url"].casefold())
                        or ("status" in args and args["status"] != status)):
                    continue
                item = {"reqid": record["reqid"], "url": req["url"], "method": req["method"],
                        "resourceType": record["resourceType"], "status": status,
                        "finished": record["finished"], "errorText": record.get("errorText")}
                if wait:
                    return item
                items.append(item)
            if not wait:
                return paginate(items, args, 20)
            if page.connection.closed:
                raise RuntimeError("Page disconnected while waiting for a request.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("No matching network request finished before the timeout.")
            page.changed.wait(min(remaining, .25))


def network_request(page: PageState, args: dict) -> dict:
    reqid = args.get("reqid")
    if reqid is None:
        raise ValueError("Specify reqid from list_network_requests. Native DevTools-panel selection is not exposed by CDP.")
    with page.lock:
        request = copy.deepcopy(page.requests.get(reqid))
    if not request:
        raise ValueError("Request not found or evicted. Call list_network_requests.")
    session = page.sessions.get(request["sessionId"])
    if not session:
        return {**request, "bodyUnavailable": "The frame session has detached."}
    if request.get("finished") and not request.get("redirected") and not request.get("errorText"):
        try:
            body = page.command("Network.getResponseBody", {"requestId": request["cdpRequestId"]}, session)
            request.update(body=body["body"][:page.max_payload], base64Encoded=body.get("base64Encoded", False),
                           bodyTruncated=len(body["body"]) > page.max_payload)
        except Exception as exc:
            request["bodyUnavailable"] = str(exc)
    if request["request"].get("hasPostData") and "postData" not in request["request"]:
        try:
            body = page.command("Network.getRequestPostData", {"requestId": request["cdpRequestId"]}, session)
            request["request"]["postData"] = body["postData"][:page.max_payload]
        except Exception as exc:
            request["postDataUnavailable"] = str(exc)
    return request


def websocket_tool(page: PageState, name: str, args: dict) -> dict:
    if name == "list_websocket_connections":
        sockets = page.snapshot(page.sockets, args.get("includePreservedConnections", False))
        items = [{k: v for k, v in s.items() if k not in ("frames", "nextFrameIndex")} | {"frameCount": len(s["frames"])}
                 for s in sockets if args.get("urlFilter", "").lower() in s["url"].lower()]
        return paginate(items, args)
    with page.lock:
        socket = copy.deepcopy(page.sockets.get(args["wsid"]))
    if not socket:
        raise ValueError("WebSocket not found or evicted. Call list_websocket_connections.")
    all_frames = list(socket["frames"])
    if name == "get_websocket_message":
        frame = next((f for f in all_frames if f["frameIndex"] == args["frameIndex"]), None)
        if frame is None:
            raise ValueError("Frame index not found (it may have been evicted). Use frameIndex from the message list.")
        return {"wsid": args["wsid"], **frame, "encoding": "utf-8" if frame["opcode"] == 1 else "base64"}
    # Group IDs always derive from the unfiltered, original-index frame list.
    # A direction filter cannot silently renumber them or change frameIndex.
    summary = analyze(all_frames, args["wsid"], socket["url"])
    if name == "analyze_websocket_messages":
        if args.get("direction"):
            direction = args["direction"]
            summary["groups"] = [g for g in summary["groups"] if g["direction"] == direction]
            summary["totalFrames"] = sum(f["direction"] == direction for f in all_frames)
        return summary
    frames = all_frames
    if args.get("groupId"):
        group = next((g for g in summary["groups"] if g["id"] == args["groupId"].upper()), None)
        if not group:
            raise ValueError("Group not found. Call analyze_websocket_messages again; groups reflect current retained traffic.")
        indices = set(group["indices"])
        frames = [f for f in frames if f["frameIndex"] in indices]
    if args.get("direction"):
        frames = [f for f in frames if f["direction"] == args["direction"]]
    frames.reverse()
    if not args.get("show_content", False):
        frames = [{k: v for k, v in f.items() if k != "payloadData"} for f in frames]
    return {"wsid": args["wsid"], **paginate(frames, args, 10)}


def dispatch(runtime, name: str, args: dict) -> dict:
    if name == "http_request":
        return http_request(args, runtime.config)
    if name == "list_pages":
        return runtime.list_pages()
    if name == "select_page":
        return runtime.select_page(args["pageIdx"])
    if name == "new_page":
        return runtime.new_page(args["url"], args.get("timeout"), args.get("proxy"))
    if name == "close_proxy_context":
        return runtime.close_proxy_context(args["proxyContextId"])
    page = runtime.page()
    if name == "navigate_page":
        return navigate(page, args, runtime.config)
    if name == "list_frames":
        return list_frames(page)
    if name == "select_frame":
        if not page.frames:
            list_frames(page)
        if args["frameIdx"] < 0 or args["frameIdx"] >= len(page.frames):
            raise ValueError("No frame at this index. Call list_frames first.")
        frame = page.frames[args["frameIdx"]]
        with page.lock:
            page.selected_frame = frame["frameId"]
        return {**frame, "frameIdx": args["frameIdx"]}
    if name == "take_screenshot":
        return screenshot(page, args)
    if name in ("list_websocket_connections", "get_websocket_messages", "get_websocket_message", "analyze_websocket_messages"):
        return websocket_tool(page, name, args)
    if name in ("list_network_requests", "wait_for_network_request"):
        return matching_requests(page, args, wait=name == "wait_for_network_request")
    if name == "clear_network_requests":
        with page.lock:
            count = len(page.requests)
            page.requests.clear()
            page.request_keys.clear()
            return {"requestCount": count}
    if name == "get_network_request":
        if args.get("reqid") is None:
            from .devtools import selected_request
            args = {**args, "reqid": selected_request(runtime, page)}
        return network_request(page, args)
    if name == "get_request_initiator":
        with page.lock:
            request = page.requests.get(args["requestId"])
            if not request:
                raise ValueError("Request not found. Use the numeric reqid from list_network_requests.")
            return {"reqid": request["reqid"], "initiator": copy.deepcopy(request["initiator"])}
    if name == "list_console_messages":
        messages = page.snapshot(page.messages, args.get("includePreservedMessages", False))
        if args.get("types"):
            messages = [m for m in messages if m["type"] in args["types"]]
        return paginate(messages, args)
    if name == "get_console_message":
        with page.lock:
            message = copy.deepcopy(page.messages.get(args["msgid"]))
        if not message:
            raise ValueError("Console message not found or evicted. Call list_console_messages.")
        return message
    session = page.active_session()
    if not session.ready.wait(runtime.config.timeout):
        raise TimeoutError("Selected frame debugger session is not ready.")
    if session.error:
        raise session.error
    if name == "evaluate_script":
        return debugger.evaluate(page, session, args, runtime.config.script_timeout)
    if name == "list_scripts":
        return {"scripts": debugger.scripts(page, session, args.get("filter", ""))}
    if name == "get_script_source":
        return debugger.get_source(page, session, args)
    if name == "search_in_sources":
        return debugger.search(page, session, args)
    if name == "set_breakpoint_on_text":
        return debugger.breakpoint_on_text(page, session, args)
    if name == "trace_function":
        return debugger.trace_function(page, session, args)
    if name == "get_paused_info":
        return debugger.paused_info(page, session, args)
    if name in ("pause", "resume", "step_into", "step_out", "step_over"):
        return debugger.control(page, session, name)
    if name == "list_breakpoints":
        with page.lock:
            return {"breakpoints": copy.deepcopy(list(session.breakpoints.values())), "xhrBreakpoints": sorted(session.xhr_breakpoints)}
    if name in ("remove_breakpoint", "remove_all_breakpoints"):
        ids = [args["breakpointId"]] if name == "remove_breakpoint" else list(session.breakpoints)
        for bp_id in ids:
            if bp_id not in session.breakpoints:
                raise ValueError("Breakpoint not found in the selected frame/session.")
            page.command("Debugger.removeBreakpoint", {"breakpointId": bp_id}, session)
            with page.lock:
                session.breakpoints.pop(bp_id, None)
        if name == "remove_all_breakpoints":
            for url in list(session.xhr_breakpoints):
                page.command("DOMDebugger.removeXHRBreakpoint", {"url": url}, session)
                session.xhr_breakpoints.discard(url)
        return {"removed": ids}
    if name == "break_on_xhr":
        page.command("DOMDebugger.setXHRBreakpoint", {"url": args["url"]}, session)
        with page.lock:
            session.xhr_breakpoints.add(args["url"])
        return {"url": args["url"], "installed": True}
    if name == "remove_xhr_breakpoint":
        page.command("DOMDebugger.removeXHRBreakpoint", {"url": args["url"]}, session)
        with page.lock:
            session.xhr_breakpoints.discard(args["url"])
        return {"url": args["url"], "removed": True}
    if name == "inject_before_load":
        result = page.command("Page.addScriptToEvaluateOnNewDocument", {"source": args["script"]}, session)
        with page.lock:
            session.injections[result["identifier"]] = args["script"]
        return result
    if name == "remove_injected_script":
        if args["identifier"] not in session.injections:
            raise ValueError("Injected script not found in this frame/session.")
        page.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": args["identifier"]}, session)
        with page.lock:
            session.injections.pop(args["identifier"])
        return {"identifier": args["identifier"], "removed": True}
    raise ValueError(f"Unknown tool: {name}")
