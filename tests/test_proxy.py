import base64
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import ProxyHandler, build_opener

import pytest

from drissionpage_devtools_mcp.config import LauncherConfig
from drissionpage_devtools_mcp.cdp import CDPConnection
from drissionpage_devtools_mcp.proxy import proxy_url
from drissionpage_devtools_mcp.runtime import BrowserRuntime


def test_proxy_validation(monkeypatch):
    monkeypatch.delenv('DRISSIONPAGE_PROXY', raising=False)
    for value in ('configured', '', 'direct://', 'ftp://host:123', 'localhost', 'a:0', 'a:65536',
                  'host:80,direct://', 'http://abc;other:90', 'http://a:80/path', 'a:80?x', 'a:80\n',
                  'http://name:secret@host:7890', 'http://[::1]x:7890'):
        with pytest.raises(ValueError) as error:
            proxy_url(value, browser=True)
        assert 'secret' not in str(error.value)
    assert proxy_url('LOCALHOST:7890', browser=True) == 'http://localhost:7890'
    assert proxy_url('https://[::1]:1234/', browser=True) == 'https://[::1]:1234'
    assert proxy_url('socks5://host:1080', browser=True) == 'socks5://host:1080'
    assert proxy_url('socks5://host:1080', browser=False) == 'socks5h://host:1080'


def test_standalone_http_request(site, proxy_server, monkeypatch):
    address, hits = proxy_server
    monkeypatch.setenv('DRISSIONPAGE_PROXY', 'http://user:secret@' + address)
    monkeypatch.setenv('NO_PROXY', '*')
    runtime = BrowserRuntime(LauncherConfig(max_payload=80))
    try:
        result = runtime.call('http_request', {'url': site, 'proxy': 'configured', 'maxBytes': 12})
        assert hits == [(site + '/', 'Basic ' + base64.b64encode(b'user:secret').decode())]
        assert 'secret' not in str(result) and result['bodyTruncated'] and result['body'] == '<title>from '
        assert result['proxied'] and result['status'] == 200
        with pytest.raises(RuntimeError):
            runtime.call('http_request', {'url': 'https://tunnel.invalid/', 'proxy': 'configured'})
        assert ('tunnel.invalid:443', hits[0][1]) in hits
        hits.clear()
        monkeypatch.setenv('HTTP_PROXY', 'http://' + address)
        monkeypatch.delenv('NO_PROXY')
        direct = runtime.call('http_request', {'url': site + '/redirect'})
        assert not direct['proxied'] and '42' in direct['body'] and not hits
        assert runtime.call('http_request', {'url': site + '/redirect', 'followRedirects': False})['status'] == 302
        with pytest.raises(ValueError):
            runtime.call('http_request', {'url': 'file:///test'})
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            with pytest.raises(RuntimeError) as failed:
                runtime.call('http_request', {'url': site, 'proxy': f'http://user:secret@127.0.0.1:{sock.getsockname()[1]}'})
            assert 'secret' not in str(failed.value)
        assert runtime.browser is None
    finally:
        runtime.close()


@pytest.mark.browser
def test_browser_proxy_isolation(runtime, site, proxy_server):
    address, hits = proxy_server
    original = runtime.selected_target
    runtime.call('evaluate_script', {'function': '() => localStorage.setItem("original", "yes")'})
    created = runtime.call('new_page', {'url': site + '/start', 'proxy': address})
    context = created['proxyContextId']
    assert created['proxy'] == 'http://' + address
    assert [p['targetId'] for p in created['pages'] if p.get('proxyContextId') == context] == [created['targetId']]
    assert (site + '/start', None) in hits and (site + '/via.js', None) in hits
    result = runtime.call('evaluate_script', {'function': '() => [window.viaProxy, localStorage.original]', 'mainWorld': True})
    assert result['value'] == [True, None]
    runtime.call('navigate_page', {'url': 'http://proxy-test.invalid/next'})
    assert ('http://proxy-test.invalid/next', None) in hits
    with pytest.raises(ValueError):
        runtime.call('close_proxy_context', {'proxyContextId': 'not-owned'})
    closed = runtime.call('close_proxy_context', {'proxyContextId': context})
    assert all(p['targetId'] != created['targetId'] for p in closed['pages'])
    assert runtime.selected_target == original
    runtime.call('navigate_page', {'url': site + '/direct'})
    assert runtime.call('evaluate_script', {'function': '() => localStorage.original'})['value'] == 'yes'
    assert not any('/direct' in path for path, _ in hits)
    with pytest.raises(RuntimeError, match='Navigation failed'):
        runtime.call('new_page', {'url': 'https://tunnel.invalid/', 'proxy': address})
    assert ('tunnel.invalid:443', None) in hits
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        with pytest.raises(RuntimeError, match='Navigation failed'):
            runtime.call('new_page', {'url': site, 'proxy': f'127.0.0.1:{sock.getsockname()[1]}'})
    assert runtime.selected_target == original
    assert not runtime.browser_command('Target.getBrowserContexts')['browserContextIds']


@pytest.mark.browser
def test_socks_remote_dns_and_context_cleanup(runtime):
    hosts = []

    class SocksProxy(BaseHTTPRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            if self.rfile.read(1) != b'\x05':
                return
            methods = self.rfile.read(self.rfile.read(1)[0])
            if 0 not in methods:
                return
            self.wfile.write(b'\x05\x00')
            if self.rfile.read(4) != b'\x05\x01\x00\x03':
                return
            hosts.append(self.rfile.read(self.rfile.read(1)[0]))
            self.rfile.read(2)
            self.wfile.write(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50')
            super().handle()

        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(b'<title>socks</title>')

        def log_message(self, *_):
            pass

    with build_opener(ProxyHandler({})).open(f'http://{runtime.browser.address}/json/version', timeout=2) as response:
        debugger_url = json.load(response)['webSocketDebuggerUrl']
    with ThreadingHTTPServer(('127.0.0.1', 0), SocksProxy) as server:
        observer = CDPConnection(debugger_url, lambda *_: None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original = runtime.selected_target
        try:
            proxy = f'socks5://127.0.0.1:{server.server_port}'
            result = runtime.call('http_request', {'url': 'http://api.invalid/', 'proxy': proxy})
            assert 'socks' in result['body'] and b'api.invalid' in hosts
            created = runtime.call('new_page', {'url': 'http://page.invalid/', 'proxy': proxy})
            assert b'page.invalid' in hosts
            assert runtime.call('evaluate_script', {'function': '() => document.title'})['value'] == 'socks'
            runtime.close()
            deadline = time.monotonic() + 3
            while created['proxyContextId'] in observer.command('Target.getBrowserContexts')['browserContextIds']:
                assert time.monotonic() < deadline
                time.sleep(.05)
            assert original in [t['targetId'] for t in observer.command('Target.getTargets')['targetInfos']]
        finally:
            observer.close()
            server.shutdown()
            thread.join(timeout=2)
