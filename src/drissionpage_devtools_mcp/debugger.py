"""Debugger, source, breakpoint and evaluation operations implemented in Python."""
from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

from .cdp import CDPError
from .state import PageState, SessionState, remote_value


def scripts(page: PageState, session: SessionState, filter_text: str = "") -> list[dict]:
    with page.lock:
        return [copy.deepcopy(s) for s in session.scripts.values() if filter_text.lower() in s.get("url", "").lower()]


def script_source(page: PageState, session: SessionState, args: dict) -> tuple[dict, str]:
    candidates = scripts(page, session)
    if args.get("url"):
        exact = [s for s in candidates if s.get("url") == args["url"]]
        candidates = exact or [s for s in candidates if args["url"] in s.get("url", "")]
    elif args.get("scriptId"):
        candidates = [s for s in candidates if s["scriptId"] == args["scriptId"]]
    else:
        raise ValueError("Specify url or scriptId. Call list_scripts first.")
    if not candidates:
        raise ValueError("Script not found in the selected frame/session. IDs expire on navigation; prefer url.")
    script = candidates[-1]
    result = page.command("Debugger.getScriptSource", {"scriptId": script["scriptId"]}, session)
    return script, result["scriptSource"]


def get_source(page: PageState, session: SessionState, args: dict) -> dict:
    if not any(k in args for k in ("startLine", "endLine", "offset")):
        raise ValueError("Specify startLine/endLine or offset/length to read a bounded source region.")
    script, source = script_source(page, session, args)
    if "offset" in args:
        offset, length = args["offset"], args.get("length", 1000)
        if offset < 0 or not 1 <= length <= 50_000:
            raise ValueError("offset must be non-negative; length must be 1..50000.")
        # JavaScript/CDP character offsets are UTF-16 code units, not Python code points.
        encoded = source.encode("utf-16-le")
        snippet = encoded[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="replace")
        return {"scriptId": script["scriptId"], "url": script.get("url"), "offset": offset, "source": snippet,
                "totalLength": len(encoded) // 2, "length": len(snippet.encode("utf-16-le")) // 2}
    lines = source.split("\n")
    start, end = args.get("startLine", 1), args.get("endLine", args.get("startLine", 1) + 49)
    if start < 1 or end < start:
        raise ValueError("Line numbers are 1-based and endLine must be >= startLine.")
    snippet = "\n".join(lines[start - 1:end])
    if len(snippet) > 50_000:
        raise ValueError("Selected source region exceeds 50000 characters. Use offset/length for minified code.")
    return {"scriptId": script["scriptId"], "url": script.get("url"), "startLine": start,
            "endLine": min(end, len(lines)), "totalLines": len(lines), "source": snippet}


def search(page: PageState, session: SessionState, args: dict) -> dict:
    maximum = args.get("maxResults", 30)
    preview = args.get("maxLineLength", 150)
    if not 1 <= maximum <= 1000 or not 1 <= preview <= 50_000:
        raise ValueError("maxResults must be 1..1000 and maxLineLength must be 1..50000.")
    results = []
    skipped = 0
    for script in scripts(page, session, args.get("urlFilter", "")):
        try:
            matches = page.command("Debugger.searchInContent", {
                "scriptId": script["scriptId"], "query": args["query"],
                "caseSensitive": args.get("caseSensitive", False), "isRegex": args.get("isRegex", False),
            }, session)["result"]
        except CDPError:
            continue  # e.g. scripts collected by V8 or WebAssembly
        for match in matches:
            line = match["lineContent"]
            if args.get("excludeMinified", True) and len(line) > 1000:
                skipped += 1
                continue
            results.append({"scriptId": script["scriptId"], "url": script.get("url", ""),
                            "lineNumber": match["lineNumber"] + 1, "lineContent": line[:preview],
                            "truncated": len(line) > preview})
            if len(results) >= maximum:
                return {"matches": results, "limitReached": True, "skippedMinifiedLines": skipped}
    return {"matches": results, "limitReached": False, "skippedMinifiedLines": skipped}


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def source_location(script: dict, source: str, offset: int) -> dict:
    prefix = source[:offset]
    line = prefix.count("\n")
    column = utf16_length(prefix.rsplit("\n", 1)[-1])
    return {"scriptId": script["scriptId"], "lineNumber": script.get("startLine", 0) + line,
            "columnNumber": column + (script.get("startColumn", 0) if line == 0 else 0)}


def install_breakpoint(page: PageState, session: SessionState, script: dict, location: dict,
                       condition: str | None = None) -> dict:
    params: dict[str, Any] = {"lineNumber": location["lineNumber"], "columnNumber": location.get("columnNumber", 0)}
    if condition:
        params["condition"] = condition
    url = script.get("url", "")
    if url:
        result = page.command("Debugger.setBreakpointByUrl", {**params, "url": url}, session)
        locations = result["locations"]
    else:
        # Anonymous eval sources have no persistent URL; explicitly report the limitation.
        result = page.command("Debugger.setBreakpoint", {"location": location, **({"condition": condition} if condition else {})}, session)
        locations = [result["actualLocation"]]
    info = {"breakpointId": result["breakpointId"], "url": url, **params,
            "locations": locations, "persistsAcrossNavigation": bool(url)}
    with page.lock:
        session.breakpoints[result["breakpointId"]] = info
    return info


def breakpoint_on_text(page: PageState, session: SessionState, args: dict) -> dict:
    text = args["text"]
    occurrence = args.get("occurrence", 1)
    if not text or occurrence < 1:
        raise ValueError("text must not be empty and occurrence must be >= 1.")
    count = 0
    for script in scripts(page, session, args.get("urlFilter", "")):
        try:
            matching = page.command("Debugger.searchInContent", {
                "scriptId": script["scriptId"], "query": text, "caseSensitive": True, "isRegex": False,
            }, session)["result"]
            if not matching:
                continue
            source = page.command("Debugger.getScriptSource", {"scriptId": script["scriptId"]}, session)["scriptSource"]
        except CDPError:
            continue
        start = 0
        while (offset := source.find(text, start)) >= 0:
            count += 1
            if count == occurrence:
                return install_breakpoint(page, session, script, source_location(script, source, offset), args.get("condition"))
            start = offset + max(1, len(text))
    raise ValueError(f"Requested occurrence {occurrence} of {text!r}; found {count} in matching scripts.")


def trace_function(page: PageState, session: SessionState, args: dict) -> dict:
    name = re.escape(args["functionName"])
    # Locate definitions, not the first call site. Works for module-private functions too.
    patterns = [
        rf"\bfunction\s+{name}\s*\([^)]*\)\s*\{{",
        rf"(?<![\w$]){name}\s*[:=]\s*(?:async\s+)?function(?:\s+\w+)?\s*\([^)]*\)\s*\{{",
        rf"(?<![\w$]){name}\s*[:=]\s*(?:async\s+)?(?P<parameters>\([^)]*\)|[\w$]+)\s*=>\s*(?:\{{)?",
        rf"(?<![\w$]){name}\s*\([^)]*\)\s*\{{",
    ]
    for pattern in patterns:
        for script in scripts(page, session, args.get("urlFilter", "")):
            try:
                source = page.command("Debugger.getScriptSource", {"scriptId": script["scriptId"]}, session)["scriptSource"]
            except CDPError:
                continue
            match = re.search(pattern, source)
            if not match:
                continue
            location = source_location(script, source, match.end())
            possible = page.command("Debugger.getPossibleBreakpoints", {"start": location, "restrictToFunction": True}, session)["locations"]
            if not possible:
                continue
            trace_id = args.get("traceId", f"trace_{args['functionName']}")
            parts = [json.dumps(f"[Trace {trace_id}] {args['functionName']} called")]
            if args.get("logArgs", True):
                parameters = match.groupdict().get("parameters")
                argument_expression = "typeof arguments === 'undefined' ? '<unavailable>' : Array.from(arguments)"
                if parameters is not None:
                    names = [part.strip() for part in parameters.strip("()").split(",") if part.strip()]
                    if all(re.fullmatch(r"(?:\.\.\.)?[\w$]+", part) for part in names):
                        argument_expression = "[" + ",".join(names) + "]"
                    else:
                        argument_expression = "'<destructured arrow: inspect parameter expressions>'"
                parts += ["'args:'", argument_expression]
            if args.get("logThis", False):
                parts += ["'this:'", "this"]
            pause = "true" if args.get("pause", False) else "false"
            condition = f"(()=>{{try{{console.log({','.join(parts)})}}catch(e){{}}return {pause}}})()"
            info = install_breakpoint(page, session, script, possible[0], condition)
            return {**info, "traceId": trace_id, "mode": "pause" if args.get("pause", False) else "log"}
    raise ValueError("Function definition not found. Use search_in_sources and set_breakpoint_on_text for unusual syntax.")


def paused_info(page: PageState, session: SessionState, args: dict) -> dict:
    with page.lock:
        paused = copy.deepcopy(session.paused)
    if not paused:
        return {"paused": False, **completed_evaluations(page)}
    frames = []
    depth = args.get("maxScopeDepth", 2)
    if not 0 <= depth <= 20:
        raise ValueError("maxScopeDepth must be 0..20.")
    for frame in paused.get("callFrames", []):
        result = {k: v for k, v in frame.items() if k != "scopeChain"}
        if args.get("includeScopes", True):
            scopes = []
            for scope in frame.get("scopeChain", [])[:depth]:
                info = copy.deepcopy(scope)
                object_id = scope.get("object", {}).get("objectId")
                if object_id:
                    properties = page.command("Runtime.getProperties", {
                        "objectId": object_id, "ownProperties": True, "generatePreview": True,
                    }, session)
                    info["variables"] = [{"name": prop["name"], "value": remote_value(prop.get("value", {}))}
                                         for prop in properties.get("result", [])[:100]]
                    info["truncated"] = len(properties.get("result", [])) > 100
                scopes.append(info)
            result["scopeChain"] = scopes
        frames.append(result)
    return {"paused": True, "reason": paused.get("reason"), "data": paused.get("data"),
            "hitBreakpoints": paused.get("hitBreakpoints", []), "callFrames": frames,
            **completed_evaluations(page)}


def evaluation_value(result: dict) -> dict:
    if result.get("exceptionDetails"):
        details = result["exceptionDetails"]
        raise CDPError(details.get("exception", {}).get("description") or details.get("text", "Script evaluation failed"))
    return {"value": remote_value(result.get("result", {}))}


def completed_evaluations(page: PageState) -> dict:
    completed = []
    with page.lock:
        for key, pending in list(page.evaluations.items()):
            if pending.done.is_set():
                try:
                    completed.append({"evaluationId": key, **evaluation_value(pending.result(0))})
                except Exception as exc:
                    completed.append({"evaluationId": key, "error": str(exc)})
                page.evaluations.pop(key)
    return {"completedEvaluations": completed} if completed else {}


def evaluate(page: PageState, session: SessionState, args: dict, timeout: float) -> dict:
    expression = f"({args['function']})()"
    with page.lock:
        paused = copy.deepcopy(session.paused)
    if paused and paused.get("callFrames"):
        result = page.command("Debugger.evaluateOnCallFrame", {
            "callFrameId": paused["callFrames"][0]["callFrameId"], "expression": expression,
            "returnByValue": True, "generatePreview": True,
        }, session, timeout)
        return {"world": "paused", **evaluation_value(result)}
    params: dict[str, Any] = {"expression": expression, "awaitPromise": True, "returnByValue": True,
                              "generatePreview": True, "userGesture": True, "objectGroup": "dp-mcp-evaluation"}
    if args.get("mainWorld", False):
        frame_id = page.selected_frame or page.command("Page.getFrameTree", session=session)["frameTree"]["frame"]["id"]
        with page.lock:
            contexts = [c for c in session.contexts.values() if c.get("auxData", {}).get("isDefault") and
                        c.get("auxData", {}).get("frameId") == frame_id]
        if not contexts:
            raise ValueError("No main-world context available; the selected frame may be navigating.")
        params["contextId"] = contexts[-1]["id"]
    else:
        frame_id = page.selected_frame or page.command("Page.getFrameTree", session=session)["frameTree"]["frame"]["id"]
        params["contextId"] = page.command("Page.createIsolatedWorld", {
            "frameId": frame_id, "worldName": "drissionpage-devtools-mcp",
        }, session)["executionContextId"]
    pending = page.connection.start("Runtime.evaluate", params, session.id)
    deadline = time.monotonic() + timeout
    while not pending.done.wait(.02):
        with page.lock:
            if session.paused:
                if len(page.evaluations) >= 20:
                    oldest = page.evaluations.popitem(last=False)[1]
                    page.connection.forget(oldest)
                page.evaluations[pending.id] = pending
                return {"paused": True, "evaluationId": pending.id,
                        "note": "Evaluation hit a breakpoint. Inspect/step/resume; completion is reported by resume/get_paused_info."}
        if time.monotonic() >= deadline:
            page.connection.forget(pending)
            raise TimeoutError("Script evaluation timed out; execution may still be running. Do not blindly replay mutations.")
    return {"world": "main" if args.get("mainWorld", False) else "isolated", **evaluation_value(pending.result(0))}


def control(page: PageState, session: SessionState, action: str) -> dict:
    with page.lock:
        version = session.pause_version
        was_paused = bool(session.paused)
    if action != "pause" and not was_paused:
        raise ValueError("JavaScript is not paused.")
    if action == "pause" and was_paused:
        return {"paused": True, "alreadyPaused": True}
    methods = {"pause": "pause", "resume": "resume", "step_into": "stepInto", "step_out": "stepOut", "step_over": "stepOver"}
    page.command(f"Debugger.{methods[action]}", session=session)
    # Wait briefly for the new state, never hold a global tool lock or wait for
    # a pending Runtime.evaluate before allowing an independent resume request.
    with page.changed:
        page.changed.wait_for(lambda: session.pause_version > version or (action == "resume" and not session.paused), timeout=.5)
    return {"action": action, **paused_info(page, session, {"includeScopes": False})}
