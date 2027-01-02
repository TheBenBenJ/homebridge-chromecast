"""Bring a Bluetooth soundbar back when the box turns on without it.

Seen on a Xiaomi box: some wake-ups never try to reach the soundbar, and the soundbar sometimes stops answering until
its power is cut. So, at each power on: let the box connect by itself, then restart its Bluetooth (Android calls its
last audio device back when Bluetooth starts), then ask for a power cycle of the soundbar, up to MAX_RESETS times. Then
watch it until the box turns off, over the same adb connection: Android shows a message on the TV at each new one.

The Android TV Remote protocol says nothing about Bluetooth, hence adb (box_shell.py).
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from box_shell import ADB_ERRORS, POLL_SECONDS, BoxShell, BoxUnreachableError, connected
from soundbar_pairing import PAIR_POLL_SECONDS, confirm_pairing_dialog, pair_soundbar

SELF_CONNECT_SECONDS = 10  # the box's own attempt, when it makes one
RECONNECT_SECONDS = 15  # Android gives up on a silent device after about 11 s
POWER_CYCLE_SECONDS = 35  # request seen by the plugin (10 s at most), 10 s without power, start of the soundbar
MAX_RESETS = 5  # no cooldown: retry right away, then stop until recovery or the next power on
WATCH_SECONDS = 15
DROP_GRACE_SECONDS = 20  # a soundbar whose power was cut comes back by itself once it has started
RETRY_SECONDS = 30  # before another adb connection, when one failed
START_FAILURE_WINDOW_SECONDS = 45
CLOCK_SKEW_SECONDS = 5  # logcat timestamps can fall just after `date` ran
MIN_START_FAILURES = 2  # one glitch is ignored; a frozen soundbar fails every 15 s
RETRY_OUTCOMES = frozenset(
    {
        "still silent after a power cycle",
        "still failing to start after a power cycle",
        "not paired: soundbar not found after a power cycle",
        "paired, waiting to connect",
    }
)

BONDED_DEVICE = re.compile(r"^\s+(?P<address>(?:[0-9A-F]{2}:){5}[0-9A-F]{2}) \[[^]]*\] (?P<name>.+?)\s*$", re.M)
# dumpsys hides the start of the addresses here: XX:XX:XX:XX:44:AD.
AUDIO_LINK = re.compile(
    r"=== A2dpStateMachine for (?P<address>\S+)(?: \(Active\))? ===.*?mConnectionState: (?P<state>\w+)", re.S | re.I
)
# A frozen soundbar keeps the link open yet rejects AVDTP START with "status = 1" every 15 s.
START_FAILURE = re.compile(
    r"^(?P<stamp>\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ .*?"
    r"peer \S*(?P<suffix>[0-9a-f]{2}:[0-9a-f]{2}) A2DP start request failed",
    re.M | re.I,
)
START_FAILURE_CMD = "date '+%Y-%m-%d %H:%M:%S'; logcat -d -s droid.bluetooth:E"
VISIBLE_ADDRESS_CHARS = 5

BLUETOOTH_RESTART = (
    "cmd bluetooth_manager disable && cmd bluetooth_manager wait-for-state:STATE_OFF; "
    "sleep 1; cmd bluetooth_manager enable && cmd bluetooth_manager wait-for-state:STATE_ON"
)


@dataclass(slots=True, frozen=True)
class AudioLinks:
    """Bluetooth audio of the box, as read from `dumpsys bluetooth_manager`."""

    is_bonded: bool  # the soundbar is among the paired devices
    is_connected: bool  # the soundbar is connected
    is_other_connected: bool  # another audio device is, headphones for example


def parse_bonded_suffixes(dump: str, soundbar_name: str) -> set[str]:
    return {
        device["address"][-VISIBLE_ADDRESS_CHARS:]
        for device in BONDED_DEVICE.finditer(dump)
        if device["name"].startswith(soundbar_name)
    }


def parse_audio_links(dump: str, soundbar_name: str) -> AudioLinks:
    """Read the state of the soundbar, whose Bluetooth name starts with `soundbar_name`."""
    suffixes = parse_bonded_suffixes(dump, soundbar_name)
    connected = {
        link["address"][-VISIBLE_ADDRESS_CHARS:]
        for link in AUDIO_LINK.finditer(dump)
        if link["state"].upper() == "CONNECTED"
    }
    return AudioLinks(bool(suffixes), bool(suffixes & connected), bool(connected - suffixes))


def parse_box_time(text: str) -> datetime | None:
    first = text.splitlines()[0].strip() if text.strip() else ""
    try:
        return datetime.strptime(first, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_log_time(stamp: str, box_now: datetime) -> datetime:
    """Attach the box's year to a logcat `MM-DD HH:MM:SS` timestamp, including across a year boundary."""
    month, day = int(stamp[:2]), int(stamp[3:5])
    hour, minute, second = int(stamp[6:8]), int(stamp[9:11]), int(stamp[12:14])
    year = box_now.year - 1 if month == 12 and box_now.month == 1 else box_now.year
    return datetime(year, month, day, hour, minute, second)


