#!/usr/bin/env python3
"""Offline tests of the Python bridges: no network, no box; their dependencies are replaced by stubs."""

import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest import mock

BRIDGE = Path(__file__).resolve().parent.parent / "bridge"
BOX_MAC = "02:00:00:00:00:01"
TV_MAC = "020000000002"
sys.path.insert(0, str(BRIDGE))
import box_shell  # noqa: E402
import night_restart  # noqa: E402
import playback  # noqa: E402
import soundbar  # noqa: E402
import soundbar_pairing  # noqa: E402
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

    def wake(self, *, is_on: bool = False, ignored_keys: int = 0) -> tuple[mock.Mock, list[bool]]:
        """Run wake_and_power_on() against a box that connects at once and ignores the first keys.

        Return its remote, and whether the box was still kept awake at each key and once on.
        """
        bridge, held, awake_when = self.bridge, [], []
        remote = mock.Mock(is_on=is_on)

        def turn_on():
            awake_when.append(bool(held))
            remote.is_on = True

        def press(_key):
            awake_when.append(bool(held))
            if remote.send_key_command.call_count > ignored_keys:
                bridge.loop.call_later(0.02, turn_on)  # a box needs a moment to act on the key

        async def connect():
            bridge.remote = remote
            bridge.state.update(status=bridge.STATUS_OK, reachable=True)

        @contextmanager
        def kept_awake(mac):
            held.append(mac)
            yield
            held.clear()

        remote.send_key_command.side_effect = press
        with (
            mock.patch.object(bridge, "connect", connect),
            mock.patch.object(bridge, "kept_awake", kept_awake),
            mock.patch.object(bridge, "WAKE_KEY_SECONDS", 0.15),
        ):
            bridge.loop.run_until_complete(bridge.wake_and_power_on())
            bridge.loop.run_until_complete(asyncio.sleep(0.05))
        return remote, awake_when

    def press_power(self, bridge: types.ModuleType) -> tuple[dict, mock.Mock]:
        handler = mock.Mock(reply=lambda body, status=200: body)
        with mock.patch.object(bridge, "loop") as loop:
            return bridge.Handler.post_key(handler, {"touche": "marche"}), loop

    def test_a_sleeping_box_is_turned_on(self):
        remote, _ = self.wake()
        remote.send_key_command.assert_called_once_with("WAKEUP")

    def test_the_box_is_kept_awake_until_it_is_on(self):
        _, awake_when = self.wake(ignored_keys=1)
        self.assertEqual(awake_when, [True, True, True])

    def test_an_ignored_key_is_repeated_a_few_times(self):
        self.assertEqual(self.wake(ignored_keys=2)[0].send_key_command.call_count, 3)
        remote, _ = self.wake(ignored_keys=99)
        self.assertEqual(remote.send_key_command.call_count, self.bridge.WAKE_KEY_ATTEMPTS)

    def test_a_box_that_woke_up_on_is_not_turned_off(self):
        self.wake(is_on=True)[0].send_key_command.assert_not_called()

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
        self.failures: list[soundbar.datetime] = []
        self.box_now: soundbar.datetime | None = None
        self.commands: list[str] = []
        self.silences: list[tuple[float, float]] = []  # when the soundbar is away, whatever is tried

    def shell(self, command: str) -> str:
        self.commands.append(command)
        return ""

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        self.is_closed = True

    def audio_links(self, _name: str) -> soundbar.AudioLinks:
        is_back = self.restarts >= self.restarts_needed or self.clock[0] >= self.back_at
        is_back = is_back and not any(start <= self.clock[0] < end for start, end in self.silences)
        return soundbar.AudioLinks(is_connected=is_back, **self.links)

    def recent_start_failures(self, after: soundbar.datetime | None = None) -> list[soundbar.datetime]:
        return [stamp for stamp in self.failures if after is None or stamp > after]

    def now(self) -> soundbar.datetime | None:
        return self.box_now

    def restart_bluetooth(self) -> None:
        self.restarts += 1


