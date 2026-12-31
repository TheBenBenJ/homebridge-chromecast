"""adb shell of the box, for what the Android TV Remote protocol cannot do: Bluetooth, app launches, screen reading.

It needs wireless debugging on the box, paired once with the account that runs the bridge. The adb server listens on a
private socket: on a TCP port, any local account would get a shell on the box.
"""

import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

ADB_SOCKET = Path.home() / ".homebridge/chromecast/adb.sock"
ADB_SERVICE = "_adb-tls-connect._tcp"
COMMAND_TIMEOUT_SECONDS = 15
# Fields of a resolved `avahi-browse -p` row: "=", interface, protocol, name, type, domain, host, address, port.
AVAHI_ADDRESS_FIELD, AVAHI_PORT_FIELD = 7, 8

ADB_WAIT_SECONDS = 20  # wireless debugging comes back a few seconds after the network does
POLL_SECONDS = 2

ADB_ERRORS = (OSError, subprocess.SubprocessError)


class BoxUnreachableError(Exception):
    """The box does not answer over adb: asleep again, wireless debugging off, or pairing lost."""


def run(*command: str) -> str:
    """Output of a command, its errors included: adb reports most failures on its output, with exit code 0."""
    done = subprocess.run(command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False)
    return done.stdout + done.stderr


@dataclass(slots=True)
class BoxShell:
    """adb shell of the box, connected again for each check: the box drops the connection when it sleeps."""

    host: str
    socket: Path = ADB_SOCKET  # one adb server per user of the box: connecting drops the server's previous connection
    serial: str = ""

    def adb(self, *arguments: str) -> str:
        return run("adb", "-L", f"localfilesystem:{self.socket}", *arguments)

    def find_serial(self) -> str | None:
        """Address and current port of wireless debugging, which Android changes at each start."""
        for row in run("avahi-browse", "-rtp", ADB_SERVICE).splitlines():
            fields = row.split(";")
            if fields[0] == "=" and len(fields) > AVAHI_PORT_FIELD and fields[AVAHI_ADDRESS_FIELD] == self.host:
                return f"{self.host}:{fields[AVAHI_PORT_FIELD]}"
        return None

    def connect(self) -> bool:
        """True once a command goes through, whatever adb says of the connection (see `connected`)."""
        serial = self.find_serial()
        if not serial:
            return False
        self.adb("disconnect", serial)  # adb keeps a dead connection as "device" after a sleep
        self.serial = serial
        if "connected to" not in self.adb("connect", serial):
            return False
        is_ready = self.shell("echo ready").strip().endswith("ready")
        if not is_ready:
            with suppress(subprocess.TimeoutExpired):  # a stuck server stops, but late
                self.adb("kill-server")
        return is_ready

    def close(self) -> None:
        with suppress(*ADB_ERRORS):
            self.adb("disconnect", self.serial)

    def shell(self, command: str) -> str:
        return self.adb("-s", self.serial, "shell", command)


def wait_for_adb(box: BoxShell) -> None:
    deadline = time.monotonic() + ADB_WAIT_SECONDS
    while not box.connect():
        if time.monotonic() >= deadline:
            raise BoxUnreachableError("adb refused (wireless debugging off, or pairing lost)")
        time.sleep(POLL_SECONDS)


@contextmanager
def connected(box: BoxShell) -> Iterator[None]:
    """Hold the adb connection for a `with` block, and close it before the box sleeps.

    Left open during a sleep, it stays "already connected" to a device offline, and no new one can be made.
    """
    wait_for_adb(box)
    try:
        yield
    finally:
        box.close()