def parse_start_failures(output: str, suffixes: set[str], after: datetime | None = None) -> list[datetime]:
    """Recent `A2DP start request failed` timestamps for `suffixes`, strictly newer than `after`."""
    box_now = parse_box_time(output)
    if box_now is None or not suffixes:
        return []
    wanted = {suffix.lower() for suffix in suffixes}
    cutoff = box_now - timedelta(seconds=START_FAILURE_WINDOW_SECONDS)
    ceiling = box_now + timedelta(seconds=CLOCK_SKEW_SECONDS)
    found = [
        stamp
        for match in START_FAILURE.finditer(output)
        if match["suffix"].lower() in wanted
        and cutoff <= (stamp := parse_log_time(match["stamp"], box_now)) <= ceiling
        and (after is None or stamp > after)
    ]
    return sorted(found)


@dataclass(slots=True)
class SoundbarBox(BoxShell):
    """The box, seen from its Bluetooth audio."""

    soundbar_suffixes: set[str] = field(default_factory=set)

    def audio_links(self, soundbar_name: str) -> AudioLinks:
        dump = self.shell("dumpsys bluetooth_manager")
        if "Bluetooth Status" not in dump:
            raise BoxUnreachableError("no Bluetooth state over adb")
        self.soundbar_suffixes = parse_bonded_suffixes(dump, soundbar_name)
        return parse_audio_links(dump, soundbar_name)

    def recent_start_failures(self, after: datetime | None = None) -> list[datetime]:
        if not self.soundbar_suffixes:
            return []
        return parse_start_failures(self.shell(START_FAILURE_CMD), self.soundbar_suffixes, after)

    def now(self) -> datetime | None:
        return parse_box_time(self.shell("date '+%Y-%m-%d %H:%M:%S'"))

    def restart_bluetooth(self) -> None:
        self.shell(BLUETOOTH_RESTART)


