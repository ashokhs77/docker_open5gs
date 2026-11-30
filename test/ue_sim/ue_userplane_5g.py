"""
Minimal 5G user plane for a simulated UE inside the test container.

A TUN interface carries the UE's PDU-session address. Packets the test
container sends FROM that address (policy-routed into the TUN) are wrapped in
GTP-U G-PDUs (UL PDU session container with the QFI) and sent to the UPF N3;
G-PDUs the UPF sends to the simulated gNB (UDP 2152 on the test container) are
unwrapped and written back into the TUN. Enough for real SIP signalling to the
P-CSCF over the IMS PDU session; not meant for throughput.

Needs a privileged container (/dev/net/tun, ip rule/route, sysctl).
"""

import fcntl
import logging
import os
import select
import socket
import struct
import subprocess
import threading
from typing import Optional

from .gpdu_junk_5g import gtpu_gpdu

logger = logging.getLogger(__name__)

TUNSETIFF = 0x400454CA
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
GTPU_PORT = 2152
GTPU_GPDU = 0xFF


def gtpu_payload(data: bytes) -> Optional[tuple]:
    """(teid, inner packet) of a G-PDU, else None."""
    if len(data) < 8 or (data[0] >> 5) != 1 or data[1] != GTPU_GPDU:
        return None
    teid = int.from_bytes(data[4:8], "big")
    end = min(len(data), 8 + int.from_bytes(data[2:4], "big"))
    i = 8
    if data[0] & 0x07:
        if len(data) < 12:
            return None
        nxt, i = data[11], 12
        while nxt and i < end:
            ln = data[i] * 4
            if ln == 0 or i + ln > end:
                return None
            nxt, i = data[i + ln - 1], i + ln
    return teid, data[i:end]


def _sh(*cmd: str):
    r = subprocess.run(list(cmd), capture_output=True, text=True)
    if r.returncode:
        logger.debug("%s: %s", " ".join(cmd), r.stderr.strip())
    return r.returncode == 0


class GtpTunUserPlane:
    def __init__(self, ue_ip: str, ul_teid: int, upf_ip: str, *, qfi: int = 1,
                 ifname: str = "ue5g0", table: int = 150, gnb_bind: str = "0.0.0.0"):
        self.ue_ip, self.ul_teid, self.upf_ip, self.qfi = ue_ip, ul_teid, upf_ip, qfi
        self.ifname, self.table, self.gnb_bind = ifname, table, gnb_bind
        self.fd = None
        self.sock = None
        self._run = False
        self._threads = []
        self.ul_packets = 0
        self.dl_packets = 0

    def start(self) -> bool:
        try:
            self.fd = os.open("/dev/net/tun", os.O_RDWR)
            fcntl.ioctl(self.fd, TUNSETIFF, struct.pack("16sH", self.ifname.encode(), IFF_TUN | IFF_NO_PI))
        except OSError as e:
            logger.error("TUN create failed: %s", e)
            return False
        _sh("ip", "addr", "add", f"{self.ue_ip}/32", "dev", self.ifname)
        _sh("ip", "link", "set", self.ifname, "up")
        for k in ("all", self.ifname):
            _sh("sysctl", "-qw", f"net.ipv4.conf.{k}.rp_filter=0")
        _sh("ip", "rule", "add", "from", self.ue_ip, "table", str(self.table))
        _sh("ip", "route", "replace", "default", "dev", self.ifname, "table", str(self.table))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.bind((self.gnb_bind, GTPU_PORT))
        except OSError as e:
            logger.error("bind UDP %d failed: %s", GTPU_PORT, e)
            self.stop()
            return False
        self._run = True
        for fn in (self._uplink, self._downlink):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)
        return True

    def _uplink(self):
        while self._run:
            r, _, _ = select.select([self.fd], [], [], 0.3)
            if not r:
                continue
            try:
                pkt = os.read(self.fd, 65535)
            except OSError:
                break
            if pkt and (pkt[0] >> 4) == 4:
                self.sock.sendto(gtpu_gpdu(self.ul_teid, pkt, self.qfi), (self.upf_ip, GTPU_PORT))
                self.ul_packets += 1

    def _downlink(self):
        self.sock.settimeout(0.3)
        while self._run:
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            g = gtpu_payload(data)
            if g and g[1]:
                try:
                    os.write(self.fd, g[1])
                    self.dl_packets += 1
                except OSError:
                    pass

    def stop(self):
        self._run = False
        for t in self._threads:
            t.join(timeout=1.0)
        _sh("ip", "rule", "del", "from", self.ue_ip, "table", str(self.table))
        _sh("ip", "route", "flush", "table", str(self.table))
        if self.sock:
            self.sock.close()
            self.sock = None
        if self.fd is not None:
            os.close(self.fd)            # removes the non-persistent TUN
            self.fd = None