class SoundbarTest(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        fake_time = mock.Mock(monotonic=lambda: self.clock[0], sleep=self.advance)
        for module in (soundbar, soundbar_pairing, box_shell):
            patcher = mock.patch.object(module, "time", fake_time)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.is_on = True
        self.keeper = soundbar.SoundbarKeeper(SOUNDBAR, lambda: self.is_on)

    def advance(self, seconds: float) -> None:
        self.clock[0] += seconds

    def check(self, box: object, seconds: float = 60) -> list[str]:
        """Turn the box on, then off after this time; return what was printed."""
        off_at = self.clock[0] + seconds
        self.keeper.is_box_on = lambda: self.clock[0] < off_at
        with mock.patch("builtins.print") as printed:
            self.keeper.check(box)
        return [" ".join(call.args) for call in printed.call_args_list]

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

    def test_an_unpaired_soundbar_with_headphones_is_left_alone(self):
        self.assertEqual(self.bring_back(is_bonded=False, is_other_connected=True), ("connected", 0, 0))

    def test_an_unpaired_soundbar_is_paired_or_power_cycled_then_paired(self):
        with (
            mock.patch.object(soundbar, "pair_soundbar", return_value=True),
            mock.patch("builtins.print"),
        ):
            bar = FakeBox(self.clock, is_bonded=False, back_at=0)
            self.assertEqual(self.keeper.bring_back(bar), "paired and connected")
            self.assertEqual(self.keeper.resets_requested, 0)
        with (
            mock.patch.object(soundbar, "pair_soundbar", side_effect=[False, True]),
            mock.patch("builtins.print"),
        ):
            bar = FakeBox(self.clock, is_bonded=False, back_at=0)
            self.assertEqual(self.keeper.bring_back(bar), "paired and connected after a power cycle")
            self.assertEqual(self.keeper.resets_requested, 1)
        with (
            mock.patch.object(soundbar, "pair_soundbar", side_effect=[False, False]),
            mock.patch("builtins.print"),
        ):
            bar = FakeBox(self.clock, is_bonded=False)
            self.assertEqual(self.keeper.bring_back(bar), "not paired: soundbar not found after a power cycle")
            self.assertEqual(self.keeper.resets_requested, 2)

    def test_pairing_list_and_dialog_xml_match_only_the_soundbar(self):
        name = f"{SOUNDBAR}(01)"
        list_xml = (
            f'<hierarchy><node resource-id="android:id/title" text="{name}" bounds="[1304,20][1491,58]"/>'
            '<node resource-id="android:id/summary" text="00:11:22:33:44:55" bounds="[1304,66][1484,99]"/></hierarchy>'
        )
        self.assertEqual(soundbar_pairing.find_device_tap(list_xml, SOUNDBAR), (1397, 39))
        self.assertIsNone(soundbar_pairing.find_device_tap(list_xml, "Other bar"))
        dialog_xml = (
            '<hierarchy><node resource-id="com.android.tv.settings:id/pairing_instructions" '
            f'text="De\xa0: {name}\nAssocier l\'appareil avec cet appareil\xa0?"/>'
            '<node resource-id="com.android.tv.settings:id/action_title" text="Associer" '
            'bounds="[1216,515][1357,564]"/>'
            '<node resource-id="com.android.tv.settings:id/action_title" text="Annuler" '
            'bounds="[1216,643][1339,692]"/></hierarchy>'
        )
        self.assertEqual(soundbar_pairing.find_pair_confirm_tap(dialog_xml, SOUNDBAR), (1286, 539))
        self.assertIsNone(soundbar_pairing.find_pair_confirm_tap(dialog_xml, "Other bar"))
        self.assertEqual(
            soundbar_pairing.find_pair_confirm_tap(dialog_xml.replace("Associer", "Pair"), SOUNDBAR), (1286, 539)
        )
        reversed_xml = dialog_xml.replace("Associer", "TEMP").replace("Annuler", "Associer").replace("TEMP", "Annuler")
        self.assertEqual(soundbar_pairing.find_pair_confirm_tap(reversed_xml, SOUNDBAR), (1277, 667))

    def test_pair_soundbar_selects_confirms_and_backs_out_when_missing(self):
        name = f"{SOUNDBAR}(01)"
        list_xml = (
            f'<hierarchy><node resource-id="android:id/title" text="{name}" bounds="[10,20][30,40]"/></hierarchy>'
        )
        dialog_xml = (
            f'<hierarchy><node resource-id="com.android.tv.settings:id/pairing_instructions" text="{name}"/>'
            '<node resource-id="com.android.tv.settings:id/action_title" text="Associer" '
            'bounds="[100,200][300,240]"/></hierarchy>'
        )
        script = iter(
            [
                "",  # am start
                "topResumedActivity=com.android.tv.settings/.accessories.AddAccessoryActivity",
                list_xml,
                "",  # tap device
                "topResumedActivity=com.android.tv.settings/.accessories.BluetoothPairingDialog",
                dialog_xml,
                "",  # tap Associer
            ]
        )
        bar = FakeBox(self.clock)
        bar.shell = mock.Mock(side_effect=lambda _cmd: next(script, ""))
        bonded = iter([False, True])
        self.assertTrue(soundbar_pairing.pair_soundbar(bar, SOUNDBAR, lambda: True, lambda: next(bonded, True)))
        self.assertIn(mock.call("input tap 20 30"), bar.shell.call_args_list)
        self.assertIn(mock.call("input tap 200 220"), bar.shell.call_args_list)
        absent = FakeBox(self.clock)
        absent.shell = mock.Mock(
            return_value="topResumedActivity=com.android.tv.settings/.accessories.AddAccessoryActivity"
        )
        self.assertFalse(soundbar_pairing.pair_soundbar(absent, SOUNDBAR, lambda: True, lambda: False, scan_seconds=1))
        self.assertIn(mock.call("input keyevent BACK"), absent.shell.call_args_list)

    def test_wait_for_audio_confirms_a_pairing_dialog_for_the_soundbar(self):
        name = f"{SOUNDBAR}(01)"
        dialog_xml = (
            f'<hierarchy><node resource-id="com.android.tv.settings:id/pairing_instructions" text="{name}"/>'
            '<node resource-id="com.android.tv.settings:id/action_title" text="Associer" '
            'bounds="[100,200][300,240]"/></hierarchy>'
        )
        bar = FakeBox(self.clock, back_at=1002)
        replies = iter(
            [
                "topResumedActivity=com.android.tv.settings/.accessories.BluetoothPairingDialog",
                dialog_xml,
                "",
            ]
        )
        bar.shell = mock.Mock(side_effect=lambda _cmd: next(replies, ""))
        self.assertTrue(self.keeper.wait_for_audio(bar, 10))
        self.assertIn(mock.call("input tap 200 220"), bar.shell.call_args_list)

    def test_a_bluetooth_restart_comes_before_the_power_cycle(self):
        self.assertEqual(self.bring_back(restarts_needed=1), ("connected after a Bluetooth restart", 1, 0))

    def test_a_silent_soundbar_is_power_cycled_up_to_the_limit_then_left_alone(self):
        for attempt in range(1, soundbar.MAX_RESETS + 1):
            self.assertEqual(self.bring_back(), ("still silent after a power cycle", 2, attempt))
        self.assertEqual(self.bring_back(), (f"silent, gave up after {soundbar.MAX_RESETS} power cycles", 1, 5))
        # A new power-on check restores the retry budget and retries up to MAX_RESETS times.
        self.check(FakeBox(self.clock), 1000)
        self.assertEqual(self.keeper.resets_requested, 10)
        # Recovering also restores the retry budget right away.
        self.check(FakeBox(self.clock, back_at=0))
        self.assertEqual(self.keeper.resets_in_a_row, 0)

    def test_no_power_cycle_once_the_box_is_off(self):
        self.is_on = False
        self.assertEqual(self.bring_back(), ("box turned off meanwhile", 0, 0))

    def test_a_healthy_soundbar_is_watched_over_one_connection(self):
        healthy = FakeBox(self.clock, back_at=0)
        headphones = FakeBox(self.clock, is_other_connected=True)
        with (
            mock.patch.object(healthy, "connect", wraps=healthy.connect) as healthy_connect,
            mock.patch.object(headphones, "connect", wraps=headphones.connect) as headphones_connect,
        ):
            self.assertEqual(self.check(healthy, 7200), ["soundbar: connected"])
            self.assertEqual(self.check(headphones, 7200), ["soundbar: connected"])
        self.assertEqual((healthy_connect.call_count, headphones_connect.call_count), (1, 1))
        self.assertEqual((healthy.restarts, headphones.restarts, self.keeper.resets_requested), (0, 0, 0))
        self.assertTrue(healthy.is_closed and headphones.is_closed)
        self.assertLess(self.clock[0], 1000 + 2 * 7200 + 5)  # closed before the box sleeps, 10 s after it turned off

    def test_a_soundbar_lost_while_the_box_is_on_is_brought_back(self):
        for silence, restarts, resets in ((15, 0, 0), (35, 1, 0), (70, 1, 1)):
            with self.subTest(silence=silence):
                start = self.clock[0]
                box, before = FakeBox(self.clock, back_at=0), self.keeper.resets_requested
                box.silences = [(start + 30, start + 30 + silence)]
                printed = self.check(box, 600)
                self.assertEqual(printed[:2], ["soundbar: connected", "soundbar: lost while the box is on"])
                self.assertIn("connected", printed[-1])
                self.assertEqual((box.restarts, self.keeper.resets_requested - before), (restarts, resets))
                self.assertEqual(self.keeper.resets_in_a_row, 0)

    def test_a_soundbar_lost_for_good_is_given_up_then_noticed_when_it_returns(self):
        box = FakeBox(self.clock, back_at=0)
        box.silences = [(1030, 3000)]
        printed = self.check(box, 3600)
        self.assertEqual(self.keeper.resets_requested, soundbar.MAX_RESETS)
        self.assertEqual(sum("gave up" in line for line in printed), 1)
        self.assertEqual(self.keeper.resets_in_a_row, 0)

    def test_a_soundbar_that_freezes_while_the_box_is_on_is_power_cycled(self):
        box = FakeBox(self.clock, back_at=0)
        box.box_now = soundbar.datetime(2026, 12, 31, 2, 6, 40)
        frozen = [soundbar.datetime(2026, 12, 31, 2, 5, second) for second in (48, 59)]
        box.recent_start_failures = lambda after=None: frozen if self.clock[0] > 1100 and after is None else []
        self.check(box, 600)
        self.assertEqual(self.keeper.resets_requested, 1)

    def test_the_watch_goes_on_after_a_lost_adb_connection(self):
        box = FakeBox(self.clock, back_at=0)
        healthy, answers = box.audio_links, iter([None, "no answer", "no answer"])

        def audio_links(name: str) -> soundbar.AudioLinks:
            if error := next(answers, None):
                raise box_shell.BoxUnreachableError(error)
            return healthy(name)

        box.audio_links = audio_links
        printed = self.check(box, 600)
        self.assertEqual(printed, ["soundbar: connected", "soundbar: check stopped: no answer", "soundbar: connected"])

    def test_a_silent_power_on_retries_up_to_the_limit_in_one_session(self):
        dropped = FakeBox(self.clock)
        with (
            mock.patch.object(dropped, "connect", wraps=dropped.connect) as connect,
        ):
            self.check(dropped, 1000)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual((dropped.restarts, self.keeper.resets_requested), (2 * soundbar.MAX_RESETS, 5))
        self.assertTrue(dropped.is_closed)

    def test_start_failures_are_parsed_across_the_year_boundary(self):
        log = "\n".join(
            [
                "2027-01-01 00:00:10",
                "12-31 23:59:10.100 1 1 E droid.bluetooth: btif_a2dp_on_started: "
                "peer xx:xx:xx:xx:44:ad A2DP start request failed: status = 1",  # too old (60 s)
                "12-31 23:59:40.100 1 1 E droid.bluetooth: btif_a2dp_on_started: "
                "peer xx:xx:xx:xx:44:ad A2DP start request failed: status = 1",
                "12-31 23:59:55.100 1 1 E droid.bluetooth: btif_a2dp_on_started: "
                "peer xx:xx:xx:xx:99:99 A2DP start request failed: status = 1",  # other device
                "01-01 00:00:05.100 1 1 E droid.bluetooth: btif_a2dp_on_started: "
                "peer xx:xx:xx:xx:44:ad A2DP start request failed: status = 1",
            ]
        )
        found = soundbar.parse_start_failures(log, {"44:AD"})
        self.assertEqual(found, [soundbar.datetime(2026, 12, 31, 23, 59, 40), soundbar.datetime(2027, 1, 1, 0, 0, 5)])
        self.assertEqual(
            soundbar.parse_start_failures(log, {"44:AD"}, after=soundbar.datetime(2026, 12, 31, 23, 59, 40)),
            [soundbar.datetime(2027, 1, 1, 0, 0, 5)],
        )
        self.assertEqual(soundbar.parse_start_failures("bad date", {"44:AD"}), [])

    def test_a_connected_but_frozen_soundbar_is_power_cycled(self):
        t1 = soundbar.datetime(2026, 12, 31, 2, 5, 48)
        t2 = soundbar.datetime(2026, 12, 31, 2, 6, 3)
        frozen = FakeBox(self.clock, back_at=0)
        frozen.failures = [t1]
        self.assertEqual(self.check(frozen), ["soundbar: connected"])  # single glitch ignored
        self.assertEqual((frozen.restarts, self.keeper.resets_requested), (0, 0))
        frozen.failures = [t1, t2]
        frozen.box_now = soundbar.datetime(2026, 12, 31, 2, 6, 40)
        self.check(frozen)
        self.assertEqual((frozen.restarts, self.keeper.resets_requested), (1, 1))
        self.assertEqual(self.keeper.failures_after, frozen.box_now)
        # Old failures (and failures emitted during the cut window) do not trigger a second reset.
        self.check(frozen)
        self.assertEqual((frozen.restarts, self.keeper.resets_requested), (1, 1))

    def test_a_frozen_soundbar_still_failing_after_reset_is_reported(self):
        t1 = soundbar.datetime(2026, 12, 31, 2, 5, 48)
        t2 = soundbar.datetime(2026, 12, 31, 2, 6, 3)
        frozen = FakeBox(self.clock, back_at=0)
        frozen.failures = [t1, t2, soundbar.datetime(2026, 12, 31, 2, 7, 10), soundbar.datetime(2026, 12, 31, 2, 7, 25)]
        frozen.box_now = soundbar.datetime(2026, 12, 31, 2, 6, 40)
        with mock.patch("builtins.print"):
            self.assertEqual(self.keeper.bring_back(frozen), "still failing to start after a power cycle")

    def test_a_failed_check_never_raises(self):
        box = mock.Mock(connect=mock.Mock(return_value=False))
        printed = self.check(box, 600)
        self.assertEqual(len(printed), 1)  # not at each try
        self.assertIn("check stopped", printed[0])
        self.assertEqual(self.keeper.resets_requested, 0)

    def test_the_port_of_the_right_box_is_used(self):
        rows = "\n".join(
            f"=;eth0;IPv4;adb-{host};{box_shell.ADB_SERVICE};local;Android.local;{host};{port};" + '"v=1"'
            for host, port in (("192.0.2.1", 1111), ("192.0.2.2", 2222))
        )
        with mock.patch.object(
            box_shell, "run", side_effect=[rows, "", "connected to 192.0.2.2:2222", "ready\n"]
        ) as run:
            self.assertTrue(box_shell.BoxShell("192.0.2.2").connect())
        self.assertEqual(run.call_args_list[2].args[-2:], ("connect", "192.0.2.2:2222"))

    def test_no_connection_is_left_open_for_a_sleep_of_the_box(self):
        speaker, player, night = FakeBox(self.clock, back_at=0), FakeYouTube(0), NightRestartTest()
        self.check(speaker)
        with mock.patch.object(playback, "time"):
            playback.Player(player).play(playback.PlaybackRequest(video="abc"))
        night.setUp()
        self.addCleanup(night.doCleanups)
        night.turn_off(night_restart.MAX_TURN_OFFS)
        self.assertTrue(speaker.is_closed and player.is_closed)
        self.assertEqual(night.check().method_calls[-1], mock.call.close())

    def test_an_adb_server_stuck_on_a_dead_connection_is_replaced(self):
        box = box_shell.BoxShell("192.0.2.2")
        replies = ["", "already connected to 192.0.2.2:2222", "adb: device offline\n", ""]
        with (
            mock.patch.object(box_shell.BoxShell, "find_serial", return_value="192.0.2.2:2222"),
            mock.patch.object(box_shell, "run", side_effect=replies) as run,
        ):
            self.assertFalse(box.connect())
        self.assertEqual(run.call_args.args[-1], "kill-server")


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

    def test_the_keeper_watches_from_the_power_on(self):
        self.bridge.follow_power(True)
        self.assertEqual(self.bridge.threading.Thread.call_args.kwargs["target"], self.bridge.soundbar_keeper.check)


class NightRestartTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.restarter = night_restart.NightRestarter(self.folder, 4, BOX_MAC, lambda: "192.0.2.2")
        self.time = 0.0
        self.cec = "1"

    def check(
        self,
        *,
        day: int = 1,
        hour: int = 4,
        power: str = "mWakefulness=Asleep",
        uptimes=(900.0, 12.0),
        is_cec_stuck: bool = False,
    ) -> mock.Mock:
        """One check against a box that gives these uptimes in turn; return its shell."""
        readings = iter(uptimes)

        def shell(command: str) -> str:
            if command == night_restart.RESTART:
                raise box_shell.ADB_ERRORS[1]("the connection died")
            if "cec_setting" in command:
                self.cec = command[-1] if " set " in command and not is_cec_stuck else self.cec
                return f"hdmi_cec_enabled = {self.cec}\n"
            return power if command == "dumpsys power" else f"{next(readings, uptimes[-1])} 0.0"

        def sleep(seconds: float) -> None:
            self.time += seconds

        clock = mock.Mock(monotonic=lambda: self.time, sleep=sleep)
        box = mock.Mock(shell=mock.Mock(side_effect=shell))
        with (
            mock.patch.object(night_restart, "BoxShell", return_value=box),
            mock.patch.object(box_shell, "wait_for_adb"),
            mock.patch.object(night_restart, "kept_awake", mock.MagicMock()),
            mock.patch.object(night_restart, "time", clock),
        ):
            self.restarter.check(datetime(2026, 1, day, hour, 30))
        return box

    def is_restarted(self, box: mock.Mock) -> bool:
        return mock.call(night_restart.RESTART) in box.shell.call_args_list

    def turn_off(self, times: int) -> None:
        for _ in range(times):
            self.restarter.count_turn_off()

    def test_a_box_is_restarted_before_its_own_limit(self):
        self.turn_off(night_restart.MAX_TURN_OFFS - 1)
        self.assertFalse(self.is_restarted(self.check()))
        self.turn_off(1)
        self.assertTrue(self.is_restarted(self.check()))
        self.assertEqual(self.restarter.count(), 0)
        self.assertLess(night_restart.MAX_TURN_OFFS, 30)

    def test_only_at_night(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        for hour, expected in ((3, False), (12, False), (22, False), (11, True)):
            self.assertEqual(self.is_restarted(self.check(hour=hour)), expected, hour)

    def test_a_box_that_is_on_is_left_alone_until_it_is_turned_off(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        for hour in (4, 5):
            self.assertFalse(self.is_restarted(self.check(hour=hour, power="mWakefulness=Awake")))
        self.assertTrue(self.is_restarted(self.check(hour=8)))

    def test_a_box_that_refuses_is_tried_once_a_night(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        self.assertFalse(self.is_restarted(self.check(power="adb: device offline")))
        self.assertFalse(self.is_restarted(self.check(hour=5)))
        self.assertTrue(self.is_restarted(self.check(day=2)))

    def test_the_count_is_kept_when_the_restart_is_not_seen(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        self.check(uptimes=(900.0, 960.0))
        self.assertEqual(self.restarter.count(), night_restart.MAX_TURN_OFFS)

    def commands(self, box: mock.Mock) -> list[str]:
        """What the box was told to do, without the readings."""
        sent = [call.args[0] for call in box.shell.call_args_list]
        return [c for c in sent if c in (night_restart.RESTART, night_restart.SLEEP) or "cec_setting set" in c]

    def test_the_tv_stays_off_and_the_box_is_turned_off_last(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        cec_off, restart, cec_on, sleep = self.commands(self.check())
        self.assertEqual((cec_off[-1], restart, cec_on[-1], sleep), ("0", "reboot", "1", night_restart.SLEEP))
        self.assertEqual(self.commands(self.check(day=2)), [])

    def test_cec_comes_back_after_a_restart_that_was_not_seen(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        self.check(uptimes=(900.0, 960.0))
        self.assertEqual(self.cec, "0")
        self.restarter = night_restart.NightRestarter(self.folder, 4, BOX_MAC, lambda: "192.0.2.2")
        self.check(hour=12, is_cec_stuck=True)
        self.assertEqual(self.cec, "0")
        box = self.check(hour=12, power="mWakefulness=Awake")
        self.assertEqual(self.cec, "1")
        self.assertNotIn(night_restart.SLEEP, self.commands(box))
        self.assertEqual(self.commands(self.check(hour=13)), [])

    def test_no_restart_that_would_light_the_tv(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        self.cec = "error: closed"
        self.assertFalse(self.is_restarted(self.check()))
        self.cec = "1"
        self.assertFalse(self.is_restarted(self.check(day=2, is_cec_stuck=True)))

    def test_an_unreadable_box_is_not_taken_for_one_that_is_on(self):
        self.turn_off(night_restart.MAX_TURN_OFFS)
        with mock.patch("builtins.print") as printed:
            self.assertFalse(self.is_restarted(self.check(power="adb: device offline")))
        self.assertIn("no power state", str(printed.call_args))

    def test_a_box_without_cec_is_left_without(self):
        self.cec = "0"
        self.turn_off(night_restart.MAX_TURN_OFFS)
        self.assertEqual(self.commands(self.check()), [night_restart.RESTART, night_restart.SLEEP])

    def test_the_count_survives_the_bridge_and_a_damaged_file(self):
        self.turn_off(3)
        again = night_restart.NightRestarter(self.folder, 4, None, lambda: None)
        self.assertEqual(again.count(), 3)
        again.count_file.write_text("", encoding="ascii")
        self.assertEqual(again.count(), 0)

    def test_the_bridge_counts_each_time_off_once(self):
        bridge = load("chromecast-bridge.py", "Box", BOX_MAC, "", "4")
        self.addCleanup(bridge.loop.close)
        bridge.night_restarter = self.restarter
        for is_on in (False, True, True, False, False, True, False):
            bridge.follow_power(is_on)
        self.assertEqual(self.restarter.count(), 2)

    def test_the_soundbar_is_left_alone_during_a_restart(self):
        bridge = load("chromecast-bridge.py", "Box", BOX_MAC, SOUNDBAR, "4")
        self.addCleanup(bridge.loop.close)
        bridge.night_restarter, bridge.remote = self.restarter, mock.Mock()
        with mock.patch.object(bridge.threading, "Thread") as thread:
            for is_working in (True, False):
                self.restarter.is_working = is_working
                bridge.follow_power(True)
                self.assertEqual(thread.called, not is_working)
                bridge.follow_power(False)

    def test_without_an_hour_nothing_is_restarted(self):
        bridge = load("chromecast-bridge.py", "Box", BOX_MAC, SOUNDBAR)
        self.addCleanup(bridge.loop.close)
        self.assertIsNone(bridge.night_restarter)


def node(*children: str, text: str = "", focused: bool = False) -> str:
    return f'<node text="{text}" focused="{str(focused).lower()}">{"".join(children)}</node>'


def window(*nodes: str) -> str:
    return f"<?xml version='1.0'?><hierarchy>{''.join(nodes)}</hierarchy>"


class FakeTiviMate:
    """TiviMate as seen on the box: full screen > guide > groups > side menu, and a remembered group."""

    def __init__(self, view: str, favourites: tuple[str, ...] = ("NEWS 24 FHD", "SPORT 1"), playing: str = "MOVIES"):
        self.first_view = self.view = view
        self.groups = {"Favoris": favourites, "OTHER": ("SPORT 1", "MOVIES", "NEWS 24 SD")}
        self.group, self.row, self.playing = "OTHER", 0, playing
        self.starts = 0

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        self.is_closed = True

    def shell(self, command: str) -> str:
        if command.startswith("am start"):
            self.starts += 1
            self.view = self.first_view if self.starts == 1 else "full"
            return "Starting: Intent {}"
        if command.startswith("uiautomator"):
            return self.dump()
        for part in command.split("; "):
            if part.startswith("input keyevent "):
                self.press(part.removeprefix("input keyevent "))
        return ""

    def press(self, key: str) -> None:
        channels = self.groups[self.group]
        match self.view, key:
            case (("full" | "guide" | "groups"), "BACK"):
                self.view = {"full": "guide", "guide": "groups", "groups": "menu"}[self.view]
            case "groups", "MOVE_HOME":
                self.group, self.row = "Favoris", 0
            case "groups", "DPAD_RIGHT":
                self.view = "guide"
            case "guide", "DPAD_CENTER":
                self.view = "full" if self.playing == channels[self.row] else "guide"
                self.playing = channels[self.row]
            case "full", "DPAD_CENTER":
                self.view = "panel"  # over the picture, until "back"
            case "guide", digit if digit.isdigit():
                self.row = int(digit) - 1

    def dump(self) -> str:
        if self.view == "full":
            return window(node(focused=True))
        if self.view == "menu":
            return window(node(node(text="TV"), focused=True))
        channels = enumerate(self.groups[self.group])
        rows = [
            node(node(text=str(i + 1)), node(text=name), focused=self.view == "guide" and i == self.row)
            for i, name in channels
        ]
        return window(node(node(text=self.group), node(text="31"), focused=self.view == "groups"), *rows)


class FakeYouTube:
    """A box whose home screen comes back over the first launches."""

    def __init__(self, home_returns: int, has_music: bool = True):
        self.home_returns, self.launches = home_returns, []
        self.has_music = has_music
        self.on_launch = lambda: None

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        self.is_closed = True

    def shell(self, command: str) -> str:
        if command.startswith("am start"):
            self.launches.append(command)
            self.on_launch()
            if "tvmusic" in command and not self.has_music:
                return "Error: Activity not started"
            return "Starting: Intent {}"
        if command == playback.READ_FOREGROUND:
            return "tv.launcherx" if len(self.launches) <= self.home_returns else playback.YOUTUBE_PACKAGE
        return ""


class PlaybackTest(unittest.TestCase):
    def play(self, box: object, **request: str) -> str:
        with mock.patch.object(playback, "time"), mock.patch("builtins.print") as printed:
            playback.Player(box).play(playback.PlaybackRequest(**request))
        return printed.call_args.args[0]

    def test_the_channel_plays_full_screen_from_any_first_screen(self):
        for view in ("full", "guide", "groups", "menu"):
            for playing in ("MOVIES", "NEWS 24 FHD"):
                with self.subTest(view=view, playing=playing):
                    box = FakeTiviMate(view, playing=playing)
                    self.assertIn("started", self.play(box, channel="news 24"))
                    self.assertEqual((box.view, box.playing), ("full", "NEWS 24 FHD"))

    def test_the_channel_is_found_by_name_after_the_favourites_were_reordered(self):
        box = FakeTiviMate("full", favourites=("SPORT 1", "MOVIES", "NEWS 24 FHD"))
        self.play(box, channel="NEWS 24")
        self.assertEqual((box.view, box.playing), ("full", "NEWS 24 FHD"))

    def test_a_missing_channel_is_reported_and_nothing_else_plays(self):
        box = FakeTiviMate("full", favourites=("SPORT 1",))
        self.assertIn("failed: channel not found", self.play(box, channel="NEWS 24"))
        self.assertEqual(box.playing, "MOVIES")

    def test_a_video_opens_in_youtube(self):
        box = FakeYouTube(home_returns=0)
        self.assertIn("started", self.play(box, video="abcdefghijk"))
        (launch,) = box.launches
        self.assertIn("watch?v=abcdefghijk' com.google.android.youtube.tv", launch)
        self.assertNotIn("-S", launch)  # closing YouTube brings the home screen back over it

    def test_a_video_covered_by_the_home_screen_is_opened_again(self):
        box = FakeYouTube(home_returns=1)
        self.assertIn("started", self.play(box, video="abcdefghijk"))
        self.assertEqual(len(box.launches), 2)
        self.assertIn("failed", self.play(FakeYouTube(home_returns=99), video="abcdefghijk"))

    def timed(self, box: FakeYouTube) -> list[float]:
        """Play a video 20 s from now; the times of the launches."""
        now, launched_at = [100.0], []
        fake_time = mock.Mock(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
        box.on_launch = lambda: launched_at.append(now[0])
        with mock.patch.object(playback, "time", fake_time), mock.patch("builtins.print"):
            playback.Player(box).play(playback.PlaybackRequest.from_body({"video": "abcdefghijk", "delai": 20}))
        return launched_at

    def test_a_timed_video_waits_with_youtube_open(self):
        for home_returns in (1, 2):  # YouTube Music counts as the first launch
            box = FakeYouTube(home_returns=home_returns)
            self.assertEqual(self.timed(box)[-1], 120)
            kinds = ["music" if "tvmusic" in line else "VIEW" in line for line in box.launches]
            self.assertEqual(kinds, ["music", *[False] * home_returns, True])

    def test_a_box_without_youtube_music_still_plays_on_time(self):
        box = FakeYouTube(home_returns=0, has_music=False)
        self.assertEqual(self.timed(box)[-1], 120)

    def test_a_refused_video_is_reported(self):
        box = mock.Mock(shell=mock.Mock(return_value="Error: Activity not started"))
        self.assertIn("failed: app not started", self.play(box, video="abcdefghijk"))

    def test_only_valid_requests_are_accepted(self):
        read = playback.PlaybackRequest.from_body
        self.assertEqual(read({"video": "abc-ef_hijk"}).video, "abc-ef_hijk")
        self.assertEqual(read({"chaine": " NEWS 24 "}).channel, "NEWS 24")
        both = {"video": "abcdefghijk", "chaine": "NEWS"}
        for delay in (-1, 61, True, "5"):
            self.assertIsNone(read({"video": "abcdefghijk", "delai": delay}), delay)
        self.assertIsNone(read({"chaine": "NEWS", "delai": 5}))
        for body in (
            {},
            [],
            both,
            {"video": "abcdefghijk'; reboot"},
            {"video": 5},
            {"chaine": " "},
            {"chaine": "x" * 61},
        ):
            self.assertIsNone(read(body), body)


class PlaybackTriggerTest(unittest.TestCase):
    def setUp(self):
        self.bridge = load("chromecast-bridge.py", "Box", BOX_MAC)
        self.addCleanup(self.bridge.loop.close)
        self.bridge.remote = mock.Mock(is_on=True, host="192.0.2.2")

    def connected(self, is_on: bool) -> None:
        self.bridge.remote.is_on = is_on
        self.bridge.state.update(status=self.bridge.STATUS_OK, reachable=True)

    def test_a_box_that_is_on_is_left_as_it_is_and_a_dimmed_one_is_woken(self):
        for is_on, keys in ((True, []), (False, [mock.call("WAKEUP")])):
            self.connected(is_on)
            self.bridge.loop.run_until_complete(self.bridge.turn_on())
            self.assertEqual(self.bridge.remote.send_key_command.call_args_list, keys)

    def test_a_sleeping_box_is_woken_first(self):
        async def wake():
            self.connected(True)

        with mock.patch.object(self.bridge, "wake_and_power_on", wake):
            self.bridge.loop.run_until_complete(self.bridge.turn_on())
        self.assertTrue(self.bridge.is_connected())

    def test_a_box_that_stays_silent_is_an_error(self):
        async def wake():
            pass

        with (
            mock.patch.object(self.bridge, "wake_and_power_on", wake),
            self.assertRaises(self.bridge.BoxUnreachableError),
        ):
            self.bridge.loop.run_until_complete(self.bridge.turn_on())

    def test_one_launch_at_a_time(self):
        handler = mock.Mock(reply=lambda body, status=200: (body, status))
        self.bridge.threading = mock.Mock()
        thread = self.bridge.threading.Thread.return_value
        post = self.bridge.Handler.post_playback
        self.assertEqual(post(handler, {"chaine": "NEWS"}), ({"ok": True}, 200))
        thread.is_alive.return_value = True
        self.assertEqual(post(handler, {"chaine": "NEWS"}), ({"ok": False}, 200))
        self.assertEqual(post(handler, {"video": "x"}), ({"ok": False}, 400))
        thread.start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
