from __future__ import annotations

import json
import queue
import threading
from pathlib import Path

import pytest

from drissionpage_devtools_mcp.cdp import CDPConnection, CDPDisconnected, CDPError
from drissionpage_devtools_mcp.config import LauncherConfig, normalize_cli_args, parse_args
from drissionpage_devtools_mcp.debugger import source_location, utf16_length
from drissionpage_devtools_mcp.server import load_tools
from drissionpage_devtools_mcp.websockets import analyze, group_id


class FakeSocket:
    def __init__(self):
        self.incoming = queue.Queue()
        self.sent = queue.Queue()

    def settimeout(self, _):
        pass

    def recv(self):
        return self.incoming.get(timeout=2)

    def send(self, raw):
        self.sent.put(json.loads(raw))

    def close(self):
        self.incoming.put('')


def test_transport_routes_out_of_order_and_events(monkeypatch):
    socket = FakeSocket()
    monkeypatch.setattr('drissionpage_devtools_mcp.cdp.websocket.create_connection', lambda *a, **k: socket)
    events = []
    connection = CDPConnection('ws://test', lambda *e: events.append(e))
    try:
        first = connection.start('Runtime.evaluate', {'expression': '1'})
        second = connection.start('Debugger.resume', session_id='child-session')
        assert socket.sent.get()['id'] == first.id
        sent = socket.sent.get()
        assert sent['sessionId'] == 'child-session'
        socket.incoming.put(json.dumps({'method': 'Debugger.paused', 'params': {'reason': 'other'}}))
        socket.incoming.put(json.dumps({'id': second.id, 'result': {'resumed': True}}))
        assert second.result(1)['resumed']
        assert not first.done.is_set()
        socket.incoming.put(json.dumps({'id': first.id, 'result': {'value': 1}}))
        assert first.result(1)['value'] == 1
        assert events[0][0] == 'Debugger.paused'
    finally:
        connection.close()


def test_disconnect_wakes_waiters(monkeypatch):
    socket = FakeSocket()
    monkeypatch.setattr('drissionpage_devtools_mcp.cdp.websocket.create_connection', lambda *a, **k: socket)
    connection = CDPConnection('ws://test', lambda *_: None)
    pending = connection.start('Runtime.evaluate')
    socket.incoming.put('')
    with pytest.raises(CDPDisconnected):
        pending.result(1)
    with pytest.raises(CDPDisconnected):
        connection.start('Debugger.resume')
    connection.close()


def test_protocol_error_and_timeout(monkeypatch):
    socket = FakeSocket()
    monkeypatch.setattr('drissionpage_devtools_mcp.cdp.websocket.create_connection', lambda *a, **k: socket)
    connection = CDPConnection('ws://test', lambda *_: None)
    try:
        pending = connection.start('Not.aMethod')
        socket.incoming.put(json.dumps({'id': pending.id, 'error': {'message': 'unknown method'}}))
        with pytest.raises(CDPError, match='unknown method'):
            pending.result(1)
        with pytest.raises(TimeoutError, match='may still be running'):
            connection.command('Runtime.evaluate', timeout=.01)
        assert not connection._pending
    finally:
        connection.close()


def test_cli_and_contract():
    config = parse_args(['--port', '9333', '--chrome-arg', '--disable-gpu', '--', '--no-category-network'])
    assert config.chrome_args == ['--disable-gpu']
    assert not config.category_network
    assert len(load_tools(LauncherConfig())) == 39
    assert len(load_tools(config)) == 30
    assert not {'http_request', 'clear_network_requests', 'wait_for_network_request'} & {t.name for t in load_tools(config)}
    for args in (['--node-bin', 'node'], ['--port', '0'], ['--timeout', '-1']):
        with pytest.raises(SystemExit):
            parse_args(args)
    definitions = json.loads((Path(__file__).parents[1] / 'src/drissionpage_devtools_mcp/tool_snapshot.json').read_text())
    assert len({d['name'] for d in definitions}) == 39
    assert all(d['inputSchema']['additionalProperties'] is False for d in definitions)


def test_utf16_source_coordinates():
    assert utf16_length('😀') == 2
    assert source_location({'scriptId': 'x', 'startLine': 4, 'startColumn': 8}, '😀x\nnext', 1) == {
        'scriptId': 'x', 'lineNumber': 4, 'columnNumber': 10,
    }
    assert source_location({'scriptId': 'x', 'startLine': 4, 'startColumn': 8}, '😀x\nnext', 3)['columnNumber'] == 0


def test_websocket_grouping_preserves_indices():
    frames = [dict(frameIndex=10, size=3, head4B='080102', direction='sent', timestamp=10),
              dict(frameIndex=11, size=3, head4B='080102', direction='received', timestamp=11),
              dict(frameIndex=15, size=3, head4B='080102', direction='received', timestamp=12)]
    result = analyze(frames, 1, 'ws://test')
    assert result['groups'][0]['indices'] == [11, 15]
    assert result['groups'][1]['indices'] == [10]
    assert group_id(0) == 'A' and group_id(25) == 'Z' and group_id(26) == 'AA'
