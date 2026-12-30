import time
import pytest

pytestmark = pytest.mark.browser


def call(runtime, name, **args):
    return runtime.call(name, args)


def test_debug_baseline(runtime):
    bp = call(runtime, 'set_breakpoint_on_text', text='const answer = inner(seed);', urlFilter='/bundle.js')
    assert bp['persistsAcrossNavigation']
    started = time.monotonic()
    result = call(runtime, 'evaluate_script', function='() => window.runDebug(2)', mainWorld=True)
    assert result['paused'] is True
    assert time.monotonic() - started < 2
    info = call(runtime, 'get_paused_info')
    assert info['paused']
    assert info['callFrames'][0]['functionName'] == 'outer'
    assert call(runtime, 'evaluate_script', function='() => seed')['value'] == 5
    assert call(runtime, 'step_into')['paused']
    assert call(runtime, 'step_over')['paused']
    assert call(runtime, 'step_out')['paused']
    call(runtime, 'remove_breakpoint', breakpointId=bp['breakpointId'])
    call(runtime, 'resume')
    assert not call(runtime, 'get_paused_info')['paused']
    assert call(runtime, 'evaluate_script', function='() => window.runDebug(3)', mainWorld=True)['value'] == 13

def test_sources_and_trace(runtime):
    listing = call(runtime, 'list_scripts', filter='/bundle.js')['scripts']
    assert listing and listing[-1]['scriptId']
    source = call(runtime, 'get_script_source', url='/bundle.js', startLine=1, endLine=5)
    assert 'function inner' in source['source']
    snippet = call(runtime, 'get_script_source', scriptId=listing[-1]['scriptId'], offset=0, length=20)
    assert snippet['length'] == 20
    found = call(runtime, 'search_in_sources', query='const seed', urlFilter='/bundle.js')
    assert found['matches'][0]['lineNumber'] == 7
    trace = call(runtime, 'trace_function', functionName='traced', urlFilter='/bundle.js', traceId="quote'\\test", logThis=True)
    assert call(runtime, 'evaluate_script', function='() => window.traceDebug(3)', mainWorld=True)['value'] == 13
    messages = call(runtime, 'list_console_messages')['items']
    assert any('[Trace ' in str(m['args']) for m in messages)
    msg = next(m for m in messages if '[Trace ' in str(m['args']))
    assert call(runtime, 'get_console_message', msgid=msg['msgid'])['msgid'] == msg['msgid']
    assert trace['breakpointId'] in [b['breakpointId'] for b in call(runtime, 'list_breakpoints')['breakpoints']]
    call(runtime, 'remove_all_breakpoints')
    assert call(runtime, 'list_breakpoints')['breakpoints'] == []
    with pytest.raises(ValueError):
        call(runtime, 'get_script_source', url='/bundle.js')


def test_trace_pause_and_pause_command(runtime):
    call(runtime, 'trace_function', functionName='traced', urlFilter='/bundle.js', pause=True)
    assert call(runtime, 'evaluate_script', function='() => window.traceDebug(4)', mainWorld=True)['paused']
    call(runtime, 'remove_all_breakpoints')
    call(runtime, 'resume')
    paused = call(runtime, 'pause')
    # On an idle page Chrome may pause at the next JS task, so schedule one if necessary.
    if not paused['paused']:
        call(runtime, 'evaluate_script', function='() => 1', mainWorld=True)
    assert call(runtime, 'get_paused_info')['paused']
    call(runtime, 'resume')


def test_navigation_breakpoints_injection_and_pages(runtime, site):
    original = runtime.selected_target
    injection = call(runtime, 'inject_before_load', script='window.injectedMarker = 123;')
    bp = call(runtime, 'set_breakpoint_on_text', text='const seed = value + 3;', urlFilter='/bundle.js')
    call(runtime, 'navigate_page', type='reload')
    assert call(runtime, 'evaluate_script', function='() => window.injectedMarker', mainWorld=True)['value'] == 123
    assert call(runtime, 'evaluate_script', function='() => window.runDebug(1)', mainWorld=True)['paused']
    call(runtime, 'resume')
    call(runtime, 'remove_breakpoint', breakpointId=bp['breakpointId'])
    call(runtime, 'remove_injected_script', identifier=injection['identifier'])
    call(runtime, 'navigate_page', type='reload', ignoreCache=True)
    assert call(runtime, 'evaluate_script', function='() => typeof window.injectedMarker', mainWorld=True)['value'] == 'undefined'
    call(runtime, 'navigate_page', url=site + '/other')
    assert call(runtime, 'navigate_page', type='back')['navigation'] == 'domcontentloaded'
    assert call(runtime, 'navigate_page', type='forward')['navigation'] == 'domcontentloaded'
    new = call(runtime, 'new_page', url=site + '/new')
    assert new['targetId'] != original
    pages = call(runtime, 'list_pages')['pages']
    original_idx = next(p['pageIdx'] for p in pages if p['targetId'] == original)
    assert call(runtime, 'select_page', pageIdx=original_idx)['targetId'] == original


