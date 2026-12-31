#!/usr/bin/env python3
"""Local bridge between the homebridge-chromecast plugin and a Chromecast with Google TV.

Keeps an Android TV Remote protocol connection open (androidtvremote2) and serves it to the
plugin over HTTP.

Usage: chromecast-bridge.py <Chromecast name> [Chromecast MAC address [Bluetooth soundbar name [restart hour]]]

The MAC address is for a box that sleeps deeply, unreachable while it is off: it then counts as off, and the
power key wakes it up over Wake-on-LAN.
The soundbar name (or its start) turns on the check of soundbar.py at each power on of the box.
The restart hour (0 to 21) is for a box that shuts itself down after being turned off too many times: night_restart.py
restarts it before that, from this hour on.

Keep it running as a service (systemd or launchd, see README). It listens on 127.0.0.1:5052 only
and has no authentication: only the Homebridge plugin talks to it. The pairing certificate and
key live in ~/.homebridge/chromecast, outside the repository.

HTTP API. Paths, field names and values are a contract with index.js and stay in French:
GET  /etat         {"etat": "ok" | "a_associer" | "injoignable", "allume", "app", "volume", "muet"}
                   (a_associer = pairing needed, injoignable = unreachable, allume = on, muet = muted)
                   With a MAC address, "injoignable" comes with "allume": false.
                   With a soundbar, always "resets_barre": the power cycles requested since the bridge started.
POST /touche       {"touche"}: one key name from KEYS
POST /lancer       {"video": YouTube id} or {"chaine": start of the name of a TiviMate favourite}: turns the box on,
                   then plays it, over adb (playback.py). Answers at once; the outcome is printed.
                   With a video, "delai": seconds before it starts, YouTube being opened meanwhile.
POST /association  {} shows a code on the Chromecast screen, {"code"} completes the pairing
"""

import asyncio
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pychromecast
from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth
from box_shell import BoxShell, BoxUnreachableError
from night_restart import NightRestarter
from playback import ADB_SOCKET as PLAYBACK_SOCKET
from playback import PlaybackRequest, Player
from soundbar import RECHECK_SECONDS, SoundbarBox, SoundbarKeeper
from wake_on_lan import kept_awake, magic_packet

CERT_DIR = Path.home() / ".homebridge/chromecast"
if len(sys.argv) not in (2, 3, 4, 5):
    sys.exit("usage: chromecast-bridge.py <Chromecast name> [MAC address [Bluetooth soundbar name [restart hour]]]")
CHROMECAST_NAME = sys.argv[1]
CHROMECAST_MAC = sys.argv[2] if len(sys.argv) > 2 else None
SOUNDBAR_NAME = sys.argv[3] if len(sys.argv) > 3 else None
RESTART_HOUR = int(sys.argv[4]) if len(sys.argv) > 4 else None
if CHROMECAST_MAC:
    magic_packet(CHROMECAST_MAC)  # a wrong address stops the bridge now, not at the first power key
PORT = 5052
CLIENT_NAME = (
    "Homebridge Mac"  # name this remote shows on the Chromecast; unchanged so the existing pairing stays as it is
)
# Unreachable this long: exit so the service manager restarts the bridge and looks the Chromecast up again.
MAX_OUTAGE_SECONDS = 300
RETRY_SECONDS = 5  # a box that wakes up is found soon enough for its soundbar
DISCOVERY_TIMEOUT_SECONDS = 8
PAIRING_TIMEOUT_SECONDS = 20
WAKE_TIMEOUT_SECONDS = 40
WAKE_KEY_ATTEMPTS = 4
WAKE_KEY_SECONDS = 3  # the box says it is on about a second after the key
POWER_STATE_TIMEOUT_SECONDS = 3  # the box announces its power state just after the connection
TURN_ON_TIMEOUT_SECONDS = WAKE_TIMEOUT_SECONDS + POWER_STATE_TIMEOUT_SECONDS + WAKE_KEY_ATTEMPTS * WAKE_KEY_SECONDS + 5

# Statuses reported by GET /etat (contract values).
STATUS_OK = "ok"
STATUS_NEEDS_PAIRING = "a_associer"
STATUS_UNREACHABLE = "injoignable"