@dataclass(slots=True)
class SoundbarKeeper:
    """Decides, at each power on of the box, how far to go to get the soundbar back."""

    soundbar_name: str
    is_box_on: Callable[[], bool]
    resets_requested: int = 0  # read by the plugin through GET /etat, which power cycles the soundbar when it grows
    resets_in_a_row: int = 0
    failures_after: datetime | None = field(default=None)

    def has_resets_left(self) -> bool:
        return self.resets_in_a_row < MAX_RESETS

    def request_reset(self, message: str) -> None:
        self.resets_in_a_row += 1
        self.resets_requested += 1
        print(message, flush=True)

    def check(self, box: SoundbarBox) -> None:
        """Bring the soundbar back at power on, then watch it until the box turns off.

        Never raises: the bridge must survive a failed check.
        """
        self.resets_in_a_row = 0
        last_error = ""
        while True:
            try:
                with connected(box):
                    self.watch(box)
            except (BoxUnreachableError, *ADB_ERRORS) as error:
                if str(error) != last_error:  # once, not every RETRY_SECONDS
                    print("soundbar:", f"check stopped: {error}", flush=True)
                last_error = str(error)
            if not self.wait_while_on(RETRY_SECONDS):
                return

    def watch(self, box: SoundbarBox) -> None:
        self.bring_back_for_good(box)
        while self.wait_while_on(WATCH_SECONDS):
            links = box.audio_links(self.soundbar_name)
            if links.is_other_connected or (links.is_connected and not self.is_frozen(box)):
                self.resets_in_a_row = 0
                continue
            if not self.has_resets_left():
                continue
            print("soundbar: lost while the box is on", flush=True)
            if not links.is_connected and self.wait_for_audio(box, DROP_GRACE_SECONDS):
                print("soundbar: connected again by itself", flush=True)
                continue
            self.bring_back_for_good(box)

    def wait_while_on(self, seconds: float) -> bool:
        """False as soon as the box is off: its adb connection must be closed before it sleeps, 10 s later."""
        deadline = time.monotonic() + seconds
        while self.is_box_on():
            if time.monotonic() >= deadline:
                return True
            time.sleep(1)
        return False

    def is_frozen(self, box: SoundbarBox) -> bool:
        return len(box.recent_start_failures(self.failures_after)) >= MIN_START_FAILURES

    def bring_back_for_good(self, box: SoundbarBox) -> None:
        """Try again after each failed power cycle, up to MAX_RESETS while the box stays on."""
        while True:
            outcome = self.bring_back(box)
            print("soundbar:", outcome, flush=True)
            if outcome not in RETRY_OUTCOMES or not self.is_box_on():
                return
            if not self.has_resets_left():
                print(f"soundbar: gave up after {MAX_RESETS} power cycles, until it connects by itself", flush=True)
                return

    def pair_and_connect(self, box: SoundbarBox) -> str:
        """Scan and pair an unbonded soundbar, power cycling it once if it is not yet discoverable."""
        if not self.is_box_on():
            return "box turned off meanwhile"
        if not self.has_resets_left():
            return f"not paired, gave up after {MAX_RESETS} power cycles"

        def is_bonded() -> bool:
            return box.audio_links(self.soundbar_name).is_bonded

        was_reset = False
        paired = pair_soundbar(box, self.soundbar_name, self.is_box_on, is_bonded)
        if not paired:
            if not self.is_box_on():
                return "box turned off meanwhile"
            self.request_reset("soundbar: not paired and not found, power cycle requested")
            time.sleep(POWER_CYCLE_SECONDS)
            if not self.is_box_on():
                return "box turned off meanwhile"
            was_reset = True
            paired = pair_soundbar(box, self.soundbar_name, self.is_box_on, is_bonded)
        if not paired:
            return "not paired: soundbar not found after a power cycle"
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            self.resets_in_a_row = 0
            return "paired and connected after a power cycle" if was_reset else "paired and connected"
        return "paired, waiting to connect"

    def reset_frozen(self, box: SoundbarBox, latest_failure: datetime) -> str:
        """Power cycle a soundbar that stays connected yet keeps rejecting A2DP starts."""
        if not self.is_box_on():
            return "box turned off meanwhile"
        if not self.has_resets_left():
            return f"failing to start, gave up after {MAX_RESETS} power cycles"
        self.failures_after = latest_failure
        self.request_reset("soundbar: connected but A2DP start failed, power cycle requested")
        time.sleep(POWER_CYCLE_SECONDS)  # wait until the plug actually cut and restarted the soundbar
        self.failures_after = box.now() or latest_failure
        if not self.is_box_on():
            return "box turned off meanwhile"
        box.restart_bluetooth()
        if not self.wait_for_audio(box, RECONNECT_SECONDS):
            return "still silent after a power cycle"
        if self.is_frozen(box):
            return "still failing to start after a power cycle"
        self.resets_in_a_row = 0
        return "connected after a power cycle"

    def power_cycle_silent(self, box: SoundbarBox) -> str:
        """Power cycle a bonded soundbar that stayed silent after a Bluetooth restart."""
        if not self.is_box_on():
            return "box turned off meanwhile"
        if not self.has_resets_left():
            return f"silent, gave up after {MAX_RESETS} power cycles"
        self.request_reset("soundbar: silent, power cycle requested")
        if self.wait_for_audio(box, POWER_CYCLE_SECONDS):
            self.resets_in_a_row = 0
            return "connected after a power cycle"
        if not self.is_box_on():
            return "box turned off meanwhile"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            self.resets_in_a_row = 0
            return "connected after a power cycle and a Bluetooth restart"
        return "still silent after a power cycle"

    def bring_back(self, box: SoundbarBox) -> str:
        current = box.audio_links(self.soundbar_name)
        if current.is_other_connected:
            return "connected"
        if not current.is_bonded:
            return self.pair_and_connect(box)
        if current.is_connected:
            failures = box.recent_start_failures(self.failures_after)
            if len(failures) >= MIN_START_FAILURES:
                return self.reset_frozen(box, failures[-1])
            self.resets_in_a_row = 0
            return "connected"
        if self.wait_for_audio(box, SELF_CONNECT_SECONDS):
            self.resets_in_a_row = 0
            return "connected"
        if not self.is_box_on():
            return "box turned off meanwhile"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            self.resets_in_a_row = 0
            return "connected after a Bluetooth restart"
        return self.power_cycle_silent(box)

    def wait_for_audio(self, box: SoundbarBox, seconds: float) -> bool:
        """True once the soundbar or another audio device connects; confirms pairing prompts for the soundbar."""
        deadline = time.monotonic() + seconds
        next_audio_check = 0.0
        while True:
            now = time.monotonic()
            if now >= next_audio_check:
                links = box.audio_links(self.soundbar_name)
                if links.is_connected or links.is_other_connected:
                    return True
                next_audio_check = now + POLL_SECONDS
            if now >= deadline:
                return False
            confirm_pairing_dialog(box, self.soundbar_name)
            time.sleep(PAIR_POLL_SECONDS)
