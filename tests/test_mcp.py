"""MCP server tests against an in-process fake of the REST client.

ToolRouterTests need only the stdlib. SdkServerTests drive the real MCP SDK
server through an in-memory client session; they are skipped when the `mcp`
package is not installed (run them on the agent host's venv).
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'agent_mcp'))
import snowmelt_tools  # noqa: E402

try:
    import anyio
    from mcp.shared.memory import create_connected_server_and_client_session
    import snowmelt_mcp  # noqa: E402
    HAVE_SDK = True
except (ImportError, SystemExit):  # SDK missing, or not the 1.x line
    HAVE_SDK = False


class FakeClient:
    def __init__(self, role=None):
        self.role = role
        self.calls = []

    def request(self, method, path, query=None, body=None):
        self.calls.append((method, path, query, body))
        if path == '/whoami':
            return (200, {'name': 'x', 'role': self.role}) if self.role else \
                   (0, {'error': 'unreachable', 'message': 'down'})
        if path == '/systems/snowmelt':
            return 423, {'error': 'locked', 'message': 'Remote control locked at touchscreen'}
        return 200, {'ok': True}


class ToolRouterTests(unittest.TestCase):
    def names(self, role):
        return [t.name for t in snowmelt_tools.ToolRouter(FakeClient(role)).allowed()]

    def test_tools_scale_with_role(self):
        counts = [len(self.names(r)) for r in snowmelt_tools.ROLES]
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(counts[-1], len(snowmelt_tools.TOOLS))
        self.assertNotIn('set_setpoint', self.names('diagnostician'))
        self.assertIn('override_relay', self.names('maintainer'))

    def test_unreachable_lists_read_tools_plus_status(self):
        names = self.names(None)
        self.assertIn('connection_status', names)
        self.assertNotIn('get_diagnostics', names)

    def test_role_discovered_later(self):
        client = FakeClient(None)
        router = snowmelt_tools.ToolRouter(client)
        self.assertIsNone(router.ensure_role())
        client.role = 'operator'
        self.assertIn('set_setpoint', [t.name for t in router.allowed()])
        self.assertNotIn('connection_status', [t.name for t in router.allowed()])

    def test_call_builds_request(self):
        client = FakeClient('maintainer')
        router = snowmelt_tools.ToolRouter(client)
        res, err = router.call('override_relay', {'relay': 'dhw_pump', 'mode': 'on',
                                                  'ttl_minutes': 5, 'dry_run': True})
        self.assertFalse(err)
        self.assertEqual(client.calls[-1], ('PUT', '/relays/dhw_pump/mode', {'dry_run': 'true'},
                                            {'mode': 'on', 'ttl_minutes': 5}))
        router.call('tail_logs', {'lines': 20, 'level': 'ERROR'})
        self.assertEqual(client.calls[-1], ('GET', '/logs', {'lines': 20, 'level': 'ERROR'}, None))

    def test_forbidden_unknown_and_bad_args(self):
        router = snowmelt_tools.ToolRouter(FakeClient('observer'))
        res, err = router.call('restart_service', {})
        self.assertTrue(err)
        self.assertEqual(res['error'], 'not_permitted')
        self.assertEqual(router.call('nope', {})[0]['error'], 'unknown_tool')
        self.assertEqual(router.call('get_health', {'bogus': 1})[0]['error'], 'invalid')
        router = snowmelt_tools.ToolRouter(FakeClient('operator'))
        self.assertEqual(router.call('set_setpoint', {})[0]['error'], 'invalid')

    def test_http_error_is_tool_error(self):
        router = snowmelt_tools.ToolRouter(FakeClient('operator'))
        res, err = router.call('set_system_enabled', {'system': 'snowmelt', 'enabled': True})
        self.assertTrue(err)
        self.assertEqual(res['http_status'], 423)

    def test_instructions_name_role(self):
        self.assertIn('Your role: observer', snowmelt_tools.ToolRouter(
            FakeClient('observer')).instructions())
        self.assertIn('not reachable', snowmelt_tools.ToolRouter(FakeClient(None)).instructions())


@unittest.skipUnless(HAVE_SDK, 'mcp 1.x SDK not installed')
class SdkServerTests(unittest.TestCase):
    def run_session(self, role, fn):
        server = snowmelt_mcp.build_server(snowmelt_tools.ToolRouter(FakeClient(role)))

        async def go():
            async with create_connected_server_and_client_session(server) as session:
                return await fn(session)
        return anyio.run(go)

    def test_list_tools_by_role(self):
        async def names(session):
            return [t.name for t in (await session.list_tools()).tools]
        observer = self.run_session('observer', names)
        maintainer = self.run_session('maintainer', names)
        self.assertNotIn('override_relay', observer)
        self.assertEqual(len(maintainer), len(snowmelt_tools.TOOLS))

    def test_annotations(self):
        async def tools(session):
            return {t.name: t for t in (await session.list_tools()).tools}
        tools = self.run_session('maintainer', tools)
        self.assertTrue(tools['get_health'].annotations.readOnlyHint)
        self.assertTrue(tools['restart_service'].annotations.destructiveHint)

    def test_call_ok_and_error(self):
        async def calls(session):
            await session.list_tools()
            ok = await session.call_tool('get_health', {})
            locked = await session.call_tool('set_system_enabled',
                                             {'system': 'snowmelt', 'enabled': False})
            bad = await session.call_tool('set_setpoint', {'group': 'lava'})
            return ok, locked, bad
        ok, locked, bad = self.run_session('operator', calls)
        self.assertFalse(ok.isError)
        self.assertEqual(json.loads(ok.content[0].text)['http_status'], 200)
        self.assertTrue(locked.isError)
        self.assertEqual(json.loads(locked.content[0].text)['http_status'], 423)
        self.assertTrue(bad.isError)  # rejected by schema enum

    def test_forbidden_tool(self):
        async def call(session):
            return await session.call_tool('restart_service', {})
        res = self.run_session('observer', call)
        self.assertTrue(res.isError)
        self.assertEqual(json.loads(res.content[0].text)['error'], 'not_permitted')


if __name__ == '__main__':
    unittest.main()
