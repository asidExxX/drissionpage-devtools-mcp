"""DrissionPage browser lifecycle plus native Python debugging tools."""
from __future__ import annotations

import copy
import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from DrissionPage import Chromium, ChromiumOptions

from .cdp import CDPConnection
from .config import LauncherConfig
from .proxy import proxy_url
from .state import PageState

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProxyContext:
    server: str
    previous_target: str | None


class BrowserRuntime:
    def __init__(self, config: LauncherConfig):
        self.config = config
        self.browser: Chromium | None = None
        self.connection: CDPConnection | None = None
        self.pages: dict[str, PageState] = {}
        self.page_snapshot: list[dict] = []
        self.selected_target: str | None = None
        self._proxy_contexts: dict[str, ProxyContext] = {}
        self._lock = threading.RLock()
        self._closed = False

    def ensure_browser(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Debugger runtime is closed.")
            if self.connection and not self.connection.closed:
                return
            options = ChromiumOptions(read_file=False)
            options.set_local_port(self.config.port)
            if self.config.browser_path:
                options.set_browser_path(self.config.browser_path)
            if self.config.headless:
                options.headless(True)
            if self.config.user_data_dir:
                options.set_user_data_path(Path(self.config.user_data_dir).expanduser())
            for argument in self.config.chrome_args:
                if argument:
                    name, sep, value = argument.partition("=")
                    options.set_argument(name, value) if sep else options.set_argument(name)
            self.browser = Chromium(options)
            # Do not construct DP tabs: our Python CDP session owns debugger state.
            # In particular, no page-load waiter may block get_paused_info/resume.
            opener = build_opener(ProxyHandler({}))
            with opener.open(f"http://{self.browser.address}/json/version", timeout=self.config.timeout) as response:
                version = json.load(response)
            self.connection = CDPConnection(version["webSocketDebuggerUrl"], lambda *_: None, self.config.timeout)
            self._proxy_contexts.clear()  # disposeOnDetach binds ownership to this connection.
            log.info("Python debugger connected to %s", self.browser.address)

    def browser_command(self, method: str, params: dict | None = None) -> dict:
        self.ensure_browser()
        assert self.connection is not None
        return self.connection.command(method, params)

    def _proxy_info(self, target: dict) -> dict:
        context = target.get("browserContextId")
        if context in self._proxy_contexts:
            return {"proxyContextId": context, "proxy": self._proxy_contexts[context].server}
        return {}

    def list_pages(self) -> dict:
        with self._lock:
            targets = [t for t in self.browser_command("Target.getTargets")["targetInfos"]
                       if t["type"] == "page" and not t.get("url", "").startswith("devtools://")]
            self.page_snapshot = targets
            ids = {t["targetId"] for t in targets}
            if self.selected_target not in ids:
                self.selected_target = targets[0]["targetId"] if targets else None
            stale = [self.pages.pop(key) for key in list(self.pages) if key not in ids]
            result = {"pages": [{"pageIdx": i, "targetId": t["targetId"], "url": t.get("url", ""),
                                 "title": t.get("title", ""), "selected": t["targetId"] == self.selected_target,
                                 **self._proxy_info(t)}
                                for i, t in enumerate(targets)]}
        for page in stale:
            page.close()
        if self.selected_target:
            self.page()  # Start collecting the selected page as soon as it is listed.
        return result

    def select_page(self, index: int) -> dict:
        with self._lock:
            if not self.page_snapshot:
                self.list_pages()
            if index < 0 or index >= len(self.page_snapshot) or int(index) != index:
                raise ValueError("No page found at this index. Call list_pages first.")
            target = self.page_snapshot[int(index)]
            self.browser_command("Target.activateTarget", {"targetId": target["targetId"]})
            self.selected_target = target["targetId"]
            self.page().selected_frame = None
            return {"pageIdx": int(index), "targetId": self.selected_target, "url": target.get("url"),
                    **self._proxy_info(target)}

    def page(self) -> PageState:
        self.ensure_browser()
        with self._lock:
            if self.selected_target is None:
                self.list_pages()
            if self.selected_target is None:
                raise ValueError("No page is open. Use new_page first.")
            page = self.pages.get(self.selected_target)
            if not page or page.connection.closed:
                if page:
                    page.close()
                assert self.browser is not None
                target = next((t for t in self.page_snapshot if t["targetId"] == self.selected_target), None)
                if not target:
                    raise ValueError("Selected page is closed. Call list_pages/select_page again.")
                page = PageState(copy.deepcopy(target), f"ws://{self.browser.address}/devtools/page/{self.selected_target}",
                                 self.config.timeout, self.config.max_records, self.config.max_payload)
                self.pages[self.selected_target] = page
            return page

    def new_page(self, url: str, timeout: int | None = None, proxy: str | None = None) -> dict:
        from .tools import navigate

        server = proxy_url(proxy, browser=True) if proxy is not None else None
        context = None
        params = {"url": "about:blank"}
        try:
            with self._lock:
                if server:
                    context = self.browser_command("Target.createBrowserContext", {
                        "proxyServer": server, "proxyBypassList": "<-loopback>", "disposeOnDetach": True,
                    })["browserContextId"]
                    self._proxy_contexts[context] = ProxyContext(server, self.selected_target)
                    params["browserContextId"] = context
                target_id = self.browser_command("Target.createTarget", params)["targetId"]
                target = self.browser_command("Target.getTargetInfo", {"targetId": target_id})["targetInfo"]
                if context and target.get("browserContextId") != context:
                    raise RuntimeError("Chrome did not create the tab in the requested proxy context.")
                self.page_snapshot.append(target)
                self.selected_target = target_id
                page = self.page()
                info = self._proxy_info(target)
            # Pin navigation to this target even if another tool selects a tab.
            result = navigate(page, {"url": url, "timeout": timeout}, self.config)
            return {**result, **self.list_pages(), "targetId": target_id, **info}
        except Exception:
            if context:
                try:
                    self.close_proxy_context(context)
                except Exception:
                    log.warning("Could not dispose failed proxy context %s", context, exc_info=True)
            raise

    def close_proxy_context(self, context: str) -> dict:
        with self._lock:
            if context not in self._proxy_contexts or not self.connection or self.connection.closed:
                raise ValueError("Unknown proxy context. Use proxyContextId from list_pages.")
            self.connection.command("Target.disposeBrowserContext", {"browserContextId": context})
            closed = self._proxy_contexts.pop(context)
            if any(t["targetId"] == self.selected_target and t.get("browserContextId") == context
                   for t in self.page_snapshot):
                self.selected_target = closed.previous_target
            return {"closed": context, **self.list_pages()}

    def call(self, name: str, arguments: dict) -> dict | list:
        from .tools import dispatch
        return dispatch(self, name, arguments)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pages = list(self.pages.values())
            self.pages.clear()
        for page in pages:
            # Only remove debugger/injection state created by this connection.
            for session in list(page.sessions.values()):
                for identifier in list(session.injections):
                    try:
                        page.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier}, session, timeout=1)
                    except Exception:
                        log.debug("Injection cleanup failed", exc_info=True)
                if session.paused:
                    try:
                        page.command("Debugger.resume", session=session, timeout=1)
                    except Exception:
                        pass
            page.close()
        if self.connection:
            self.connection.close()
        # Deliberately do not quit a browser the user may have been using already.
