"""Start a YouTube video or a TiviMate channel on the box.

The Android TV Remote protocol only opens links, and TiviMate answers none, hence adb (box_shell.py). TiviMate also
restarts on the last channel, or on its guide, in the group used last. So nothing is typed blindly: the screen is read
(uiautomator) to reach the group list, then the channel is found by its name in the first group, the favourites.
"""

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Any

from box_shell import ADB_ERRORS, BoxShell, BoxUnreachableError, connected

ADB_SOCKET = Path.home() / ".homebridge/chromecast/adb-playback.sock"  # not the soundbar check's, which runs meanwhile

YOUTUBE_PACKAGE = "com.google.android.youtube.tv"
YOUTUBE_MUSIC_PACKAGE = "com.google.android.youtube.tvmusic"
OPEN_APP = "-a android.intent.action.MAIN -c android.intent.category.LEANBACK_LAUNCHER"
TIVIMATE_ACTIVITY = "ar.tvplayer.tv/.ui.MainActivity"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_NAME_MAX_CHARS = 60
MAX_DELAY_SECONDS = 60

APP_START_SECONDS = 5
MUSIC_SECONDS = 5
HOME_RETURN_SECONDS = 6  # the home screen came back 3 s after the launch
YOUTUBE_ATTEMPTS = 3
KEY_SECONDS = 0.5
PREVIEW_SECONDS = 2
READ_ATTEMPTS = 4  # the screen cannot be read while it is animated
NAVIGATION_STEPS = 8  # full screen, guide, group list: a few screens at most
WINDOW_FILE = "/sdcard/window.xml"
READ_SCREEN = f"uiautomator dump {WINDOW_FILE} > /dev/null 2>&1 && cat {WINDOW_FILE}; rm -f {WINDOW_FILE}"

READ_FOREGROUND = "dumpsys activity activities | grep topResumedActivity"


class PlaybackError(Exception):
    """The box answers, but the video or the channel could not be started."""


class View(Enum):
    """Where TiviMate is, told by its focused element."""

    FULL_SCREEN = auto()
    GUIDE = auto()
    GROUPS = auto()
    OTHER = auto()


# Key that gets closer to the group list. Elsewhere (side menu, dialog), "back" could leave the app: start it again.
WAY_TO_GROUPS = {View.FULL_SCREEN: "BACK", View.GUIDE: "BACK"}


@dataclass(slots=True, frozen=True)
class ChannelRow:
    """A line of the guide."""

    number: str
    name: str


@dataclass(slots=True, frozen=True)
class PlaybackRequest:
    """What to play: exactly one of the two."""

    video: str | None = None  # YouTube video id
    channel: str | None = None  # start of a channel's name among the TiviMate favourites
    start_at: float | None = None  # time.monotonic() at which the video starts, to start with another TV

    @classmethod
    def from_body(cls, body: Any) -> PlaybackRequest | None:
        """Read the body of POST /lancer; None if it is not valid. The values end up in a shell command of the box."""
        if not isinstance(body, dict) or set(body) not in ({"video"}, {"video", "delai"}, {"chaine"}):
            return None
        video, channel, delay = body.get("video"), body.get("chaine"), body.get("delai")
        if delay is not None and not (type(delay) in (int, float) and 0 <= delay <= MAX_DELAY_SECONDS):
            return None
        if isinstance(video, str) and VIDEO_ID.fullmatch(video):
            return cls(video=video, start_at=None if delay is None else time.monotonic() + delay)
        if isinstance(channel, str) and 0 < len(channel.strip()) <= CHANNEL_NAME_MAX_CHARS:
            return cls(channel=channel.strip())
        return None


def texts(node: ET.Element) -> list[str]:
    return [text for child in node.iter("node") if (text := child.get("text"))]


def as_row(node: ET.Element) -> ChannelRow | None:
    match texts(node):
        case [number, name, *_] if number.isdigit():
            return ChannelRow(number, name)
    return None


@dataclass(slots=True, frozen=True)
class Screen:
    """What uiautomator reads of the box's screen."""

    root: ET.Element

    @property
    def focused(self) -> ET.Element | None:
        return next((node for node in self.root.iter("node") if node.get("focused") == "true"), None)

    @property
    def view(self) -> View:
        if self.focused is None:
            return View.OTHER
        if as_row(self.focused):
            return View.GUIDE
        match texts(self.focused):
            case []:
                return View.FULL_SCREEN
            case [_, count] if count.isdigit():
                return View.GROUPS
        return View.OTHER

    @property
    def focused_row(self) -> ChannelRow | None:
        return as_row(self.focused) if self.focused is not None else None

    def rows(self) -> Iterator[ChannelRow]:
        return (row for node in self.root.iter("node") if (row := as_row(node)))

    def find_channel(self, name: str) -> ChannelRow | None:
        return next((row for row in self.rows() if row.name.casefold().startswith(name.casefold())), None)


