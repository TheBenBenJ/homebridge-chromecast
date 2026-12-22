"""Wake-on-LAN towards an Android TV box that sleeps deeply.

Some boxes suspend as soon as their screen is off: they drop off mDNS and refuse every connection, and only a
Wake-on-LAN packet brings them back, for a few seconds. Hence a packet repeated for as long as the box is needed.
"""

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager

BROADCAST_ADDRESS = "255.255.255.255"  # a sleeping box may have lost its address
WOL_PORT = 9
REPEAT_SECONDS = 1.0


def magic_packet(mac: str) -> bytes:
    """Return the Wake-on-LAN packet of a MAC address, with or without colons; ValueError if it is not one."""
    address = bytes.fromhex(mac.replace(":", ""))
    if len(address) != 6:
        raise ValueError(f"not a MAC address: {mac}")
    return b"\xff" * 6 + address * 16


def _send_until(stop: threading.Event, packet: bytes) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while not stop.is_set():
            try:
                sock.sendto(packet, (BROADCAST_ADDRESS, WOL_PORT))
            except OSError as error:
                print("wake packet not sent:", error, flush=True)
            stop.wait(REPEAT_SECONDS)


@contextmanager
def kept_awake(mac: str | None) -> Iterator[None]:
    """Keep the box awake during the block. Without a MAC address (a box that stays reachable), do nothing."""
    if not mac:
        yield
        return
    stop = threading.Event()
    sender = threading.Thread(target=_send_until, args=(stop, magic_packet(mac)), daemon=True)
    sender.start()
    try:
        yield
    finally:
        stop.set()
        sender.join()