def test_network_and_xhr_restore(runtime, site):
    for reload in (False, True):
        if reload:
            call(runtime, 'navigate_page', type='reload')
        else:
            call(runtime, 'break_on_xhr', url='/data')
        result = call(runtime, 'evaluate_script', function="async () => (await fetch('/data')).json()", mainWorld=True)
        assert result['paused']
        assert call(runtime, 'get_paused_info')['reason'] == 'XHR'
        call(runtime, 'resume')
        ready = call(runtime, 'wait_for_network_request', resourceTypes=['fetch'], urlFilter='/data', timeout=3000)
        detail = call(runtime, 'get_network_request', reqid=ready['reqid'])
        assert '"answer": 42' in detail['body']
        initiator = call(runtime, 'get_request_initiator', requestId=ready['reqid'])
        assert initiator['initiator']['type'] == 'script'
    call(runtime, 'remove_xhr_breakpoint', url='/data')
    assert call(runtime, 'evaluate_script', function="async () => (await fetch('/redirect')).json()", mainWorld=True)['value']['ok']
    documents = call(runtime, 'list_network_requests', resourceTypes=['document'])['items']
    assert documents, 'The document request must belong to the committed navigation'
    with pytest.raises(ValueError):
        call(runtime, 'get_network_request', reqid=-1)


def test_network_filters_wait_and_clear(runtime):
    filters = dict(urlFilter='/DATA', methods=['get'], resourceTypes=['fetch'], status=200)
    call(runtime, 'evaluate_script', function="() => { setTimeout(() => fetch('/data').then(r => r.json()), 120); }")
    item = call(runtime, 'wait_for_network_request', **filters, timeout=3000)
    assert item['finished'] and item['status'] == 200
    assert call(runtime, 'list_network_requests', **filters)['items'] == [item]
    for extra in (dict(methods=['POST']), dict(status=404), dict(afterReqid=item['reqid'])):
        assert not call(runtime, 'list_network_requests', **(filters | extra))['items']
    with pytest.raises(TimeoutError):
        call(runtime, 'wait_for_network_request', **filters, afterReqid=item['reqid'], timeout=40)
    assert call(runtime, 'clear_network_requests')['requestCount'] >= 1
    assert not call(runtime, 'list_network_requests', **filters, includePreservedRequests=True)['items']
    with pytest.raises(ValueError):
        call(runtime, 'get_network_request', reqid=item['reqid'])
    call(runtime, 'evaluate_script', function="async () => (await fetch('/data')).json()")
    newer = call(runtime, 'wait_for_network_request', **filters, afterReqid=item['reqid'])
    assert newer['reqid'] > item['reqid']
    call(runtime, 'evaluate_script', function="() => { window.pendingResponse = fetch('/data'); }", mainWorld=True)
    response = call(runtime, 'wait_for_network_request', **filters, afterReqid=newer['reqid'], waitFor='response')
    assert response['status'] == 200
    call(runtime, 'evaluate_script', function="async () => (await window.pendingResponse).json()", mainWorld=True)


def test_frames_worlds_and_screenshot(runtime, site, tmp_path):
    import base64
    assert call(runtime, 'evaluate_script', function='() => typeof window.privateMarker')['value'] == 'undefined'
    assert call(runtime, 'evaluate_script', function='() => window.privateMarker', mainWorld=True)['value'] == 42
    child_url = site.replace('127.0.0.1', 'localhost') + '/frame'
    import json
    call(runtime, 'evaluate_script', function="() => new Promise(resolve => { const f = document.createElement('iframe'); f.onload = () => resolve(true); f.src = " + json.dumps(child_url) + "; document.body.appendChild(f); })", mainWorld=True)
    frames = call(runtime, 'list_frames')['frames']
    child = next(f for f in frames if f['url'] == child_url)
    assert child['depth'] == 1
    assert call(runtime, 'evaluate_script', function='() => window.privateMarker', mainWorld=True)['value'] == 42
    call(runtime, 'select_frame', frameIdx=child['frameIdx'])
    assert call(runtime, 'evaluate_script', function='() => window.frameMarker', mainWorld=True)['value'] == 'child'
    assert call(runtime, 'evaluate_script', function='() => location.href')['value'] == child_url
    assert child['sessionId'] is not None, 'This fixture must exercise an OOPIF, not only a same-process iframe'
    bp = call(runtime, 'set_breakpoint_on_text', text='return x+7', urlFilter='/frame')
    assert call(runtime, 'evaluate_script', function='() => childFunc(3)', mainWorld=True)['paused']
    assert call(runtime, 'evaluate_script', function='() => x')['value'] == 3
    call(runtime, 'remove_breakpoint', breakpointId=bp['breakpointId'])
    call(runtime, 'resume')
    assert any('frame' in s.get('url', '') for s in call(runtime, 'list_scripts')['scripts'])
    call(runtime, 'select_frame', frameIdx=0)
    shot = call(runtime, 'take_screenshot', format='png')
    assert base64.b64decode(shot['_image']).startswith(b'\x89PNG')
    path = tmp_path / 'shot.jpg'
    assert call(runtime, 'take_screenshot', format='jpeg', fullPage=True, quality=70, filePath=str(path))['filePath'] == str(path)
    assert path.read_bytes().startswith(b'\xff\xd8')