def parse_screen(output: str) -> Screen | None:
    start, end = output.find("<hierarchy"), output.rfind("</hierarchy>")
    if start < 0 or end < 0:
        return None
    try:
        return Screen(ET.fromstring(output[start : end + len("</hierarchy>")]))
    except ET.ParseError:
        return None


@dataclass(slots=True)
class Player:
    """Plays a request on a box that is already on."""

    box: BoxShell

    def play(self, request: PlaybackRequest) -> None:
        """Start the request and print the outcome. Never raises: the bridge must survive a failed launch."""
        try:
            with connected(self.box):
                self.press("WAKEUP")  # without effect on a box that is on, unlike the power key
                if request.video:
                    self.prepare_youtube(request.start_at)
                    self.open_video(request.video)
                elif request.channel:
                    self.open_channel(request.channel)
            outcome = "started"
        except (PlaybackError, BoxUnreachableError, *ADB_ERRORS) as error:
            outcome = f"failed: {error}"
        print(f"playback: {request.video or request.channel}: {outcome}", flush=True)

    def press(self, *keys: str) -> None:
        self.box.shell("; ".join(f"input keyevent {key}; sleep {KEY_SECONDS}" for key in keys))

    def start(self, arguments: str) -> None:
        output = self.box.shell(f"am start {arguments}")
        if "Starting:" not in output or "Error" in output:
            raise PlaybackError(f"app not started: {output.strip()[-200:]}")

    def prepare_youtube(self, start_at: float | None) -> None:
        """With a start time, open YouTube Music, then YouTube, ahead of the video.

        YouTube Music gets the box and its sound ready. YouTube must follow: from its own home a video starts 1 s after
        its link, but 4 to 6 s straight after YouTube Music.
        """
        if start_at is None:
            return
        try:
            self.start(f"{OPEN_APP} {YOUTUBE_MUSIC_PACKAGE}")
            time.sleep(MUSIC_SECONDS)
        except PlaybackError as error:
            print("playback: without YouTube Music:", error, flush=True)
        self.open_youtube(OPEN_APP)
        time.sleep(max(0.0, start_at - time.monotonic()))

    def open_video(self, video: str) -> None:
        self.open_youtube(f"-a android.intent.action.VIEW -d 'https://www.youtube.com/watch?v={video}'")

    def open_youtube(self, intent: str) -> None:
        """Open it, again if needed: the home screen may come back over an app a few seconds after a wake-up.

        YouTube is not closed first: that shows the home screen for a moment, which then comes back for the same reason.
        """
        for _ in range(YOUTUBE_ATTEMPTS):
            self.start(f"{intent} {YOUTUBE_PACKAGE}")
            time.sleep(HOME_RETURN_SECONDS)
            if YOUTUBE_PACKAGE in self.box.shell(READ_FOREGROUND):
                return
        raise PlaybackError("YouTube does not stay in front")

    def read_screen(self) -> Screen:
        for _ in range(READ_ATTEMPTS):
            screen = parse_screen(self.box.shell(READ_SCREEN))
            if screen:
                return screen
            time.sleep(KEY_SECONDS)
        raise PlaybackError("screen not readable")

    def open_channel(self, name: str) -> None:
        self.start_tivimate()
        self.reach_groups()
        self.press("MOVE_HOME", "DPAD_RIGHT")
        self.select(name)
        self.press("DPAD_CENTER")  # plays in the guide's preview, or full screen when the channel was already playing
        time.sleep(PREVIEW_SECONDS)
        if self.read_screen().view is View.GUIDE:
            self.press("DPAD_CENTER")

    def start_tivimate(self) -> None:
        """Start it afresh (-S): whatever it was doing, few screens then separate it from the group list."""
        self.start(f"-S -n {TIVIMATE_ACTIVITY}")
        time.sleep(APP_START_SECONDS)

    def reach_groups(self) -> None:
        for _ in range(NAVIGATION_STEPS):
            view = self.read_screen().view
            if view is View.GROUPS:
                return
            key = WAY_TO_GROUPS.get(view)
            if key:
                self.press(key)
            else:
                self.start_tivimate()
        raise PlaybackError("TiviMate's group list not reached")

    def select(self, name: str) -> None:
        """Move the guide to the channel. Typing a number there moves the focus to it."""
        for _ in range(READ_ATTEMPTS):
            screen = self.read_screen()
            row = screen.find_channel(name)
            if row and row == screen.focused_row:
                return
            if row:
                self.press(*row.number)
            else:
                time.sleep(KEY_SECONDS)
        raise PlaybackError("channel not found at the top of the favourites")