# Key names accepted by POST /touche (contract values) -> Android TV key codes.
KEYS = {
    "haut": "DPAD_UP",
    "bas": "DPAD_DOWN",
    "gauche": "DPAD_LEFT",
    "droite": "DPAD_RIGHT",
    "ok": "DPAD_CENTER",
    "retour": "BACK",
    "accueil": "HOME",
    "lecture": "MEDIA_PLAY_PAUSE",
    "muet": "VOLUME_MUTE",
    "plus": "VOLUME_UP",
    "moins": "VOLUME_DOWN",
    "marche": "POWER",
}

# Errors returned by POST /association. They are read by the person pairing, so they stay in French.
ERROR_NO_ANSWER = "Le Chromecast ne répond pas."
ERROR_CODE_REJECTED = "Code refusé."

loop = (
    asyncio.new_event_loop()
)  # androidtvremote2 runs on this loop, in a background thread; HTTP requests are served by other threads
remote: Any = None  # AndroidTVRemote, created once the Chromecast has been found
state: dict[str, Any] = {"status": STATUS_UNREACHABLE}  # "status", plus "reachable" once androidtvremote2 reports it
outage_timer: asyncio.TimerHandle | None = None
connection_task: asyncio.Task[None] | None = None  # connect(), when started by start_connection()
wake_task: asyncio.Task[None] | None = None  # wake_and_power_on() in progress, or the last one
was_on = False  # last power state seen, to act on the change only
soundbar_lock = threading.Lock()
soundbar_thread: threading.Thread | None = None  # soundbar check in progress, or the last one
playback_thread: threading.Thread | None = None  # launch in progress, or the last one


def find_host() -> str | None:
    """Return the Chromecast's IP address, looked up by name on the local network (mDNS), or None."""
    casts, browser = pychromecast.discovery.discover_listed_chromecasts(
        friendly_names=[CHROMECAST_NAME], discovery_timeout=DISCOVERY_TIMEOUT_SECONDS
    )
    browser.stop_discovery()
    return casts[0].host if casts else None


def on_availability_changed(available: bool) -> None:
    """androidtvremote2 callback: track reachability, and exit after MAX_OUTAGE_SECONDS without the Chromecast."""
    global outage_timer
    state.update(reachable=available)
    follow_power(available and bool(remote.is_on))
    if outage_timer:
        outage_timer.cancel()
    # os._exit and not sys.exit: this runs in the event loop thread, and sys.exit would only stop that thread.
    outage_timer = None if available else loop.call_later(MAX_OUTAGE_SECONDS, os._exit, 1)


def is_box_on() -> bool:
    return is_connected() and bool(remote.is_on)


def current_host() -> str | None:
    return remote.host if remote else find_host()


soundbar_keeper = SoundbarKeeper(SOUNDBAR_NAME, is_box_on) if SOUNDBAR_NAME else None
night_restarter = None if RESTART_HOUR is None else NightRestarter(CERT_DIR, RESTART_HOUR, CHROMECAST_MAC, current_host)


def start_soundbar_check(action: Callable[[SoundbarBox], None]) -> None:
    """Run one soundbar check at a time in a thread, never during a night restart."""
    global soundbar_thread
    if soundbar_keeper is None or (night_restarter and night_restarter.is_working):
        return
    with soundbar_lock:
        if soundbar_thread and soundbar_thread.is_alive():
            return
        soundbar_thread = threading.Thread(target=action, args=(SoundbarBox(remote.host),), daemon=True)
        soundbar_thread.start()


def watch_soundbar() -> None:
    """Notice a soundbar that drops while the box stays on."""
    if soundbar_keeper is None:
        return
    while True:
        time.sleep(RECHECK_SECONDS)
        if is_box_on():
            start_soundbar_check(soundbar_keeper.recheck)


