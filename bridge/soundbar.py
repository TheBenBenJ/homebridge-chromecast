"""Bring a Bluetooth soundbar back when the box turns on without it.

Seen on a Xiaomi box: some wake-ups never try to reach the soundbar, and the soundbar sometimes stops answering until
its power is cut. So, at each power on (and every 30 s while the box stays on): let the box connect by itself, then
restart its Bluetooth (Android calls its last audio device back when Bluetooth starts), then ask for a power cycle of
the soundbar, once.

The Android TV Remote protocol says nothing about Bluetooth, hence adb (box_shell.py).
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from box_shell import ADB_ERRORS, POLL_SECONDS, BoxShell, BoxUnreachableError, connected

SELF_CONNECT_SECONDS = 10  # the box's own attempt, when it makes one
RECONNECT_SECONDS = 15  # Android gives up on a silent device after about 11 s
POWER_CYCLE_SECONDS = 35  # request seen by the plugin (10 s at most), 10 s without power, start of the soundbar
RESET_COOLDOWN_SECONDS = 600  # a soundbar unplugged on purpose is not power cycled at every wake-up
RECHECK_SECONDS = 30  # catches a soundbar that drops after the box woke up

BONDED_DEVICE = re.compile(r"^\s+(?P<address>(?:[0-9A-F]{2}:){5}[0-9A-F]{2}) \[[^]]*\] (?P<name>.+?)\s*$", re.M)
# dumpsys hides the start of the addresses here: XX:XX:XX:XX:44:AD.
AUDIO_LINK = re.compile(
    r"=== A2dpStateMachine for (?P<address>\S+)(?: \(Active\))? ===.*?mConnectionState: (?P<state>\w+)", re.S | re.I
)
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


def parse_audio_links(dump: str, soundbar_name: str) -> AudioLinks:
    """Read the state of the soundbar, whose Bluetooth name starts with `soundbar_name`."""
    suffixes = {
        device["address"][-VISIBLE_ADDRESS_CHARS:]
        for device in BONDED_DEVICE.finditer(dump)
        if device["name"].startswith(soundbar_name)
    }
    connected = {
        link["address"][-VISIBLE_ADDRESS_CHARS:]
        for link in AUDIO_LINK.finditer(dump)
        if link["state"].upper() == "CONNECTED"
    }
    return AudioLinks(bool(suffixes), bool(suffixes & connected), bool(connected - suffixes))


@dataclass(slots=True)
class SoundbarBox(BoxShell):
    """The box, seen from its Bluetooth audio."""

    def audio_links(self, soundbar_name: str) -> AudioLinks:
        dump = self.shell("dumpsys bluetooth_manager")
        if "Bluetooth Status" not in dump:
            raise BoxUnreachableError("no Bluetooth state over adb")
        return parse_audio_links(dump, soundbar_name)

    def restart_bluetooth(self) -> None:
        self.shell(BLUETOOTH_RESTART)


@dataclass(slots=True)
class SoundbarKeeper:
    """Decides, at each power on of the box, how far to go to get the soundbar back."""

    soundbar_name: str
    is_box_on: Callable[[], bool]
    resets_requested: int = 0  # read by the plugin through GET /etat, which power cycles the soundbar when it grows
    last_reset: float | None = field(default=None)

    def is_in_cooldown(self) -> bool:
        return self.last_reset is not None and time.monotonic() - self.last_reset < RESET_COOLDOWN_SECONDS

    def check(self, box: SoundbarBox) -> None:
        """Run the whole sequence and print its outcome. Never raises: the bridge must survive a failed check."""
        try:
            with connected(box):
                outcome = self.bring_back(box)
        except (BoxUnreachableError, *ADB_ERRORS) as error:
            outcome = f"check stopped: {error}"
        print("soundbar:", outcome, flush=True)

    def recheck(self, box: SoundbarBox) -> None:
        """Watch for a drop while the box stays on; silent when all is well or after a recent power cycle."""
        if not self.is_box_on() or self.is_in_cooldown():
            return
        try:
            with connected(box):
                links = box.audio_links(self.soundbar_name)
                if not links.is_bonded or links.is_connected or links.is_other_connected:
                    return
                outcome = self.bring_back(box, links)
        except (BoxUnreachableError, *ADB_ERRORS):
            return
        print("soundbar:", outcome, flush=True)

    def bring_back(self, box: SoundbarBox, links: AudioLinks | None = None) -> str:
        current = box.audio_links(self.soundbar_name) if links is None else links
        if not current.is_bonded:
            return "not paired with the box, nothing to do"
        if current.is_connected or current.is_other_connected or self.wait_for_audio(box, SELF_CONNECT_SECONDS):
            return "connected"
        if not self.is_box_on():
            return "box turned off meanwhile"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            return "connected after a Bluetooth restart"
        if not self.is_box_on():
            return "box turned off meanwhile"
        if self.is_in_cooldown():
            return "silent, already power cycled recently"
        self.last_reset = time.monotonic()
        self.resets_requested += 1
        print("soundbar: silent, power cycle requested", flush=True)
        if self.wait_for_audio(box, POWER_CYCLE_SECONDS):
            return "connected after a power cycle"
        if not self.is_box_on():
            return "box turned off meanwhile"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            return "connected after a power cycle and a Bluetooth restart"
        return "still silent after a power cycle"

    def wait_for_audio(self, box: SoundbarBox, seconds: float) -> bool:
        """True as soon as the soundbar is connected, or another audio device: headphones are a choice to respect."""
        deadline = time.monotonic() + seconds
        while True:
            links = box.audio_links(self.soundbar_name)
            if links.is_connected or links.is_other_connected:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL_SECONDS)
