"""Restart the box by night, before it shuts itself down.

Seen on a Xiaomi box (MiTV-AFMU0, Android 14): its firmware counts how many times it was turned off since it started
and, the 30th time, shuts down instead of sleeping. Nothing on the network turns it on again then, only its own remote.
A restart sets that count back to zero.

The box starts with its screen on, and turns the TV on with it over HDMI-CEC: hence CEC off meanwhile. It is turned off
last, since setting CEC back wakes it. `reboot quiescent`, with the screen off, does not do: the box then sleeps without
preparing its Wi-Fi, leaves the network within minutes, and turned the TV on once out of two tries (2026-12-31).

The box tells its count to nobody, so the bridge keeps its own, in a file: the bridge is restarted more often than the
box. Too high a count (the box restarted meanwhile) only brings the next restart forward.
"""

import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from box_shell import ADB_ERRORS, POLL_SECONDS, BoxShell, BoxUnreachableError, connected
from wake_on_lan import kept_awake

ADB_SOCKET = Path.home() / ".homebridge/chromecast/adb-restart.sock"  # one adb server per user of the box
MAX_TURN_OFFS = 20  # the 30th shuts the box down; the margin is for the ones the bridge did not see
WINDOW_HOURS = 8  # long enough for a box still on at the first checks
CHECK_SECONDS = 1200
START_SECONDS = 180  # the box is back in about a minute
CEC_START_SECONDS = 5  # setting CEC back wakes the box a second later: not after it was turned off
RESTART = "reboot"
SLEEP = "input keyevent SLEEP"
WAKEFULNESS = "mWakefulness="
STILL_ON = "not done: the box is on"
CEC = "cmd hdmi_control cec_setting {} hdmi_cec_enabled"  # prints "hdmi_cec_enabled = 1"


def is_box_off(box: BoxShell) -> bool:
    power = box.shell("dumpsys power")
    if WAKEFULNESS not in power:
        raise BoxUnreachableError("no power state over adb")
    return f"{WAKEFULNESS}Asleep" in power


def is_cec_on(box: BoxShell) -> bool:
    value = box.shell(CEC.format("get")).strip()[-1:]
    if value not in ("0", "1"):  # taken for "off", the restart would light the TV
        raise BoxUnreachableError("no HDMI-CEC state over adb")
    return value == "1"


def read_uptime(box: BoxShell) -> float:
    try:
        return float(box.shell("cat /proc/uptime").split()[0])
    except (ValueError, IndexError) as error:
        raise BoxUnreachableError("no answer over adb") from error


@dataclass(slots=True)
class NightRestarter:
    """Counts the times the box is turned off, and restarts it from `hour` on once there were too many."""

    folder: Path
    hour: int
    mac: str | None
    find_host: Callable[[], str | None]
    last_try: date | None = None
    is_working: bool = False  # the box comes on by itself meanwhile: nobody is there to listen to the soundbar

    @property
    def count_file(self) -> Path:
        return self.folder / "times-off"

    @property
    def cec_off_file(self) -> Path:
        """There as long as the box has its CEC off because of us, even if the bridge restarts meanwhile."""
        return self.folder / "cec-off"

    def count(self) -> int:
        try:
            return int(self.count_file.read_text(encoding="ascii"))
        except OSError, ValueError:  # never written, or cut short
            return 0

    def count_turn_off(self) -> None:
        self.count_file.write_text(str(self.count() + 1), encoding="ascii")

    def is_due(self, now: datetime) -> bool:
        """One try a night, so as not to wake up a box that refuses every 20 minutes. Finding it on is not a try."""
        is_night = self.hour <= now.hour < self.hour + WINDOW_HOURS
        return is_night and self.last_try != now.date() and self.count() >= MAX_TURN_OFFS

    def watch(self) -> None:
        """Runs forever, in a thread of its own."""
        while True:
            time.sleep(CHECK_SECONDS)
            self.check(datetime.now())

    def check(self, now: datetime) -> None:
        """Never raises: the next night must come."""
        is_due = self.is_due(now)
        if not is_due and not self.cec_off_file.exists():
            return
        self.is_working = True
        try:
            with kept_awake(self.mac):
                box = self.find_box()
                with connected(box):
                    outcome = self.work(box, is_due)
        except (BoxUnreachableError, *ADB_ERRORS) as error:
            outcome = f"not finished: {error}"
        finally:
            self.is_working = False
        if is_due and outcome != STILL_ON:
            self.last_try = now.date()
        print("night restart:", outcome, flush=True)

    def work(self, box: BoxShell, is_due: bool) -> str:
        was_off = is_box_off(box)
        if self.cec_off_file.exists():
            self.restore_cec(box)
            if was_off:  # never under the eyes of someone who turned it on meanwhile
                self.turn_off(box)
        if not is_due:
            return "HDMI-CEC back on"
        return self.restart(box) if was_off else STILL_ON

    def find_box(self) -> BoxShell:
        host = self.find_host()
        if not host:
            raise BoxUnreachableError("the box does not answer")
        return BoxShell(host, ADB_SOCKET)

    def restart(self, box: BoxShell) -> str:
        uptime = read_uptime(box)
        has_cec = is_cec_on(box)
        if has_cec:
            self.cec_off_file.touch()
            box.shell(f"{CEC.format('set')} 0")
            if is_cec_on(box):
                raise BoxUnreachableError("HDMI-CEC still on")
        with suppress(*ADB_ERRORS):  # the connection dies with the box
            box.shell(RESTART)
        self.wait_for_start(box, uptime)
        turn_offs = self.count()
        self.count_file.write_text("0", encoding="ascii")
        if has_cec:
            self.restore_cec(box)
        self.turn_off(box)
        return f"done, after {turn_offs} times off"

    def restore_cec(self, box: BoxShell) -> None:
        """Without it the box no longer turns the TV on: tried again at each check until the box confirms."""
        box.shell(f"{CEC.format('set')} 1")
        if not is_cec_on(box):
            raise BoxUnreachableError("HDMI-CEC still off")
        self.cec_off_file.unlink()

    def turn_off(self, box: BoxShell) -> None:
        time.sleep(CEC_START_SECONDS)
        box.shell(SLEEP)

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
