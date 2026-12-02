import asyncio
import socket
import unittest
import urllib.request
from types import SimpleNamespace

from aiohttp import web

from orchestrator.runtime_app_host import RuntimeAppHost
from orchestrator.workbench_api import WorkbenchApiServer


class WorkbenchListenerRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_watchdog_recovers_closed_socket_and_cleans_up_failed_rebind_sites(self):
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
        wb._listener_watchdog_task = asyncio.create_task(wb._listener_watchdog_loop())

        blocker = None
        try:
            self.assertTrue(wb.is_listener_alive())
            url = f"http://127.0.0.1:{wb.bound_port}/ping"
            body = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=3).read().decode())
            self.assertIn('"ok": true', body)

            # 1. Simulate Windows ProactorEventLoop closing the underlying listening socket
            for raw_sock in tuple(getattr(wb.site._server, "_sockets", ()) or ()):
                raw_sock.close()
            self.assertFalse(wb.is_listener_alive())

            # Wait for the 2s watchdog to automatically rebind the exact same port
            for _ in range(30):
                if wb.is_listener_alive():
                    break
                await asyncio.sleep(0.15)
            self.assertTrue(wb.is_listener_alive())
            self.assertEqual(len(wb.runner.sites), 1)
            body_after = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=3).read().decode())
            self.assertIn('"ok": true', body_after)

            # 2. Simulate port temporarily occupied during rebind -> failed site must be cleaned up
            for raw_sock in tuple(getattr(wb.site._server, "_sockets", ()) or ()):
                raw_sock.close()
            self.assertFalse(wb.is_listener_alive())

            blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            blocker.bind(("127.0.0.1", wb.bound_port))
            blocker.listen(1)

            with self.assertRaises(OSError):
                await wb.ensure_listener_alive()
            self.assertEqual(len(wb.runner.sites), 0)

            # Release blocker -> recovery succeeds cleanly with exactly 1 active site
            blocker.close()
            blocker = None
            self.assertTrue(await wb.ensure_listener_alive())
            self.assertEqual(len(wb.runner.sites), 1)
            body_final = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=3).read().decode())
            self.assertIn('"ok": true', body_final)
        finally:
            if blocker is not None:
                blocker.close()
            wb._listener_watchdog_task.cancel()
            await asyncio.gather(wb._listener_watchdog_task, return_exceptions=True)
            await wb.runner.cleanup()

    async def test_activate_calls_ensure_listener_alive_and_rejects_failure(self):
        called = {"ok": False}

        async def _ensure_ok():
            called["ok"] = True
            return True

        async def _idle_run():
            await asyncio.sleep(5)

        host = RuntimeAppHost(peer=SimpleNamespace(), bootstrap={})
        host.app = SimpleNamespace(
            agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
            startup_status={"services_ready": True, "phase": "ready"},
            runtimes=[],
            workbench_api=SimpleNamespace(ensure_listener_alive=_ensure_ok),
            run=_idle_run,
        )
        res = await host.activate({"services": ["workbench_api"]})
        self.assertEqual(res["status"], "ready")
        self.assertTrue(called["ok"])
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)

        async def _ensure_fail():
            return False

        host2 = RuntimeAppHost(peer=SimpleNamespace(), bootstrap={})
        host2.app = SimpleNamespace(
            agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
            startup_status={"services_ready": True, "phase": "ready"},
            runtimes=[],
            workbench_api=SimpleNamespace(ensure_listener_alive=_ensure_fail),
            run=_idle_run,
        )
        with self.assertRaisesRegex(RuntimeError, "live workbench_api listener"):
            await host2.activate({"services": ["workbench_api"]})
        host2.task.cancel()
        await asyncio.gather(host2.task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