def test_websocket_collection(runtime):
    import threading
    from websockets.sync.server import serve
    def echo(ws):
        for message in ws:
            ws.send(message)
    with serve(echo, '127.0.0.1', 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.socket.getsockname()[1]
        function = """() => new Promise((resolve, reject) => {
          const ws = new WebSocket('ws://127.0.0.1:PORT');
          window.testSocket = ws;
          let count = 0;
          ws.onopen = () => { ws.send('{"kind":"test"}'); ws.send(new Uint8Array([8,1,18,2,0,1])); };
          ws.onmessage = () => { if (++count === 2) resolve(true); };
          ws.onerror = reject;
        })""".replace('PORT', str(port))
        assert call(runtime, 'evaluate_script', function=function, mainWorld=True)['value']
        sockets = call(runtime, 'list_websocket_connections')['items']
        assert sockets
        wsid = sockets[0]['wsid']
        summary = call(runtime, 'analyze_websocket_messages', wsid=wsid)
        assert summary['totalFrames'] == 4
        received = call(runtime, 'analyze_websocket_messages', wsid=wsid, direction='received')
        group = received['groups'][0]
        messages = call(runtime, 'get_websocket_messages', wsid=wsid, groupId=group['id'], direction='received', show_content=True)
        assert all(m['direction'] == 'received' for m in messages['items'])
        frame = call(runtime, 'get_websocket_message', wsid=wsid, frameIndex=group['sampleIndices'][0])
        assert frame['direction'] == 'received'
        assert 'payloadData' not in call(runtime, 'get_websocket_messages', wsid=wsid)['items'][0]
        call(runtime, 'evaluate_script', function='() => window.testSocket.close()', mainWorld=True)
        server.shutdown()
        thread.join(timeout=2)


def test_closed_transport_reconnects(runtime):
    page = runtime.page()
    page.connection.close()
    call(runtime, 'list_pages')
    assert call(runtime, 'evaluate_script', function='() => document.title')['value'] == 'debug-fixture'

def test_minified_occurrence_utf16_and_condition(runtime, site):
    call(runtime, 'evaluate_script', function="() => new Promise(resolve => { const s=document.createElement('script'); s.src='/min.js'; s.onload=resolve; document.head.appendChild(s); })", mainWorld=True)
    bp = call(runtime, 'set_breakpoint_on_text', text='score += 1', occurrence=2, urlFilter='/min.js', condition='flag === true')
    assert call(runtime, 'evaluate_script', function='() => window.repeated(false)', mainWorld=True)['value'] == 2
    assert call(runtime, 'evaluate_script', function='() => window.repeated(true)', mainWorld=True)['paused']
    assert call(runtime, 'evaluate_script', function='() => score')['value'] == 1
    call(runtime, 'remove_breakpoint', breakpointId=bp['breakpointId'])
    resumed = call(runtime, 'resume')
    completed = resumed.get('completedEvaluations', [])
    deadline = time.monotonic() + 1
    while not completed and time.monotonic() < deadline:
        completed = call(runtime, 'get_paused_info').get('completedEvaluations', [])
        time.sleep(.01)
    assert completed[0]['value'] == 2


def test_console_warning_and_retention(runtime, site):
    call(runtime, 'evaluate_script', function="() => { console.warn('warn-marker'); return true; }")
    messages = call(runtime, 'list_console_messages', types=['warn'])['items']
    assert any('warn-marker' in str(m['args']) for m in messages)
    old_id = messages[0]['msgid']
    for i in range(3):
        call(runtime, 'navigate_page', url=site + '/nav' + str(i))
    assert not any(m['msgid'] == old_id for m in call(runtime, 'list_console_messages', includePreservedMessages=True)['items'])
    with pytest.raises(ValueError):
        call(runtime, 'get_console_message', msgid=old_id)