def follow_power(is_on: bool) -> None:
    """Count the times the box turns off, and check the soundbar when it turns on.

    The check runs in a thread: adb calls would block the event loop.
    """
    global was_on
    has_turned_on, has_turned_off = is_on and not was_on, was_on and not is_on
    was_on = is_on
    if has_turned_off and night_restarter:
        night_restarter.count_turn_off()
    if has_turned_on and soundbar_keeper is not None:
        start_soundbar_check(soundbar_keeper.check)


async def connect() -> None:
    """Find the Chromecast and connect, then let androidtvremote2 reconnect on its own.

    Without a valid pairing, stop there and wait for POST /association.
    """
    global remote
    while True:
        host = await asyncio.to_thread(find_host)
        if not host:
            state["status"] = STATUS_UNREACHABLE
            await asyncio.sleep(RETRY_SECONDS)
            continue
        remote = AndroidTVRemote(CLIENT_NAME, str(CERT_DIR / "cert.pem"), str(CERT_DIR / "key.pem"), host, loop=loop)
        await remote.async_generate_cert_if_missing()
        try:
            await remote.async_connect()
        except InvalidAuth:
            state["status"] = STATUS_NEEDS_PAIRING
            return
        except CannotConnect, ConnectionClosed:
            state["status"] = STATUS_UNREACHABLE
            await asyncio.sleep(RETRY_SECONDS)
            continue
        state["status"] = STATUS_OK
        on_availability_changed(True)  # forgets the outage of a previous connection
        remote.add_is_available_updated_callback(on_availability_changed)
        remote.add_is_on_updated_callback(follow_power)
        remote.keep_reconnecting(lambda: state.update(status=STATUS_NEEDS_PAIRING))
        return


def start_connection() -> None:
    """Run connect() in the background. Called on the event loop."""
    global connection_task
    connection_task = loop.create_task(connect())


def is_connected() -> bool:
    return state["status"] == STATUS_OK and state.get("reachable", True)


async def press_until_on() -> bool:
    """Press the wake key until the box says it is on; False if it never does.

    To call while the box is kept awake: left alone, it suspends within a second, before it has acted on the key.
    """
    for _ in range(WAKE_KEY_ATTEMPTS):
        if remote.is_on:
            return True
        try:
            remote.send_key_command("WAKEUP")  # not the power key, a toggle that a second press would undo
        except ConnectionClosed:
            return False
        deadline = loop.time() + WAKE_KEY_SECONDS
        while not remote.is_on and loop.time() < deadline:
            await asyncio.sleep(0.1)
    return bool(remote.is_on)


async def wake_and_power_on() -> None:
    """Wake the sleeping box over the network, connect again, then turn it on if it is not on already.

    A new connection, because the retries of the old one are up to 30 s apart and the box only stays awake briefly.
    """
    if connection_task:
        connection_task.cancel()
    if remote:
        remote.disconnect()
    state["status"] = STATUS_UNREACHABLE
    with kept_awake(CHROMECAST_MAC):
        try:
            await asyncio.wait_for(connect(), WAKE_TIMEOUT_SECONDS)
        except TimeoutError:
            print("the box did not wake up", flush=True)
            start_connection()
            return
        if state["status"] != STATUS_OK:
            return
        deadline = loop.time() + POWER_STATE_TIMEOUT_SECONDS
        while remote.is_on is None and loop.time() < deadline:
            await asyncio.sleep(0.1)
        print("box woken up" if await press_until_on() else "the box woke up but did not turn on", flush=True)


def start_wake() -> None:
    """Start wake_and_power_on() unless it is already running. Called on the event loop."""
    global wake_task
    if wake_task is None or wake_task.done():
        wake_task = loop.create_task(wake_and_power_on())


async def turn_on() -> None:
    """Turn the box on, whether it sleeps or not; nothing if it is on already."""
    if is_connected():
        if not remote.is_on:
            remote.send_key_command("WAKEUP")  # not the power key, a toggle: a HomeKit scene may press it as well
        return
    if CHROMECAST_MAC:
        start_wake()
        if wake_task:
            await wake_task
    if not is_connected():
        raise BoxUnreachableError("the box does not answer")


