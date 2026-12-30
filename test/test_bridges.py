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
import soundbar  # noqa: E402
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


SOUNDBAR = "ACME Bar"
DUMP = """Bluetooth Status
  Bonded devices:
    02:00:00:00:00:0A [  LE  ] Remote
    02:00:00:00:44:AD [BR/EDR] ACME Bar(AD)

  === A2dpStateMachine for XX:XX:XX:XX:44:AD ===
    mConnectionState: {bar}, mLastConnectionState: CONNECTED
  === A2dpStateMachine for XX:XX:XX:XX:55:BE ===
    mConnectionState: {other}, mLastConnectionState: CONNECTED
"""


class FakeBox:
    """A box whose soundbar comes back after a given number of Bluetooth restarts or a given delay."""

    def __init__(self, clock: list[float], restarts_needed: int = 99, back_at: float = 1e9, **links: bool):
        self.clock, self.restarts_needed, self.back_at = clock, restarts_needed, back_at
        self.links = {"is_bonded": True, "is_other_connected": False} | links
        self.restarts = 0

    def connect(self) -> bool:
        return True

    def audio_links(self, _name: str) -> soundbar.AudioLinks:
        is_back = self.restarts >= self.restarts_needed or self.clock[0] >= self.back_at
        return soundbar.AudioLinks(is_connected=is_back, **self.links)

    def restart_bluetooth(self) -> None:
        self.restarts += 1


class SoundbarTest(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        fake_time = mock.Mock(monotonic=lambda: self.clock[0], sleep=self.advance)
        patcher = mock.patch.object(soundbar, "time", fake_time)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.is_on = True
        self.keeper = soundbar.SoundbarKeeper(SOUNDBAR, lambda: self.is_on)

    def advance(self, seconds: float) -> None:
        self.clock[0] += seconds

    def bring_back(self, **box: object) -> tuple[str, int, int]:
        fake = FakeBox(self.clock, **box)
        with mock.patch("builtins.print"):
            return self.keeper.bring_back(fake), fake.restarts, self.keeper.resets_requested

    def test_the_state_is_read_from_the_masked_addresses(self):
        read = soundbar.parse_audio_links
        idle = DUMP.format(bar="DISCONNECTED", other="DISCONNECTED")
        self.assertEqual(read(idle, SOUNDBAR), soundbar.AudioLinks(True, False, False))
        connected = DUMP.format(bar="CONNECTED", other="DISCONNECTED")
        self.assertTrue(read(connected, SOUNDBAR).is_connected)
        in_use = connected.replace("44:AD ===", "44:AD (Active) ===")  # the device that plays the sound
        self.assertEqual(read(in_use, SOUNDBAR), soundbar.AudioLinks(True, True, False))
        self.assertTrue(read(DUMP.format(bar="CONNECTING", other="CONNECTED"), SOUNDBAR).is_other_connected)
        self.assertFalse(read(idle, "Another bar").is_bonded)

    def test_a_box_that_connects_by_itself_is_left_alone(self):
        self.assertEqual(self.bring_back(back_at=1004), ("connected", 0, 0))

    def test_headphones_are_left_alone(self):
        self.assertEqual(self.bring_back(is_other_connected=True)[1:], (0, 0))

    def test_an_unpaired_soundbar_is_never_power_cycled(self):
        self.assertEqual(self.bring_back(is_bonded=False)[1:], (0, 0))

    def test_a_bluetooth_restart_comes_before_the_power_cycle(self):
        self.assertEqual(self.bring_back(restarts_needed=1), ("connected after a Bluetooth restart", 1, 0))

    def test_a_silent_soundbar_is_power_cycled_once_then_left_alone_for_a_while(self):
        self.assertEqual(self.bring_back(), ("still silent after a power cycle", 2, 1))
        self.assertEqual(self.bring_back(), ("silent, already power cycled recently", 1, 1))
        self.advance(soundbar.RESET_COOLDOWN_SECONDS)
        self.assertEqual(self.bring_back()[2], 2)

    def test_no_power_cycle_once_the_box_is_off(self):
        self.is_on = False
        self.assertEqual(self.bring_back(), ("box turned off meanwhile", 1, 0))

    def test_a_failed_check_never_raises(self):
        box = mock.Mock(connect=mock.Mock(return_value=False))
        with mock.patch("builtins.print") as printed:
            self.keeper.check(box)
        self.assertIn("check stopped", str(printed.call_args))
        self.assertEqual(self.keeper.resets_requested, 0)

    def test_the_port_of_the_right_box_is_used(self):
        rows = "\n".join(
            f"=;eth0;IPv4;adb-{host};{soundbar.ADB_SERVICE};local;Android.local;{host};{port};" + '"v=1"'
            for host, port in (("192.0.2.1", 1111), ("192.0.2.2", 2222))
        )
        with mock.patch.object(soundbar, "run", side_effect=[rows, "", "connected to 192.0.2.2:2222"]) as run:
            self.assertTrue(soundbar.BoxShell("192.0.2.2").connect())
        self.assertEqual(run.call_args.args[-2:], ("connect", "192.0.2.2:2222"))


class SoundbarTriggerTest(unittest.TestCase):
    def setUp(self):
        self.bridge = load("chromecast-bridge.py", "Box", BOX_MAC, SOUNDBAR)
        self.addCleanup(self.bridge.loop.close)
        self.bridge.remote = mock.Mock(is_on=True, host="192.0.2.2")
        self.bridge.threading = mock.Mock()
        self.bridge.threading.Thread.return_value.is_alive.return_value = False
        self.started = self.bridge.threading.Thread.return_value.start

    def test_only_a_power_on_starts_a_check(self):
        for is_on, checks in ((False, 0), (True, 1), (True, 1), (False, 1), (True, 2)):
            self.bridge.follow_power(is_on)
            self.assertEqual(self.started.call_count, checks)

    def test_a_box_that_left_the_network_is_checked_when_it_comes_back(self):
        with mock.patch.object(self.bridge, "loop"):
            for available, checks in ((True, 1), (False, 1), (True, 2)):
                self.bridge.on_availability_changed(available)
                self.assertEqual(self.started.call_count, checks)

    def test_the_requests_are_published_even_while_the_box_sleeps(self):
        self.bridge.soundbar_keeper.resets_requested = 3
        self.assertEqual(self.bridge.read_state(), {"etat": "injoignable", "allume": False, "resets_barre": 3})


if __name__ == "__main__":
    unittest.main()
