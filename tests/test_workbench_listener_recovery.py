import asyncio
import unittest
import urllib.request
from types import SimpleNamespace

from aiohttp import web

from orchestrator.runtime_app_host import RuntimeAppHost
from orchestrator.workbench_api import WorkbenchApiServer


class WorkbenchListenerRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_listener_detects_closed_socket_and_rebinds_same_port(self):
        wb = WorkbenchApiServer.__new__(WorkbenchApiServer)
        wb.app = web.Application()

        async def _ping(_req):
            return web.json_response({"ok": True})

        wb.app.router.add_get("/ping", _ping)
        wb.global_config = SimpleNamespace(workbench_port=0, api_host="127.0.0.1")
        wb.bind_host = "127.0.0.1"
        wb.runner = web.AppRunner(wb.app)
        await wb.runner.setup()
        wb.site = web.TCPSite(wb.runner, "127.0.0.1", 0)
        await wb.site.start()
        wb.bound_port = wb.site._server.sockets[0].getsockname()[1]
        wb._listener_rebind_lock = asyncio.Lock()

        try:
            self.assertTrue(wb.is_listener_alive())
            url = f"http://127.0.0.1:{wb.bound_port}/ping"
            body = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=3).read().decode())
            self.assertIn('"ok": true', body)

            # Simulate Windows ProactorEventLoop._start_serving() closing the underlying socket
            for raw_sock in tuple(getattr(wb.site._server, "_sockets", ()) or ()):
                raw_sock.close()

            self.assertFalse(wb.is_listener_alive())
            with self.assertRaises(Exception):
                await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=2).read())

            # Recovery rebinds the exact same port and restores live HTTP responses
            self.assertTrue(await wb.ensure_listener_alive())
            self.assertTrue(wb.is_listener_alive())
            body_after = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=3).read().decode())
            self.assertIn('"ok": true', body_after)
        finally:
            await wb.runner.cleanup()

    async def test_activate_recovers_dropped_listener_and_rejects_unrecoverable_listener(self):
        # Case 1: listener dropped during activation but recovers via ensure_listener_alive()
        recovered = {"alive": False}

        async def _ensure_ok():
            recovered["alive"] = True
            return True

        fake_wb = SimpleNamespace(
            ensure_listener_alive=_ensure_ok,
            is_listener_alive=lambda: recovered["alive"],
        )

        async def _idle_run():
            await asyncio.sleep(5)

        host = RuntimeAppHost(peer=SimpleNamespace(), bootstrap={})
        host.app = SimpleNamespace(
            agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
            startup_status={"services_ready": True, "phase": "ready"},
            runtimes=[],
            workbench_api=fake_wb,
            run=_idle_run,
        )
        res = await host.activate({"services": ["workbench_api"]})
        self.assertEqual(res["status"], "ready")
        self.assertTrue(recovered["alive"])
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)

        # Case 2: listener stays dead -> activate() must fail instead of falsely committing reboot
        async def _ensure_fail():
            return False

        dead_wb = SimpleNamespace(
            ensure_listener_alive=_ensure_fail,
            is_listener_alive=lambda: False,
        )
        host2 = RuntimeAppHost(peer=SimpleNamespace(), bootstrap={})
        host2.app = SimpleNamespace(
            agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
            startup_status={"services_ready": True, "phase": "ready"},
            runtimes=[],
            workbench_api=dead_wb,
            run=_idle_run,
        )
        with self.assertRaisesRegex(RuntimeError, "live workbench_api listener"):
            await host2.activate({"services": ["workbench_api"]})
        host2.task.cancel()
        await asyncio.gather(host2.task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
