from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from urllib.request import build_opener, ProxyHandler

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from drissionpage_devtools_mcp.cdp import CDPConnection
from drissionpage_devtools_mcp.config import resolve_browser_path
from conftest import free_port


@pytest.mark.browser
async def test_real_mcp_stdio_without_node(tmp_path, site, proxy_server):
    browser = resolve_browser_path(None)
    if browser is None:
        pytest.skip('Chrome is not installed')
    port = free_port()
    env = os.environ.copy()
    env['PATH'] = str(Path(sys.executable).parent)
    assert shutil.which('node', path=env['PATH']) is None
    params = StdioServerParameters(command=sys.executable, args=[
        '-m', 'drissionpage_devtools_mcp.server', '--port', str(port), '--headless', '--browser-path', browser,
        '--user-data-dir', str(tmp_path / 'mcp-profile'), '--log-level', 'ERROR',
    ], env=env)
    browser_connection = None
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert len((await session.list_tools()).tools) == 39
                address, hits = proxy_server
                result = await session.call_tool('http_request', {'url': site, 'proxy': address})
                assert result.structuredContent['proxied'] and hits[-1][0] == site + '/'
                bad = await session.call_tool('new_page', {'url': site, 'proxy': 'http://user:hidden@localhost:8080'})
                assert bad.isError and 'hidden' not in str(bad.content)
                result = await session.call_tool('get_network_request', {'reqid': 'invalid-type'})
                assert result.isError
                assert (await session.call_tool('does_not_exist', {})).isError
                # Listing/invalid calls must not launch Chrome.
                import socket
                with socket.socket() as sock:
                    assert sock.connect_ex(('127.0.0.1', port)) != 0
                created = await session.call_tool('new_page', {'url': site})
                assert not created.isError, created.content
                assert created.structuredContent['navigation'] == 'domcontentloaded'
                version = build_opener(ProxyHandler({})).open(f'http://127.0.0.1:{port}/json/version', timeout=2)
                browser_connection = CDPConnection(json.load(version)['webSocketDebuggerUrl'], lambda *_: None)
                version.close()
                import psutil
                children = psutil.Process().children(recursive=True)
                assert not any(p.name().lower() in ('node', 'node.exe') for p in children)
                breakpoint = await session.call_tool('set_breakpoint_on_text', {'text': 'const answer = inner(seed);', 'urlFilter': '/bundle.js'})
                assert not breakpoint.isError
                evaluated = await session.call_tool('evaluate_script', {'function': '() => window.runDebug(2)', 'mainWorld': True})
                assert evaluated.structuredContent['paused']
                paused = await session.call_tool('get_paused_info', {})
                assert paused.structuredContent['callFrames'][0]['functionName'] == 'outer'
                local = await session.call_tool('evaluate_script', {'function': '() => seed'})
                assert local.structuredContent['value'] == 5
                assert not (await session.call_tool('remove_all_breakpoints', {})).isError
                assert not (await session.call_tool('resume', {})).isError
                shot = await session.call_tool('take_screenshot', {'format': 'png'})
                assert not shot.isError and shot.content[0].type == 'image'
                proxied = await session.call_tool('new_page', {'url': site + '/proxy', 'proxy': address})
                assert not proxied.isError, proxied.content
                found = await session.call_tool('wait_for_network_request', {'urlFilter': '/proxy', 'status': 200})
                assert found.structuredContent['finished'] and any(hit[0] == site + '/proxy' for hit in hits)
                closed = await session.call_tool('close_proxy_context', {'proxyContextId': proxied.structuredContent['proxyContextId']})
                assert not closed.isError
                assert (await session.call_tool('navigate_page', {'url': 'http://127.0.0.1:1/'})).isError
                # Close only the explicitly created, isolated test browser.
                browser_connection.command('Browser.close')
                browser_connection.close()
                browser_connection = None
    finally:
        if browser_connection:
            try:
                browser_connection.command('Browser.close')
            except Exception:
                pass
            browser_connection.close()
