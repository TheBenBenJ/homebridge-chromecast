"""Restart the box by night, before it shuts itself down.

Seen on a Xiaomi box (MiTV-AFMU0, Android 14): its firmware counts how many times it was turned off since it started
and, the 30th time, shuts down instead of sleeping. Nothing on the network turns it on again then, only its own remote.
A restart sets that count back to zero.

The box tells its count to nobody, so the bridge keeps its own, in a file: the bridge is restarted more often than the
box. Too high a count (the box restarted meanwhile) only brings the next restart forward.
"""

import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from box_shell import ADB_ERRORS, POLL_SECONDS, BoxShell, BoxUnreachableError, wait_for_adb
from wake_on_lan import kept_awake

ADB_SOCKET = Path.home() / ".homebridge/chromecast/adb-restart.sock"  # one adb server per user of the box
MAX_TURN_OFFS = 20  # the 30th shuts the box down; the margin is for the ones the bridge did not see
WINDOW_HOURS = 3
CHECK_SECONDS = 1200
START_SECONDS = 180  # the box is back in about a minute
RESTART = "reboot quiescent"  # starts with the screen off, so that the TV stays off
SCREEN_OFF = "mWakefulness=Asleep"


def read_uptime(box: BoxShell) -> float:
    try:
        return float(box.shell("cat /proc/uptime").split()[0])
    except (ValueError, IndexError) as error:
        raise BoxUnreachableError("no answer over adb") from error


@dataclass(slots=True)
class NightRestarter:
    """Counts the times the box is turned off, and restarts it from `hour` on once there were too many."""

    count_file: Path
    hour: int
    mac: str | None
    find_host: Callable[[], str | None]
    last_try: date | None = None

    def count(self) -> int:
        try:
            return int(self.count_file.read_text(encoding="ascii"))
        except OSError, ValueError:  # never written, or cut short
            return 0

    def count_turn_off(self) -> None:
        self.count_file.write_text(str(self.count() + 1), encoding="ascii")

    def is_due(self, now: datetime) -> bool:
        """One try a night: a box that refuses is not woken up every 20 minutes."""
        is_night = self.hour <= now.hour < self.hour + WINDOW_HOURS
        return is_night and self.last_try != now.date() and self.count() >= MAX_TURN_OFFS

    def watch(self) -> None:
        """Runs forever, in a thread of its own."""
        while True:
            time.sleep(CHECK_SECONDS)
            self.check(datetime.now())

    def check(self, now: datetime) -> None:
        """Never raises: the next night must come."""
        if not self.is_due(now):
            return
        self.last_try = now.date()
        try:
            outcome = self.restart()
        except (BoxUnreachableError, *ADB_ERRORS) as error:
            outcome = f"not done: {error}"
        print("night restart:", outcome, flush=True)

    def restart(self) -> str:
        with kept_awake(self.mac):
            host = self.find_host()
            if not host:
                raise BoxUnreachableError("the box does not answer")
            box = BoxShell(host, ADB_SOCKET)
            wait_for_adb(box)
            if SCREEN_OFF not in box.shell("dumpsys power"):
                return "not done: the box is on"
            uptime = read_uptime(box)
            with suppress(*ADB_ERRORS):  # the connection dies with the box
                box.shell(RESTART)
            self.wait_for_start(box, uptime)
        turn_offs = self.count()
        self.count_file.write_text("0", encoding="ascii")
        return f"done, after {turn_offs} times off"

    def wait_for_start(self, box: BoxShell, uptime_before: float) -> None:
        """Only a box seen after its restart had its count set back."""
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
            try:
                if box.connect() and read_uptime(box) < uptime_before:
                    return
            except (BoxUnreachableError, *ADB_ERRORS):
                continue  # still starting
        raise BoxUnreachableError("the box did not come back over adb")
