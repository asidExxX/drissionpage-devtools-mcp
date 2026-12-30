from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from drissionpage_devtools_mcp.config import LauncherConfig, resolve_browser_path
from drissionpage_devtools_mcp.runtime import BrowserRuntime

BUNDLE = """(() => {
  function inner(value) {
    const doubled = value * 2;
    return doubled + 1;
  }
  function outer(value) {
    const seed = value + 3;
    const answer = inner(seed);
    return answer;
  }
  function traced(value) {
    const traceResult = value + 10;
    return traceResult;
  }
  window.runDebug = outer;
  window.traceDebug = traced;
  window.privateMarker = 42;
  console.log('fixture-ready', {ready: true});
})();
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture(scope='session')
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split('?', 1)[0]
            status, kind = 200, 'text/html; charset=utf-8'
            if path == '/bundle.js':
                body, kind = BUNDLE.encode(), 'application/javascript'
            elif path == '/min.js':
                body, kind = 'window.repeated=function(flag){const emoji="😀";let score=0;score += 1;score += 1;return score;};'.encode(), 'application/javascript'
            elif path == '/data':
                body, kind = json.dumps({'ok': True, 'answer': 42}).encode(), 'application/json'
            elif path == '/frame':
                body = b'<title>frame</title><script>window.frameMarker = "child"; function childFunc(x) { return x+7; }</script>'
            elif path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/data')
                self.end_headers()
                return
            else:
                body = b'<html><head><title>debug-fixture</title></head><body><h1>Local fixture</h1><script src="/bundle.js"></script></body></html>'
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


@pytest.fixture
def proxy_server():
    """Respond at the proxy itself. Never forward test traffic to the Internet."""
    hits = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            hits.append((self.path, self.headers.get('Proxy-Authorization')))
            self.send_error(502, 'Test proxy never forwards tunnels')

        def do_GET(self):
            hits.append((self.path, self.headers.get('Proxy-Authorization')))
            body = b'<title>from proxy</title><script src="/via.js"></script>'
            if self.path.endswith('/via.js'):
                body = b'window.viaProxy = true;'
            self.send_response(200)
            self.send_header('Content-Type', 'application/javascript' if self.path.endswith('.js') else 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Proxy) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'127.0.0.1:{server.server_port}', hits
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def runtime(tmp_path, site):
    browser = resolve_browser_path(None)
    if browser is None:
        pytest.skip('Chrome/Chromium is not installed')
    config = LauncherConfig(port=free_port(), headless=True, browser_path=browser,
                            user_data_dir=str(tmp_path / 'profile'), timeout=10, script_timeout=5,
                            chrome_args=['--no-first-run', '--no-default-browser-check', '--no-proxy-server', '--site-per-process'])
    runtime = BrowserRuntime(config)
    try:
        runtime.new_page(site)
        yield runtime
    finally:
        runtime.close()
        if runtime.browser:
            # This browser/profile was created by this fixture, never a user browser.
            runtime.browser.quit(timeout=3, force=True)

# Persist an auditable inventory of successfully executed public tool paths.
# Selective/unit-only runs report partial coverage rather than pretending to
# validate the browser. The full suite should exercise every tool name.
TOOL_CALLS = set()


@pytest.fixture(autouse=True)
def record_tool_calls(monkeypatch):
    original = BrowserRuntime.call
    def recorded(self, name, arguments):
        result = original(self, name, arguments)
        TOOL_CALLS.add(name)
        return result
    monkeypatch.setattr(BrowserRuntime, 'call', recorded)


def pytest_sessionfinish(session, exitstatus):
    import importlib.metadata
    import platform
    from datetime import datetime, timezone
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    definitions = json.loads((root / 'src/drissionpage_devtools_mcp/tool_snapshot.json').read_text())
    expected = {d['name'] for d in definitions}
    report = {
        'timeUTC': datetime.now(timezone.utc).isoformat(),
        'python': platform.python_version(),
        'DrissionPage': importlib.metadata.version('DrissionPage'),
        'mcp': importlib.metadata.version('mcp'),
        'pytestExitStatus': int(exitstatus),
        'successfulToolCount': len(TOOL_CALLS),
        'successfulToolNames': sorted(TOOL_CALLS),
        'missingToolNames': sorted(expected - TOOL_CALLS),
    }
    directory = root / 'artifacts'
    directory.mkdir(exist_ok=True)
    (directory / 'tool-coverage.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
