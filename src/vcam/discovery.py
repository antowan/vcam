"""ONVIF device discovery (capability ``onvif-discovery``, docs/input-catalog.md).

A WS-Discovery probe for network video transmitters, sent on request only and
repeated as SOAP over UDP repeats a datagram, and the answers that came back
within the timeout. Answers come from the
network, so they are parsed by :func:`vcam.onvif_client.parse_xml`, which
refuses DTDs and entities, and kept only when they look like an ONVIF device:
other WS-Discovery devices, such as Windows PCs, answer a typed probe too.
"""

from __future__ import annotations

import contextlib
import ipaddress
import random
import re
import socket
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from .onvif_client import OnvifError, parse_xml, reachable_service

if TYPE_CHECKING:
    from .model_v2 import InputSpec

WS_DISCOVERY_GROUP = "239.255.255.250"
WS_DISCOVERY_PORT = 3702
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 10.0
MAX_DATAGRAM = 65535
MAX_DEVICES = 256

# SOAP over UDP 1.1, appendix A: a datagram is sent again after a random delay
# that doubles each time, so that one lost datagram does not lose the message.
MULTICAST_UDP_REPEAT = 2
UNICAST_UDP_REPEAT = 1
UDP_MIN_DELAY = 0.05
UDP_MAX_DELAY = 0.25
UDP_UPPER_DELAY = 0.5

_NS = {
    "a": "http://schemas.xmlsoap.org/ws/2004/08/addressing",
    "d": "http://schemas.xmlsoap.org/ws/2005/04/discovery",
}
_SCOPE_PREFIX = "onvif://www.onvif.org/"
_UUID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.:_%-]{1,253}$")

_PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" \
xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing" \
xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" \
xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
<s:Header>
<a:Action s:mustUnderstand="1">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</a:Action>
<a:MessageID>urn:uuid:{message_id}</a:MessageID>
<a:ReplyTo><a:Address>\
http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</a:Address></a:ReplyTo>
<a:To s:mustUnderstand="1">urn:schemas-xmlsoap-org:ws:2005:04:discovery</a:To>
</s:Header>
<s:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></s:Body>
</s:Envelope>"""


class ScanBlocked(Exception):
    """The system refused to send the probe, as macOS does without local network access."""


@dataclass(frozen=True)
class Found:
    """One ONVIF device that answered a probe."""

    uuid: str | None
    name: str | None
    hardware: str | None
    address: str
    service: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "hardware": self.hardware,
            "address": self.address,
            "service": self.service,
        }


def probe_message(message_id: str) -> bytes:
    return _PROBE.format(message_id=message_id).encode()


def send_offsets(repeats: int, first_delay: float) -> list[float]:
    """When to send a datagram and its ``repeats``, in seconds from the first send.

    ``first_delay`` is drawn between ``UDP_MIN_DELAY`` and ``UDP_MAX_DELAY``;
    each later delay doubles, up to ``UDP_UPPER_DELAY``.
    """
    offsets = [0.0]
    delay = first_delay
    for _ in range(repeats):
        offsets.append(offsets[-1] + delay)
        delay = min(delay * 2, UDP_UPPER_DELAY)
    return offsets


def device_uuid(endpoint: str) -> str | None:
    """The UUID of an endpoint reference such as ``urn:uuid:5f5a…``, as saved inputs keep it."""
    value = endpoint.strip()
    if value.lower().startswith("urn:uuid:"):
        value = value[len("urn:uuid:") :]
    return value if _UUID_RE.fullmatch(value) else None


def _scopes(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for scope in text.split():
        if scope.startswith(_SCOPE_PREFIX):
            key, _, value = scope[len(_SCOPE_PREFIX) :].partition("/")
            if key and value and key not in found:
                found[key] = unquote(value).strip()[:128] or ""
    return found


def _service(xaddrs: list[str], address: str) -> str | None:
    """The device service URL to call: the one at the address that answered, if listed."""
    usable = [x for x in xaddrs if urlsplit(x).scheme in ("http", "https") and len(x) <= 2048]
    for xaddr in usable:
        if urlsplit(xaddr).hostname == address:
            return xaddr
    for xaddr in usable:
        try:
            if ipaddress.ip_address(urlsplit(xaddr).hostname or "").version == 4:
                return xaddr
        except ValueError:
            continue
    return usable[0] if usable else None


def parse_matches(data: bytes, address: str, message_id: str) -> list[Found]:
    """The ONVIF devices in one answer to the probe ``message_id``; ``[]`` for anything else."""
    try:
        root = parse_xml(data)
    except ValueError:
        return []
    relates = root.findtext(".//a:RelatesTo", namespaces=_NS)
    if relates is not None and relates.strip().removeprefix("urn:uuid:") != message_id:
        return []
    found: list[Found] = []
    for match in root.iter(f"{{{_NS['d']}}}ProbeMatch"):
        types = (match.findtext("d:Types", default="", namespaces=_NS)).split()
        scopes = _scopes(match.findtext("d:Scopes", default="", namespaces=_NS))
        is_camera = any(t.rpartition(":")[2] == "NetworkVideoTransmitter" for t in types)
        # A Windows PC answers with wsdp:Device and no ONVIF scope: not a camera.
        if not is_camera and not scopes:
            continue
        xaddrs = match.findtext("d:XAddrs", default="", namespaces=_NS).split()
        service = _service(xaddrs, address)
        if service is None:
            continue
        endpoint = match.findtext("a:EndpointReference/a:Address", default="", namespaces=_NS)
        found.append(
            Found(
                uuid=device_uuid(endpoint),
                name=scopes.get("name") or None,
                hardware=scopes.get("hardware") or None,
                address=address,
                service=service,
            )
        )
    return found


def _check_address(address: str) -> str:
    if not _HOST_RE.fullmatch(address) or address.startswith(("-", ".")):
        raise ValueError("address must be a host name or an IP address, without a scheme or port")
    return address


def _destination(address: str, port: int) -> tuple[socket.AddressFamily, tuple[Any, ...]]:
    try:
        info = socket.getaddrinfo(address, port, type=socket.SOCK_DGRAM)
    except socket.gaierror as exc:
        raise OnvifError("onvif_unreachable", f"cannot resolve {address!r}") from exc
    # Prefer IPv4: most cameras answer WS-Discovery there.
    info.sort(key=lambda item: item[0] != socket.AF_INET)
    return info[0][0], info[0][4]


def scan(
    timeout: float = 3.0,
    address: str | None = None,
    *,
    port: int = WS_DISCOVERY_PORT,
    group: str = WS_DISCOVERY_GROUP,
) -> list[Found]:
    """Probe and return the ONVIF devices that answered within ``timeout``.

    Without ``address`` the probe is multicast on the default interface. With
    it, the probe goes to that host alone; when the host does not answer, its
    usual device service URL is tried, for devices that WS-Discovery does not
    reach, such as across a router or from a Docker bridge network.

    The probe is sent again, with the same message ID, as SOAP over UDP
    repeats a datagram: three sends in all when multicast, two to an address,
    within the first second. A device answers each probe it receives, and is
    listed once.
    """
    timeout = min(max(timeout, MIN_TIMEOUT), MAX_TIMEOUT)
    if address is not None:
        address = _check_address(address)
        family, destination = _destination(address, port)
    else:
        family, destination = socket.AF_INET, (group, port)
    message_id = str(uuid.uuid4())
    message = probe_message(message_id)
    repeats = UNICAST_UDP_REPEAT if address is not None else MULTICAST_UDP_REPEAT
    deadline = time.monotonic() + timeout
    devices: dict[str, Found] = {}
    with socket.socket(family, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        if address is None:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            sock.sendto(message, destination)
        except OSError as exc:
            # EHOSTUNREACH or EPERM: no route, or local network access denied (macOS).
            reason = exc.strerror or type(exc).__name__
            raise ScanBlocked(f"the probe could not be sent: {reason}") from exc
        # Timed from the first send, which can wait for the interface to wake up.
        sent = time.monotonic()
        first_delay = random.uniform(UDP_MIN_DELAY, UDP_MAX_DELAY)
        sends = [sent + offset for offset in send_offsets(repeats, first_delay)[1:]]
        while len(devices) < MAX_DEVICES:
            now = time.monotonic()
            if sends and now >= sends[0]:
                sends.pop(0)
                with contextlib.suppress(OSError):
                    sock.sendto(message, destination)  # The first send went out; this is a spare.
                continue
            if now >= deadline:
                break
            sock.settimeout(min(deadline, sends[0]) - now if sends else deadline - now)
            try:
                data, source = sock.recvfrom(MAX_DATAGRAM)
            except TimeoutError:
                continue
            except OSError:
                # An ICMP port unreachable from a unicast target, for one: the
                # host is not listening, unless a repeat is still to come.
                if address is not None and not sends:
                    break
                continue
            for device in parse_matches(data, str(source[0]), message_id):
                devices.setdefault(device.uuid or device.service, device)
            if address is not None and devices:
                break
    if address is not None and not devices:
        service = reachable_service(address, timeout=max(deadline - time.monotonic(), 1.0))
        if service is not None:
            return [Found(uuid=None, name=None, hardware=None, address=address, service=service)]
    return list(devices.values())


def _host(url: str | None) -> str | None:
    try:
        host = urlsplit(url).hostname if url else None
    except ValueError:
        return None
    return unquote(host) if host else None  # An IPv6 zone is written %25 in a URL.


def _ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    mapped = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
    return mapped or address


def same_host(a: str, b: str) -> bool:
    """Whether two host names or IP addresses are written for the same host, without DNS."""
    ip_a, ip_b = _ip(a), _ip(b)
    if ip_a is not None or ip_b is not None:
        return ip_a == ip_b
    return a.rstrip(".").casefold() == b.rstrip(".").casefold()


def _same_uuid(a: str, b: str) -> bool:
    def plain(value: str) -> str:
        value = value.casefold()
        return value.removeprefix("urn:uuid:")

    return plain(a) == plain(b)


def saved_inputs(device: Found, inputs: Iterable[InputSpec]) -> tuple[list[str], list[str]]:
    """The IDs of the saved inputs that are ``device``: by UUID, and by host.

    By UUID: an input whose ``onvif.uuid`` is the device's. By host, in file
    order: an input whose ``url`` or ``onvif.service`` is at the device's
    address, for a camera saved by typing it in. An input that names another
    UUID is another device, even at the same address.
    """
    by_uuid: list[str] = []
    by_host: list[str] = []
    for spec in inputs:
        uuid_ = spec.onvif.uuid if spec.onvif is not None else None
        if uuid_ is not None and device.uuid is not None:
            if _same_uuid(uuid_, device.uuid):
                by_uuid.append(spec.id)
            continue
        hosts = (_host(spec.url), _host(spec.onvif.service) if spec.onvif is not None else None)
        if any(host is not None and same_host(host, device.address) for host in hosts):
            by_host.append(spec.id)
    return by_uuid, by_host


def with_saved_inputs(found: list[Found], inputs: list[InputSpec]) -> list[dict[str, Any]]:
    """The scan's answer: each device with ``inputs``, the saved inputs that are it, UUID
    matches first, and ``input``, the one to show it as.

    When several devices answer from one address, as a recorder's channels
    do, a match by host cannot tell which of them an input is: it is listed
    in ``inputs`` but named as ``input`` only by a UUID match.
    """
    shared = Counter(device.address for device in found)
    answer = []
    for device in found:
        by_uuid, by_host = saved_inputs(device, inputs)
        named = by_uuid if shared[device.address] > 1 else by_uuid + by_host
        answer.append(
            {
                **device.as_dict(),
                "input": named[0] if named else None,
                "inputs": by_uuid + by_host,
            }
        )
    return answer
