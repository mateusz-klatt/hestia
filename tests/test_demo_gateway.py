"""The made-up gateway of the App Review demo, against the real standalone session and IR client."""
from __future__ import annotations

import asyncio
import errno
import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from hestia import commands, flipper, proxy, server
from hestia.protocol import Frame, build_frame, iter_frames, tlv
from hestia.proxy import ProxyRuntime
from hestia.registry import Registry
from tools.demo import gateway


def _frame(raw: bytes) -> Frame:
    return Frame(next(iter_frames(raw)))


async def _until(check) -> None:
    async with asyncio.timeout(10):
        while not check():
            await asyncio.sleep(0.01)


class DemoGatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A registry with entries, as after the seed: then an unknown node is ignored at first.
        registry = Registry(Path(tmp.name) / "registry.json", {"2": {"name": "Lamp"}})
        self.rt = ProxyRuntime(registry=registry, mode="standalone")
        gap = mock.patch.object(proxy, "INJECT_GAP_SECS", 0)
        gap.start()
        self.addCleanup(gap.stop)
        self.gateway = gateway.DemoGateway()
        self.port = await self._serve(0)
        self.client = asyncio.create_task(self.gateway.run(self.port, retry_secs=0.01))
        self.addAsyncCleanup(self._stop)
        await self._reported()

    async def _serve(self, port: int) -> int:
        self.server = await asyncio.start_server(
            lambda r, w: server.StandaloneSession(self.rt, r, w).run(), "127.0.0.1", port)
        return self.server.sockets[0].getsockname()[1]

    async def _stop(self):
        self.client.cancel()
        await asyncio.gather(self.client, return_exceptions=True)
        self.server.close()
        await self.server.wait_closed()

    async def _reported(self):
        await _until(lambda: self.rt.classifier.nodes.get(14) and self.rt.classifier.nodes[14].battery)

    async def _send(self, **op):
        self.assertTrue((await proxy.process_control_op(self.rt, op))["ok"])

    async def test_every_device_appears_with_its_type_at_the_first_report(self):
        types = {node: info["type"] for node, info in self.rt.classifier.report().items()}
        self.assertEqual(types, {2: "light", 3: "light", 4: "light", 5: "blind", 6: "blind", 7: "thermostat",
                                 8: "thermostat", 9: "door", 10: "door", 11: "motion", 12: "plug", 13: "smoke",
                                 14: "water"})
        state = self.rt.state
        self.assertEqual(state.switches, {2: True, 3: False, 12: True})
        self.assertEqual(state.gang, {4: {1: True, 2: False}})
        self.assertEqual(state.levels, {5: 80, 6: 0})
        self.assertEqual((state.thermostat_setpoint, state.thermostat_on, state.temperature),
                         ({7: 21, 8: 18}, {7: True, 8: False}, {7: 20, 8: 19}))
        self.assertEqual((state.doors, state.motion), ({9: "closed", 10: "closed"}, {11: False}))
        self.assertEqual((state.plug_w, state.plug_kwh), ({12: 42}, {12: 12.34}))

    async def test_commands_are_carried_out_and_outlive_a_restart_of_hestia(self):
        await self._send(op="switch", node=2, on=False)
        await self._send(op="switch", node=4, endpoint=2, on=True)
        await self._send(op="switch", node=12, on=False)
        await self._send(op="cover", node=5, value=30)
        await self._send(op="thermostat", node=7, celsius=19)
        await self._send(op="thermostat_power", node=7, on=False)
        await _until(lambda: self.rt.state.levels[5] == 30 and self.rt.state.plug_w[12] == 0)
        session = self.rt.sessions[0]
        await session.inject_to_device(commands.get_temperature(9, 7))     # answered: the commands before it arrived
        await _until(lambda: self.gateway.home[7]["mode"] == gateway._mode(False))

        self.server.close()
        session.writer.close()
        await _until(lambda: not self.rt.sessions)
        self.rt = ProxyRuntime(registry=self.rt.registry, mode="standalone")
        await self._serve(self.port)
        await self._reported()
        state = self.rt.state
        self.assertEqual(state.switches, {2: False, 3: False, 12: False})
        self.assertEqual(state.gang, {4: {1: True, 2: True}})
        self.assertEqual((state.levels[5], state.plug_w[12]), (30, 0))
        self.assertEqual((state.thermostat_setpoint[7], state.thermostat_on[7]), (19, False))

    async def test_refuses_ordinary_production_port_before_publishing_telemetry(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prod_rt = ProxyRuntime(registry=Registry(Path(tmp.name) / "prod.json"), mode="standalone")
        prod_server = await asyncio.start_server(
            lambda r, w: server.StandaloneSession(prod_rt, r, w).run(), "127.0.0.1", 0)
        self.addAsyncCleanup(prod_server.wait_closed)
        self.addCleanup(prod_server.close)
        prod_port = prod_server.sockets[0].getsockname()[1]
        with mock.patch.object(gateway, "PRODUCTION_PORT", prod_port):
            with self.assertRaisesRegex(ValueError, "production device port"):
                await gateway.DemoGateway().connect(prod_port)
            with self.assertRaisesRegex(ValueError, "production device port"):
                await gateway.DemoGateway().run(prod_port)
            with self.assertRaises(SystemExit):
                await gateway.main({"HESTIA_DEMO": "1", "HESTIA_LISTEN_PORT": str(prod_port)})
        await asyncio.sleep(0.05)
        self.assertEqual(prod_rt.sessions, [])
        self.assertEqual(prod_rt.classifier.report(), {})


class AnswerTest(unittest.TestCase):
    def setUp(self):
        self.gateway = gateway.DemoGateway()

    def _reports(self, raw: bytes) -> list:
        return [(f.tlvs()[0].value[0], f.tlvs()[1].value) for f in map(Frame, iter_frames(self.gateway.answer(_frame(raw))))]

    def test_thermostat_polls_are_answered(self):
        self.assertEqual(self._reports(commands.get_thermostat_mode(1, 7)), [(7, gateway._mode(True))])
        self.assertEqual(self._reports(commands.get_temperature(1, 7)), [(7, gateway._temperature(20))])

    def test_node_level_switch_updates_every_gang_of_a_multigang_switch(self):
        self.assertEqual(
            self._reports(commands.set_switch(1, 4, False)),
            [(4, gateway._gang(1, False)), (4, gateway._gang(2, False))],
        )
        self.assertEqual(self.gateway.home[4]["gang1"], gateway._gang(1, False))
        self.assertEqual(self.gateway.home[4]["gang2"], gateway._gang(2, False))
        self.assertEqual(
            self._reports(commands.set_switch(2, 4, True)),
            [(4, gateway._gang(1, True)), (4, gateway._gang(2, True))],
        )

    def test_out_of_range_setpoint_is_clamped_instead_of_crashing(self):
        self.assertEqual(self._reports(commands.set_thermostat(1, 7, 300.0)), [])
        self.assertEqual(self.gateway.home[7]["setpoint"], gateway._setpoint(255))

    def test_a_batch_reaches_every_device(self):
        elements = (bytes.fromhex("01010305") + bytes.fromhex("260110") + bytes.fromhex("02010704")
                    + bytes.fromhex("600d0001250100") + bytes.fromhex("03010302") + bytes.fromhex("250100"))
        self.assertEqual(self._reports(commands.scene_batch(1, elements)), [(5, gateway._level(16))])
        self.assertEqual(self.gateway.home[4]["gang1"], gateway._gang(1, False))
        self.assertEqual(self.gateway.home[2]["switch"], gateway._switch(False))

    def test_truncated_scene_batch_element_is_rejected_without_mutating_state(self):
        before = gateway.demo_home()
        # Declared attribute length 4 with only 3 bytes present (25 01 00 would turn node 2 off if sliced).
        truncated_single = bytes.fromhex("01010402250100")
        # Valid first element followed by a truncated second element.
        truncated_second = bytes.fromhex("01010302250100") + bytes.fromhex("02010704600d00012501")
        # Valid first element followed by trailing garbage shorter than a 4-byte element header.
        trailing_stub = bytes.fromhex("01010302250100") + bytes.fromhex("0201")
        for payload in (truncated_single, truncated_second, trailing_stub):
            with self.subTest(payload=payload.hex()):
                frame = _frame(commands.scene_batch(1, payload))
                self.assertEqual(gateway.commands_in(frame), [])
                self.assertEqual(self._reports(commands.scene_batch(1, payload)), [])
                self.assertEqual(self.gateway.home, before)

    def test_commands_a_device_does_not_know_change_nothing(self):
        before = gateway.demo_home()
        for raw in (commands.set_level(1, 2, 50), commands.set_switch(1, 5, True), commands.set_switch(1, 200, True),
                    commands.set_endpoint_switch(1, 4, 3, True), commands.set_thermostat(1, 2, 20),
                    build_frame(0x1E, 0x07), build_frame(0x1E, 0x32), build_frame(0x64, 0x03, tlv(0x0067, b"\x02"))):
            with self.subTest(raw=raw.hex()):
                self.assertEqual(self._reports(raw), [])
        self.assertEqual(self.gateway.home, before)


class DemoTransmitterTest(unittest.IsolatedAsyncioTestCase):
    def _link(self) -> str:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return str(Path(tmp.name) / "ir")

    async def test_the_real_client_can_send_through_it_again_and_again(self):
        link = self._link()
        os.symlink("/nonexistent/old", link)                              # left by a killed run
        transmitter = gateway.DemoTransmitter(link)
        transmitter.open()
        with mock.patch.object(flipper, "_drain"):
            for button in ("on_cool_22", "off"):
                await asyncio.to_thread(flipper.transmit_ir, "/ext/infrared/klima.ir", button, device=link)
        transmitter.close()
        self.assertFalse(os.path.lexists(link))

    async def test_a_real_file_is_never_replaced(self):
        link = self._link()
        Path(link).write_text("keep")
        with mock.patch.object(os, "openpty", wraps=os.openpty) as openpty:
            with self.assertRaises(FileExistsError):
                gateway.DemoTransmitter(link).open()
        openpty.assert_not_called()
        self.assertEqual(Path(link).read_text(), "keep")

    async def test_a_live_symlink_is_never_replaced_and_close_removes_only_owned_link(self):
        link = self._link()
        first = gateway.DemoTransmitter(link)
        first.open()
        first_target = os.readlink(link)
        try:
            # A second instance must not replace a live symlink pointing at the first instance's PTY.
            with mock.patch.object(os, "openpty", wraps=os.openpty) as openpty:
                with self.assertRaises(FileExistsError):
                    gateway.DemoTransmitter(link).open()
            openpty.assert_not_called()
            self.assertEqual(os.readlink(link), first_target)

            # Simulate an overlapping replacement: if the link now points elsewhere, first.close() leaves it alone.
            other_target = Path(link).with_name("successor-pty")
            other_target.write_text("live")
            os.unlink(link)
            os.symlink(str(other_target), link)
            first.close()
            self.assertTrue(os.path.islink(link))
            self.assertEqual(os.readlink(link), str(other_target))
        finally:
            if os.path.islink(link) and os.readlink(link) == first_target:
                first.close()

    async def test_open_closes_pty_descriptors_on_symlink_error(self):
        link = self._link()
        with mock.patch.object(os, "symlink", side_effect=OSError("boom")), \
                mock.patch.object(os, "close", wraps=os.close) as close_fd:
            with self.assertRaises(OSError):
                gateway.DemoTransmitter(link).open()
        self.assertEqual(close_fd.call_count, 3)  # 2 PTY fds + 1 parent dir lock fd

    async def test_open_rolls_back_symlink_and_fds_if_add_reader_fails(self):
        link = self._link()
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "add_reader", side_effect=RuntimeError("reader failed")), \
                mock.patch.object(os, "close", wraps=os.close) as close_fd:
            with self.assertRaisesRegex(RuntimeError, "reader failed"):
                gateway.DemoTransmitter(link).open()
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(close_fd.call_count, 3)  # 2 PTY fds + 1 parent dir lock fd

    async def test_unreadable_symlink_is_not_treated_as_dangling(self):
        link = self._link()
        os.symlink("/protected/flipper", link)
        with mock.patch.object(os, "stat", side_effect=PermissionError(errno.EACCES, "denied")), \
                mock.patch.object(os, "openpty", wraps=os.openpty) as openpty:
            with self.assertRaises(FileExistsError):
                gateway.DemoTransmitter(link).open()
        openpty.assert_not_called()
        self.assertEqual(os.readlink(link), "/protected/flipper")

    async def test_close_closes_both_pty_fds_even_when_parent_directory_is_gone(self):
        link = self._link()
        parent = Path(link).parent
        transmitter = gateway.DemoTransmitter(link)
        transmitter.open()
        shutil.rmtree(parent)
        with mock.patch.object(os, "close", wraps=os.close) as close_fd:
            transmitter.close()
        self.assertEqual(close_fd.call_count, 2)

    async def test_an_abandoned_session_does_not_block_the_next_one(self):
        command = flipper._main_frame(1, flipper._APP_START, b"")
        for separate in (True, False):
            with self.subTest(separate=separate):
                transmitter = gateway.DemoTransmitter("unused")
                self.assertTrue(transmitter.feed(transmitter.START + command))
                prologue = [b"\x03loader close\r", transmitter.START + command]
                replies = [transmitter.feed(p) for p in (prologue if separate else [b"".join(prologue)])]
                self.assertEqual(replies[-1], b"\x02\x08\x01")


