#!/usr/bin/env python3
"""Offline tests of the Python bridges: no network, no box; their dependencies are replaced by stubs."""

import asyncio
import importlib.util
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

BRIDGE = Path(__file__).resolve().parent.parent / "bridge"
BOX_MAC = "02:00:00:00:00:01"
TV_MAC = "020000000002"
sys.path.insert(0, str(BRIDGE))
import wake_on_lan  # noqa: E402


def load(script: str, *arguments: str) -> types.ModuleType:
    """Import a bridge script as if started with these arguments, over stubbed dependencies."""
    remote_library = types.ModuleType("androidtvremote2")
    remote_library.AndroidTVRemote = mock.Mock()
    for name in ("CannotConnect", "ConnectionClosed", "InvalidAuth"):
        setattr(remote_library, name, type(name, (Exception,), {}))
    stubs = {"pychromecast": mock.MagicMock(), "androidtvremote2": remote_library}
    spec = importlib.util.spec_from_file_location("bridge_under_test", BRIDGE / script)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "argv", [script, *arguments]):
        spec.loader.exec_module(module)
    return module


class WakeOnLanTest(unittest.TestCase):
    def test_the_packet_is_the_standard_one(self):
        self.assertEqual(wake_on_lan.magic_packet(BOX_MAC), b"\xff" * 6 + bytes.fromhex("020000000001") * 16)
        with self.assertRaises(ValueError):
            wake_on_lan.magic_packet("0200")

    def test_packets_are_repeated_during_the_block_only(self):
        with mock.patch.object(wake_on_lan, "REPEAT_SECONDS", 0.01), mock.patch("socket.socket") as factory:
            sock = factory.return_value.__enter__.return_value
            with wake_on_lan.kept_awake(BOX_MAC):
                for _ in range(500):
                    if sock.sendto.call_count >= 3:
                        break
                    wake_on_lan.threading.Event().wait(0.01)
            sent = sock.sendto.call_count
        self.assertGreaterEqual(sent, 3)
        sock.sendto.assert_called_with(wake_on_lan.magic_packet(BOX_MAC), ("255.255.255.255", 9))

    def test_nothing_is_sent_without_an_address(self):
        with mock.patch("socket.socket") as factory, wake_on_lan.kept_awake(None):
            pass
        factory.assert_not_called()


class TvWakeTest(unittest.TestCase):
    def run_once(self, *arguments: str) -> list[str]:
        """Feed one wake packet of the TV to cec-wake.py and return what it did, in order."""
        script = load("cec-wake.py", TV_MAC, "Box", *arguments)
        events = []

        @contextmanager
        def kept_awake(mac):
            events.append(f"awake {mac}")
            yield
            events.append("released")

        sock = mock.Mock()
        sock.recvfrom.side_effect = [(wake_on_lan.magic_packet(TV_MAC), ("127.0.0.1", 9)), KeyboardInterrupt]
        with (
            mock.patch.object(script, "kept_awake", kept_awake),
            mock.patch.object(script, "wake_tv", lambda: events.append("wake tv")),
            mock.patch.object(script.socket, "socket", return_value=sock),
            self.assertRaises(KeyboardInterrupt),
        ):
            script.main()
        return events

    def test_the_box_is_kept_awake_while_the_tv_is_woken(self):
        self.assertEqual(self.run_once(BOX_MAC), [f"awake {BOX_MAC}", "wake tv", "released"])

    def test_the_box_address_is_optional(self):
        self.assertEqual(self.run_once(), ["awake None", "wake tv", "released"])


class PowerKeyTest(unittest.TestCase):
    def setUp(self):
        self.bridge = load("chromecast-bridge.py", "Box", BOX_MAC)
        self.addCleanup(self.bridge.loop.close)

    def wake(self, is_on: bool) -> mock.Mock:
        """Run wake_and_power_on() against a box that connects at once, and return its remote."""
        bridge = self.bridge
        remote = mock.Mock(is_on=is_on)

        async def connect():
            bridge.remote = remote
            bridge.state.update(status=bridge.STATUS_OK, reachable=True)

        with mock.patch.object(bridge, "connect", connect), mock.patch.object(bridge, "kept_awake") as awake:
            bridge.loop.run_until_complete(bridge.wake_and_power_on())
        awake.assert_called_once_with(BOX_MAC)
        return remote

    def press_power(self, bridge: types.ModuleType) -> tuple[dict, mock.Mock]:
        handler = mock.Mock(reply=lambda body, status=200: body)
        with mock.patch.object(bridge, "loop") as loop:
            return bridge.Handler.post_key(handler, {"touche": "marche"}), loop

    def test_a_sleeping_box_is_turned_on(self):
        self.wake(is_on=False).send_key_command.assert_called_once_with("POWER")

    def test_a_box_that_woke_up_on_is_not_turned_off(self):
        self.wake(is_on=True).send_key_command.assert_not_called()

    def test_a_box_that_does_not_answer_is_looked_up_again(self):
        bridge = self.bridge

        async def connect():
            await asyncio.sleep(60)

        with (
            mock.patch.object(bridge, "connect", connect),
            mock.patch.object(bridge, "kept_awake"),
            mock.patch.object(bridge, "WAKE_TIMEOUT_SECONDS", 0.01),
            mock.patch.object(bridge, "start_connection") as restarted,
        ):
            bridge.loop.run_until_complete(bridge.wake_and_power_on())
        restarted.assert_called_once_with()

    def test_the_power_key_wakes_an_unreachable_box(self):
        answer, loop = self.press_power(self.bridge)
        self.assertEqual(answer, {"ok": True})
        loop.call_soon_threadsafe.assert_called_once_with(self.bridge.start_wake)

    def test_a_connected_box_gets_the_key_itself(self):
        self.bridge.remote = mock.Mock(volume_info=None)
        self.bridge.state.update(status=self.bridge.STATUS_OK, reachable=True)
        _, loop = self.press_power(self.bridge)
        loop.call_soon_threadsafe.assert_called_once_with(self.bridge.remote.send_key_command, "POWER")

    def test_unreachable_means_off_only_with_an_address(self):
        self.assertEqual(self.bridge.read_state(), {"etat": "injoignable", "allume": False})
        without_address = load("chromecast-bridge.py", "Box")
        self.addCleanup(without_address.loop.close)
        self.assertEqual(without_address.read_state(), {"etat": "injoignable"})
        self.assertEqual(self.press_power(without_address)[0], {"ok": False})


if __name__ == "__main__":
    unittest.main()
