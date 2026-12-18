"""A minimal mDNS responder.

Phone hotspots hand out a different address block every time they restart, so the phone
reaches this PC by name (<computer>.local) and the name is answered here.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import struct
from typing import Callable, Iterable

log = logging.getLogger("phonepc")

GROUP = "224.0.0.251"
PORT = 5353
A, AAAA, NSEC = 1, 28, 41
IN, ANY = 1, 255
CACHE_FLUSH = 0x8000
TTL = 120
MEMBERSHIP_REFRESH = 10.0


def encode_name(name: str) -> bytes:
    return b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.rstrip(".").split(".")) + b"\x00"


def read_name(packet: bytes, offset: int) -> tuple[str, int]:
    """Read a possibly compressed domain name; returns the name and the offset after it."""
    labels: list[str] = []
    end = None
    for _ in range(128):  # a jump limit also stops malformed packets from looping forever
        length = packet[offset]
        if length == 0:
            return ".".join(labels), end if end is not None else offset + 1
        if length & 0xC0 == 0xC0:
            if end is None:
                end = offset + 2
            offset = ((length & 0x3F) << 8) | packet[offset + 1]
            continue
        offset += 1
        labels.append(packet[offset : offset + length].decode("utf-8", "replace"))
        offset += length
    raise ValueError("mDNS name is not terminated")


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, responder: "MdnsResponder") -> None:
        self._responder = responder
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        assert self.transport is not None
        try:
            self._responder.answer(data, addr, self.transport)
        except (ValueError, IndexError, struct.error):
            pass

    def error_received(self, exc: Exception) -> None:
        log.debug("mDNS socket error: %s", exc)


class MdnsResponder:
    """Answers A queries for the given names with this machine's current addresses."""

    def __init__(self, names: Iterable[str], addresses: Callable[[], list[str]]) -> None:
        self.names = {name.rstrip(".").lower() for name in names}
        self.addresses = addresses
        self.transport: asyncio.DatagramTransport | None = None
        self._joined: set[str] = set()
        self._timer: asyncio.TimerHandle | None = None

    async def start(self) -> bool:
        """Returns False if port 5353 cannot be shared; the PC then stays reachable by address only."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            # the OS runs its own mDNS responder on this port; REUSEADDR lets both listen
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", PORT))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            sock.setblocking(False)
            self._refresh_memberships(sock)
            self.transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Protocol(self), sock=sock
            )
        except OSError as exc:
            sock.close()
            log.warning("mDNS responder not started (%s); use the address instead of the name", exc)
            return False
        self._timer = asyncio.get_running_loop().call_later(MEMBERSHIP_REFRESH, self._tick)
        return True

    async def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def _tick(self) -> None:
        self._timer = asyncio.get_running_loop().call_later(MEMBERSHIP_REFRESH, self._tick)
        if self.transport is not None:
            self._refresh_memberships(self.transport.get_extra_info("socket"))

    def _refresh_memberships(self, sock: socket.socket) -> None:
        wanted = set(self.addresses())
        for ip in wanted - self._joined:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, _membership(ip))
                self._joined.add(ip)
            except OSError as exc:
                log.debug("mDNS join on %s failed: %s", ip, exc)
        for ip in self._joined - wanted:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, _membership(ip))
            except OSError:
                pass
            self._joined.discard(ip)

    def answer(self, query: bytes, addr: tuple, transport: asyncio.DatagramTransport) -> None:
        if len(query) < 12 or query[2] & 0x80:  # responses are not queries
            return
        offset = 12
        for _ in range(int.from_bytes(query[4:6], "big")):
            start = offset
            name, offset = read_name(query, offset)
            qtype, qclass = struct.unpack_from(">HH", query, offset)
            offset += 4
            if name.lower() not in self.names or qclass & 0x7FFF not in (IN, ANY):
                continue
            records = self._records(name, qtype)
            if not records:
                return
            legacy = addr[1] != PORT  # a querier that did not use the mDNS port gets a classic reply
            header = struct.pack(
                ">6H",
                int.from_bytes(query[:2], "big") if legacy else 0,
                0x8400,  # response, authoritative answer
                1 if legacy else 0,
                len(records),
                0,
                0,
            )
            transport.sendto(header + (query[start:offset] if legacy else b"") + b"".join(records), addr)
            return

    def _records(self, name: str, qtype: int) -> list[bytes]:
        """The answers to one question: the addresses, or the statement that there is no AAAA."""
        if qtype in (A, ANY):
            return [
                encode_name(name) + struct.pack(">HHIH", A, CACHE_FLUSH | IN, TTL, 4) + socket.inet_aton(ip)
                for ip in self.addresses()
            ]
        if qtype != AAAA:
            return []
        # NSEC with a bitmap holding only the A type: the name exists, it just has no IPv6 answer
        rdata = encode_name(name) + b"\x00\x01\x40"
        return [encode_name(name) + struct.pack(">HHIH", NSEC, CACHE_FLUSH | IN, TTL, len(rdata)) + rdata]


def _membership(ip: str) -> bytes:
    return socket.inet_aton(GROUP) + socket.inet_aton(ip)
