"""Bring a Bluetooth soundbar back when the box turns on without it.

Seen on a Xiaomi box: some wake-ups never try to reach the soundbar, and the soundbar sometimes stops answering until
its power is cut. So, at each power on: let the box connect by itself, then restart its Bluetooth (Android calls its
last audio device back when Bluetooth starts), then ask for a power cycle of the soundbar, once.

The Android TV Remote protocol says nothing about Bluetooth, hence adb (wireless debugging of the box, paired once).
The adb server listens on a private socket: on a TCP port, any local account would get a shell on the box.
"""

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

ADB_SOCKET = Path.home() / ".homebridge/chromecast/adb.sock"
ADB_SERVICE = "_adb-tls-connect._tcp"
COMMAND_TIMEOUT_SECONDS = 15
# Fields of a resolved `avahi-browse -p` row: "=", interface, protocol, name, type, domain, host, address, port.
AVAHI_ADDRESS_FIELD, AVAHI_PORT_FIELD = 7, 8

ADB_WAIT_SECONDS = 20  # wireless debugging comes back a few seconds after the network does
SELF_CONNECT_SECONDS = 10  # the box's own attempt, when it makes one
RECONNECT_SECONDS = 15  # Android gives up on a silent device after about 11 s
POWER_CYCLE_SECONDS = 35  # request seen by the plugin (10 s at most), 10 s without power, start of the soundbar
POLL_SECONDS = 2
RESET_COOLDOWN_SECONDS = 600  # a soundbar unplugged on purpose is not power cycled at every wake-up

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

ADB_ERRORS = (OSError, subprocess.SubprocessError)


class BoxUnreachableError(Exception):
    """The box does not answer over adb: asleep again, wireless debugging off, or pairing lost."""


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


def run(*command: str) -> str:
    """Output of a command, its errors included: adb reports most failures on its output, with exit code 0."""
    done = subprocess.run(command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False)
    return done.stdout + done.stderr


@dataclass(slots=True)
class BoxShell:
    """adb shell of the box, connected again for each check: the box drops the connection when it sleeps."""

    host: str
    serial: str = ""

    def adb(self, *arguments: str) -> str:
        return run("adb", "-L", f"localfilesystem:{ADB_SOCKET}", *arguments)

    def find_serial(self) -> str | None:
        """Address and current port of wireless debugging, which Android changes at each start."""
        for row in run("avahi-browse", "-rtp", ADB_SERVICE).splitlines():
            fields = row.split(";")
            if fields[0] == "=" and len(fields) > AVAHI_PORT_FIELD and fields[AVAHI_ADDRESS_FIELD] == self.host:
                return f"{self.host}:{fields[AVAHI_PORT_FIELD]}"
        return None

    def connect(self) -> bool:
        serial = self.find_serial()
        if not serial:
            return False
        self.adb("disconnect", serial)  # adb keeps a dead connection as "device" after a sleep
        self.serial = serial
        return "connected to" in self.adb("connect", serial)

    def shell(self, command: str) -> str:
        return self.adb("-s", self.serial, "shell", command)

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

    def check(self, box: BoxShell) -> None:
        """Run the whole sequence and print its outcome. Never raises: the bridge must survive a failed check."""
        try:
            outcome = self.bring_back(box)
        except (BoxUnreachableError, *ADB_ERRORS) as error:
            outcome = f"check stopped: {error}"
        print("soundbar:", outcome, flush=True)

    def bring_back(self, box: BoxShell) -> str:
        self.wait_for_adb(box)
        links = box.audio_links(self.soundbar_name)
        if not links.is_bonded:
            return "not paired with the box, nothing to do"
        if self.wait_for_audio(box, SELF_CONNECT_SECONDS):
            return "connected"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            return "connected after a Bluetooth restart"
        if not self.is_box_on():
            return "box turned off meanwhile"
        if self.last_reset is not None and time.monotonic() - self.last_reset < RESET_COOLDOWN_SECONDS:
            return "silent, already power cycled recently"
        self.last_reset = time.monotonic()
        self.resets_requested += 1
        print("soundbar: silent, power cycle requested", flush=True)
        if self.wait_for_audio(box, POWER_CYCLE_SECONDS):
            return "connected after a power cycle"
        box.restart_bluetooth()
        if self.wait_for_audio(box, RECONNECT_SECONDS):
            return "connected after a power cycle and a Bluetooth restart"
        return "still silent after a power cycle"

    def wait_for_adb(self, box: BoxShell) -> None:
        deadline = time.monotonic() + ADB_WAIT_SECONDS
        while not box.connect():
            if time.monotonic() >= deadline:
                raise BoxUnreachableError("adb refused (wireless debugging off, or pairing lost)")
            time.sleep(POLL_SECONDS)

    def wait_for_audio(self, box: BoxShell, seconds: float) -> bool:
        """True as soon as the soundbar is connected, or another audio device: headphones are a choice to respect."""
        deadline = time.monotonic() + seconds
        while True:
            links = box.audio_links(self.soundbar_name)
            if links.is_connected or links.is_other_connected:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL_SECONDS)
