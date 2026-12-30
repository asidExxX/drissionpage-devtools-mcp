"""Optional Chrome DevTools frontend selection, queried over Python CDP.

Frontend module names are Chrome implementation details. Explicit reqid remains
available when a browser version does not expose the selected Network request.
"""
from __future__ import annotations

import logging

from .cdp import CDPConnection

# Equivalent to the original js-reverse frontend query, without a Node process.
SELECTED_REQUEST = """(async () => {
  const UI = await import('/bundled/ui/legacy/legacy.js');
  const SDK = await import('/bundled/core/sdk/sdk.js');
  const request = UI.Context.Context.instance().flavor(SDK.NetworkRequest.NetworkRequest);
  const target = SDK.TargetManager.TargetManager.instance().primaryPageTarget();
  return {requestId: request?.requestId(), inspectedTargetId: target?.id()};
})()"""


def selected_request(runtime, page) -> int:
    targets = runtime.browser_command('Target.getTargets')['targetInfos']
    inspected_ids = {page.target['targetId']} | {s.target.get('targetId') for s in page.sessions.values()}
    for frontend in targets:
        if not frontend.get('url', '').startswith('devtools://'):
            continue
        connection = CDPConnection(f"ws://{runtime.browser.address}/devtools/page/{frontend['targetId']}", lambda *_: None,
                                   runtime.config.timeout)
        try:
            result = connection.command('Runtime.evaluate', {
                'expression': SELECTED_REQUEST, 'awaitPromise': True, 'returnByValue': True,
            })
            value = result.get('result', {}).get('value', {})
            if value.get('inspectedTargetId') not in inspected_ids:
                continue
            with page.lock:
                matches = [r['reqid'] for r in page.requests.values() if r['cdpRequestId'] == value.get('requestId')]
            if matches:
                return matches[-1]
        except Exception:
            logging.getLogger(__name__).debug('DevTools selection unavailable', exc_info=True)
        finally:
            connection.close()
    raise ValueError('No captured request selected in the DevTools Network panel. Specify reqid from list_network_requests.')
