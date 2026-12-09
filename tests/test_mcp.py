"""MCP server tests against an in-process fake of the REST client."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'agent_mcp'))
import snowmelt_mcp  # noqa: E402


class FakeClient:
    def __init__(self, role=None):
        self.role = role
        self.calls = []

    def request(self, method, path, query=None, body=None):
        self.calls.append((method, path, query, body))
        if path == '/whoami':
            return (200, {'name': 'x', 'role': self.role}) if self.role else \
                   (0, {'error': 'unreachable', 'message': 'down'})
        return 200, {'ok': True}


def rpc(server, method, params=None, mid=1):
    return server.handle({'jsonrpc': '2.0', 'id': mid, 'method': method, 'params': params or {}})


class McpTests(unittest.TestCase):
    def tool_names(self, role):
        srv = snowmelt_mcp.McpServer(FakeClient(role))
        return [t['name'] for t in rpc(srv, 'tools/list')['result']['tools']]

    def test_tools_scale_with_role(self):
        counts = [len(self.tool_names(r)) for r in snowmelt_mcp.ROLES]
        self.assertEqual(counts, sorted(counts))
        self.assertNotIn('set_setpoint', self.tool_names('diagnostician'))
        self.assertIn('override_relay', self.tool_names('maintainer'))

    def test_unreachable_lists_read_tools_plus_status(self):
        names = self.tool_names(None)
        self.assertIn('connection_status', names)
        self.assertNotIn('get_diagnostics', names)

    def test_call_builds_request(self):
        client = FakeClient('maintainer')
        srv = snowmelt_mcp.McpServer(client)
        res = rpc(srv, 'tools/call', {'name': 'override_relay', 'arguments': {
            'relay': 'dhw_pump', 'mode': 'on', 'ttl_minutes': 5, 'dry_run': True}})['result']
        self.assertFalse(res['isError'])
        self.assertEqual(client.calls[-1], ('PUT', '/relays/dhw_pump/mode', {'dry_run': 'true'},
                                            {'mode': 'on', 'ttl_minutes': 5}))

    def test_forbidden_and_bad_args(self):
        srv = snowmelt_mcp.McpServer(FakeClient('observer'))
        res = rpc(srv, 'tools/call', {'name': 'restart_service', 'arguments': {}})['result']
        self.assertTrue(res['isError'])
        self.assertEqual(json.loads(res['content'][0]['text'])['error'], 'not_permitted')
        res = rpc(srv, 'tools/call', {'name': 'get_health', 'arguments': {'bogus': 1}})['result']
        self.assertTrue(res['isError'])

    def test_protocol(self):
        srv = snowmelt_mcp.McpServer(FakeClient('observer'))
        init = rpc(srv, 'initialize', {'protocolVersion': '2025-06-18'})['result']
        self.assertEqual(init['protocolVersion'], '2025-06-18')
        self.assertIsNone(srv.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual(rpc(srv, 'nope')['error']['code'], -32601)


if __name__ == '__main__':
    unittest.main()
