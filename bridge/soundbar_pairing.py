"""Find and pair a Bluetooth soundbar through Android TV's pairing screens, over adb.

Seen on a Xiaomi TV box: after a power cut, the soundbar can lose its link key and ask to pair again via
`BluetoothPairingDialog`. If anything steals focus before a user accepts, Android calls `cancelBondProcess()` and
deletes the bond. Confirming that dialog quickly (and running `AddAccessoryActivity` when the bond is already gone)
keeps the soundbar paired without manual gestures.
"""

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable

from box_shell import BoxShell
from playback import READ_FOREGROUND, READ_SCREEN

PAIRING_INTENT = "com.google.android.intent.action.CONNECT_INPUT"
ADD_ACCESSORY_CLASS = "AddAccessoryActivity"
PAIRING_DIALOG_CLASS = "BluetoothPairingDialog"
CONFIRM_LABELS = frozenset({"associer", "pair"})
BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

SCAN_SECONDS = 30
PAIR_POLL_SECONDS = 0.5  # Android TV cancelled the dialog 1.2 s after opening when another task took focus
TAP_RETRY_SECONDS = 10


def bounds_center(bounds: str) -> tuple[int, int] | None:
    match = BOUNDS.fullmatch(bounds)
    if not match:
        return None
    left, top, right, bottom = (int(group) for group in match.groups())
    return (left + right) // 2, (top + bottom) // 2


def parse_xml(output: str) -> ET.Element | None:
    start, end = output.find("<hierarchy"), output.rfind("</hierarchy>")
    if start < 0 or end < 0:
        return None
    try:
        return ET.fromstring(output[start : end + len("</hierarchy>")])
    except ET.ParseError:
        return None


def find_device_tap(output: str, soundbar_name: str) -> tuple[int, int] | None:
    """Center of the soundbar row in `AddAccessoryActivity`, or None when not listed."""
    root = parse_xml(output)
    if root is None:
        return None
    wanted = soundbar_name.casefold()
    for node in root.iter("node"):
        if node.get("resource-id") != "android:id/title":
            continue
        if (node.get("text") or "").strip().casefold().startswith(wanted):
            return bounds_center(node.get("bounds") or "")
    return None


def find_pair_confirm_tap(output: str, soundbar_name: str) -> tuple[int, int] | None:
    """Center of the Associer/Pair action in `BluetoothPairingDialog`, only when it names `soundbar_name`."""
    root = parse_xml(output)
    if root is None:
        return None
    wanted = soundbar_name.casefold()
    matches_soundbar = any(
        node.get("resource-id") == "com.android.tv.settings:id/pairing_instructions"
        and wanted in (node.get("text") or "").casefold()
        for node in root.iter("node")
    )
    if not matches_soundbar:
        return None
    for node in root.iter("node"):
        if node.get("resource-id") != "com.android.tv.settings:id/action_title":
            continue
        if (node.get("text") or "").strip().casefold() in CONFIRM_LABELS:
            return bounds_center(node.get("bounds") or "")
    return None


def confirm_pairing_dialog(box: BoxShell, soundbar_name: str) -> bool:
    """Tap Associer/Pair if `BluetoothPairingDialog` is in front for `soundbar_name`."""
    if PAIRING_DIALOG_CLASS not in box.shell(READ_FOREGROUND):
        return False
    center = find_pair_confirm_tap(box.shell(READ_SCREEN), soundbar_name)
    if center is None:
        return False
    box.shell(f"input tap {center[0]} {center[1]}")
    return True


def _step_pairing_screen(box: BoxShell, soundbar_name: str, top: str, last_tap: float | None) -> float | None:
    """Tap the confirm dialog if open, otherwise the soundbar row in the scan list."""
    if PAIRING_DIALOG_CLASS in top:
        center = find_pair_confirm_tap(box.shell(READ_SCREEN), soundbar_name)
        if center is not None:
            box.shell(f"input tap {center[0]} {center[1]}")
        return last_tap
    if ADD_ACCESSORY_CLASS not in top:
        return last_tap
    if last_tap is not None and time.monotonic() - last_tap < TAP_RETRY_SECONDS:
        return last_tap
    center = find_device_tap(box.shell(READ_SCREEN), soundbar_name)
    if center is None:
        return last_tap
    box.shell(f"input tap {center[0]} {center[1]}")
    return time.monotonic()


def pair_soundbar(
    box: BoxShell,
    soundbar_name: str,
    is_box_on: Callable[[], bool],
    is_bonded: Callable[[], bool],
    scan_seconds: float = SCAN_SECONDS,
) -> bool:
    """Open `AddAccessoryActivity`, select `soundbar_name`, and confirm its pairing dialog."""
    if not is_box_on():
        return False
    box.shell(f"am start -a {PAIRING_INTENT}")
    deadline = time.monotonic() + scan_seconds
    last_tap: float | None = None
    while time.monotonic() < deadline:
        if not is_box_on():
            return False
        top = box.shell(READ_FOREGROUND)
        last_tap = _step_pairing_screen(box, soundbar_name, top, last_tap)
        if is_bonded():
            return True
        time.sleep(PAIR_POLL_SECONDS)
    if is_box_on() and ADD_ACCESSORY_CLASS in box.shell(READ_FOREGROUND):
        box.shell("input keyevent BACK")
    return False