class MainTest(unittest.IsolatedAsyncioTestCase):
    async def test_it_refuses_to_run_without_the_demo_switch(self):
        with mock.patch.object(gateway.DemoGateway, "run") as run, self.assertRaises(SystemExit):
            await gateway.main({"HESTIA_LISTEN_PORT": "1"})
        run.assert_not_called()

    async def test_it_uses_hestias_own_settings(self):
        with TemporaryDirectory() as tmp, mock.patch.object(gateway.DemoGateway, "run") as run:
            link = f"{tmp}/ir"
            run.side_effect = lambda _port: self.assertTrue(os.path.islink(link))
            await gateway.main({"HESTIA_DEMO": "1", "HESTIA_LISTEN_PORT": "18926", "HESTIA_FLIPPER_DEV": link})
            run.assert_awaited_once_with(18926)
            self.assertFalse(os.path.lexists(link))
            run.side_effect = None
            await gateway.main({"HESTIA_DEMO": "1"})
            run.assert_awaited_with(gateway.DEFAULT_DEMO_PORT)
            # Refuses production's default port before touching the IR symlink or connecting.
            with self.assertRaises(SystemExit):
                await gateway.main({"HESTIA_DEMO": "1", "HESTIA_LISTEN_PORT": "8925", "HESTIA_FLIPPER_DEV": link})
            self.assertFalse(os.path.lexists(link))
            with self.assertRaises(SystemExit):
                await gateway.main({"HESTIA_DEMO": "1", "HESTIA_LISTEN_PORT": "0"})


if __name__ == "__main__":
    unittest.main()