def play(request: PlaybackRequest) -> None:
    """Turn the box on, then play. Runs in its own thread: both take many seconds."""
    try:
        run_in_loop(turn_on(), TURN_ON_TIMEOUT_SECONDS)
    except (BoxUnreachableError, ConnectionClosed, TimeoutError) as error:
        print("playback: failed:", error or "the box did not turn on", flush=True)
        return
    Player(BoxShell(remote.host, PLAYBACK_SOCKET)).play(request)


def start_playback(request: PlaybackRequest) -> bool:
    """False when a launch is already in progress: two at once would mix their keys."""
    global playback_thread
    if playback_thread and playback_thread.is_alive():
        return False
    playback_thread = threading.Thread(target=play, args=(request,), daemon=True)
    playback_thread.start()
    return True


async def finish_pairing(code: str) -> None:
    await remote.async_finish_pairing(code)
    await connect()


def run_in_loop(coro: Coroutine[Any, Any, Any], timeout: float = PAIRING_TIMEOUT_SECONDS) -> Any:
    """Run a coroutine on the bridge's event loop from an HTTP thread, and wait for its result."""
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


def read_state() -> dict[str, Any]:
    """Body of GET /etat."""
    resets = {"resets_barre": soundbar_keeper.resets_requested} if soundbar_keeper else {}
    return read_box_state() | resets


def read_box_state() -> dict[str, Any]:
    if not is_connected():
        status = STATUS_UNREACHABLE if state["status"] == STATUS_OK else state["status"]
        sleeping = CHROMECAST_MAC and status == STATUS_UNREACHABLE and (wake_task is None or wake_task.done())
        return {"etat": status, "allume": False} if sleeping else {"etat": status}
    volume = remote.volume_info or {}
    return {
        "etat": STATUS_OK,
        "allume": remote.is_on,
        "app": remote.current_app,
        "volume": volume.get("level"),
        "muet": volume.get("muted"),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass  # no line per request: the plugin polls GET /etat every 10 s

    def reply(self, body: dict[str, Any], status: int = 200) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return body

    def do_GET(self) -> None:
        if self.path == "/etat":
            self.reply(read_state())
        else:
            self.reply({"ok": False}, 404)

    def do_POST(self) -> None:
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            self.reply({"ok": False}, 400)
            return
        if self.path == "/touche":
            self.post_key(body)
            return
        if self.path == "/lancer":
            self.post_playback(body)
            return
        if self.path == "/association":
            self.post_pairing(body)
            return
        self.reply({"ok": False}, 404)

    def post_key(self, body: dict[str, Any]) -> dict[str, Any]:
        key = KEYS.get(str(body.get("touche") or ""))
        if not key:
            return self.reply({"ok": False}, 400)
        if key == KEYS["marche"] and CHROMECAST_MAC and read_state()["etat"] == STATUS_UNREACHABLE:
            loop.call_soon_threadsafe(start_wake)
            return self.reply({"ok": True})
        if remote is None:
            return self.reply({"ok": False})
        try:
            loop.call_soon_threadsafe(remote.send_key_command, key)
        except ConnectionClosed, RuntimeError:
            return self.reply({"ok": False})
        return self.reply({"ok": read_state()["etat"] == STATUS_OK})

    def post_playback(self, body: Any) -> dict[str, Any]:
        request = PlaybackRequest.from_body(body)
        if not request:
            return self.reply({"ok": False}, 400)
        return self.reply({"ok": start_playback(request)})

    def post_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        if remote is None:
            return self.reply({"ok": False, "erreur": ERROR_NO_ANSWER})
        try:
            run_in_loop(finish_pairing(str(body["code"]).strip()) if body.get("code") else remote.async_start_pairing())
        except InvalidAuth:
            return self.reply({"ok": False, "erreur": ERROR_CODE_REJECTED})
        except CannotConnect, ConnectionClosed, TimeoutError:
            return self.reply({"ok": False, "erreur": ERROR_NO_ANSWER})
        return self.reply({"ok": True})


def main() -> None:
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=loop.run_forever, daemon=True).start()
    loop.call_soon_threadsafe(start_connection)
    if night_restarter:
        threading.Thread(target=night_restarter.watch, daemon=True).start()
    if soundbar_keeper:
        threading.Thread(target=watch_soundbar, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
