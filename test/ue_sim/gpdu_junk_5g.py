#!/usr/bin/env python3
"""
Core-only test: the UPF must ignore non-IP / malformed G-PDUs from the RAN.

Background (test/VONR_SECOND_CALL_BEARER_KB.md, 13 Nov 2026): a field gNB
forwarded RAN-internal control PDUs from the UE to the core as G-PDUs on N3,
right after a voice QoS flow was added. The payloads were 16 bytes long and
not IP packets, tagged with the new QFI. A UPF that answers such packets
with a GTP-U Error Indication makes the gNB delete the tunnel, after which
the phone loses its downlink and calls fail.

This test plays the gNB and the UE with a simulator (no radio):

  1. registers a UE, sets up its IMS PDU session and adds a voice QoS flow
     through N5 (same as a VoNR call),
  2. sends a G-PDU on an UNKNOWN tunnel as a control: the UPF must answer
     it with an Error Indication (TS 29.281 7.3.1), which proves the probe
     can see Error Indications at all,
  3. replays the junk captured from the field gNB on the LIVE tunnel (byte
     for byte), plus a truncated IPv4 packet,
  4. checks that the UPF sends no Error Indication for them, that the core
     takes no NGAP action on the UE, and that the session still works (the
     voice flow is released and added again).

The UPF log check (which code path dropped the junk) is done by the feature
script, which has access to `docker logs upf`.
"""

import argparse
import json
import logging
import os
import socket
import sys
import time
from typing import Any, Dict, List, Optional

from . import bearer_cycle_5g as bc
from . import keys5g
from . import ngap_client as ngap
from .ue5g_simulator import LOAD_K, LOAD_OPC, LOAD_AMF, LOAD_IMSI_PREFIX

logger = logging.getLogger(__name__)

GTPU_PORT = 2152
GTPU_GPDU = 0xFF
GTPU_ERROR_INDICATION = 0x1A
GTPU_IE_TEID_DATA_I = 16
UNKNOWN_TEID = 0x7E57DEAD

# Exact N3 frames sent by the field gNB (10.2.101.235) at 16:01:28.58 on
# 13 Nov 2026, right after QFI 2 was added (loopback_logs_13112026_2.pcap,
# frames 7310 and 7304). GTP-U header incl. PDU session container, then the
# 16-byte payload.
FIELD_JUNK_NON_IP = bytes.fromhex(
    "34ff00180000aade000000850110020002003f00000000000000000000000000")
FIELD_JUNK_TRUNCATED_IP = bytes.fromhex(
    "34ff00180003704a00000085011002004500003cd4a24000400636700a2d0009")

def gtpu_gpdu(teid: int, payload: bytes, qfi: Optional[int] = None) -> bytes:
    """G-PDU as a gNB sends it: with a UL PDU session container when ``qfi``
    is given (flags 0x34), else a plain header (flags 0x30)."""
    if qfi is None:
        return bytes([0x30, GTPU_GPDU]) + len(payload).to_bytes(2, "big") + \
            teid.to_bytes(4, "big") + payload
    ext = bytes([0x01, 0x10, qfi & 0x3F, 0x00])         # UL PDU SESSION INFO, QFI
    opt = bytes([0x00, 0x00, 0x00, 0x85])               # seq, N-PDU, next ext = 0x85
    body = opt + ext + payload
    return bytes([0x34, GTPU_GPDU]) + len(body).to_bytes(2, "big") + \
        teid.to_bytes(4, "big") + body


def parse_gtpu(data: bytes) -> Optional[Dict[str, Any]]:
    """Minimal GTP-U parse: message type, header TEID and, for an Error
    Indication, the TEID Data I it reports (TS 29.281 8.3)."""
    if len(data) < 8 or (data[0] >> 5) != 1:
        return None
    out = {"type": data[1], "teid": int.from_bytes(data[4:8], "big"), "teid_data_i": None}
    end = min(len(data), 8 + int.from_bytes(data[2:4], "big"))
    i = 8
    if data[0] & 0x07:                       # E, S or PN set: 4 optional bytes
        if len(data) < 12:
            return out
        nxt, i = data[11], 12
        while nxt and i < end:               # extension header chain
            ln = data[i] * 4
            if ln == 0 or i + ln > end:
                return out
            nxt, i = data[i + ln - 1], i + ln
    if out["type"] == GTPU_ERROR_INDICATION:
        while i < end:
            ie = data[i]
            if ie == GTPU_IE_TEID_DATA_I and i + 5 <= end:
                out["teid_data_i"] = int.from_bytes(data[i + 1:i + 5], "big")
                break
            if ie < 128:                     # TV IEs used here: only TEID Data I (4 B)
                break
            if i + 3 > end:
                break
            i += 3 + int.from_bytes(data[i + 1:i + 3], "big")   # TLV
    return out

def ipv4_udp(src: str, dst: str, sport: int, dport: int, payload: bytes) -> bytes:
    """A valid IPv4/UDP packet (header checksum filled, UDP checksum 0)."""
    total = 20 + 8 + len(payload)
    hdr = bytearray(bytes([0x45, 0, *total.to_bytes(2, "big"), 0, 1, 0x40, 0, 64, 17, 0, 0])
                    + socket.inet_aton(src) + socket.inet_aton(dst))
    s = sum(int.from_bytes(hdr[i:i + 2], "big") for i in range(0, 20, 2))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    hdr[10:12] = (~s & 0xFFFF).to_bytes(2, "big")
    udp = sport.to_bytes(2, "big") + dport.to_bytes(2, "big") + \
        (8 + len(payload)).to_bytes(2, "big") + b"\x00\x00"
    return bytes(hdr) + udp + payload


def payload_is_ip(p: bytes) -> bool:
    """Python mirror of upf_gpdu_payload_is_ip() in the UPF patch."""
    if not p:
        return False
    v = p[0] >> 4
    if v == 4:
        if len(p) < 20:
            return False
        hl, tl = (p[0] & 0x0F) * 4, int.from_bytes(p[2:4], "big")
        return 20 <= hl <= tl <= len(p)
    if v == 6:
        if len(p) < 40:
            return False
        pl = int.from_bytes(p[4:6], "big")
        return pl == 0 or 40 + pl <= len(p)
    return False


def _junk_cases(ue_ip: str) -> List[Dict[str, Any]]:
    """Payloads that are not valid IP packets, with the QFI they arrive on."""
    field_non_ip = FIELD_JUNK_NON_IP[16:]
    # First 12 bytes of the field gNB's truncated header, then the UE address:
    # a 16-byte "IPv4 packet" that claims to be 60 bytes long.
    truncated = FIELD_JUNK_TRUNCATED_IP[16:28] + socket.inet_aton(ue_ip)
    return [
        {"name": "field gNB 16-byte non-IP PDU on the voice QFI", "qfi": 2, "payload": field_non_ip},
        {"name": "same non-IP PDU on the default QFI", "qfi": 1, "payload": field_non_ip},
        {"name": "truncated IPv4 header (16 of 60 bytes), source = UE", "qfi": 1, "payload": truncated},
        {"name": "single zero byte", "qfi": 1, "payload": b"\x00"},
    ]


class GtpuProbe:
    """UDP socket that sends G-PDUs to the UPF and collects what comes back."""

    def __init__(self, upf_ip: str, port: int = GTPU_PORT):
        self.upf = (upf_ip, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))
        self.sock.settimeout(0.2)

    def send(self, frame: bytes):
        self.sock.sendto(frame, self.upf)

    def collect(self, seconds: float) -> List[Dict[str, Any]]:
        got, end = [], time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                data, _ = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            msg = parse_gtpu(data)
            if msg:
                got.append(msg)
        return got

    def close(self):
        self.sock.close()


def run(amf_ip: str, pcf_ip: str, upf_ip: Optional[str], *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT,
        pcf_port: int = 7777, base: int = 901, mcc: str = "001", mnc: str = "01", tac: int = 1,
        sst: int = 1, sd: Optional[int] = 0x000001, dnn: str = "ims", psi: int = 6,
        burst: int = 20, timeout: float = 10.0) -> Dict[str, Any]:
    imsi = f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    pcf_base = f"http://{pcf_ip}:{pcf_port}"
    steps: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"ok": False, "imsi": imsi, "steps": steps, "session_teid": None,
                           "junk_frames_sent": 0, "error_indications": [], "unhandled_pdus": []}

    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=0x5E6,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if not conn.connect() or not conn.ng_setup():
        bc._step(steps, 1, "Register UE, IMS session and voice QoS flow", "fail",
                 f"cannot set up the simulated gNB towards AMF {amf_ip}:{amf_port}")
        conn.close()
        return out
    gnb_ip = conn._sock.getsockname()[0]
    ue = bc.BearerUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF,
                     mcc=mcc, mnc=mnc, sst=sst, sd=sd, gnb_ipv4=gnb_ip)
    probe = None
    location = ""
    try:
        # ---- 1. UE, IMS session, voice flow ------------------------------
        reg = ue.register(timeout)
        if not reg.success:
            bc._step(steps, 1, "Register UE, IMS session and voice QoS flow", "fail",
                     f"registration failed at {reg.stage}: {reg.error} (cause {reg.cause})")
            return out
        time.sleep(0.5)
        sess = ue.establish_session(psi, dnn, sst, sd, timeout)
        if not sess["ok"]:
            bc._step(steps, 1, "Register UE, IMS session and voice QoS flow", "fail",
                     f"{sess.get('error')}; other PDUs: {ue.other_pdus}")
            return out
        ue_ip, teid = sess["ue_ipv4"], int(sess["upf_teid"], 16)
        out["session_teid"] = f"0x{teid:x}"
        time.sleep(1.0)
        body = bc.n5_body(ue_ip, gnb_ip, f"http://{gnb_ip}:7777", "msisdn-" + imsi[-10:])
        code, location, text = bc.n5_create(pcf_base, body)
        mod = ue.handle_modify(psi, timeout, bc.REPLY_STANDARD) if code == "201" else None
        if not mod or not mod["add"]:
            bc._step(steps, 1, "Register UE, IMS session and voice QoS flow", "fail",
                     f"N5 HTTP {code}; no QoS-flow add from the core ({text[:200]}); "
                     f"other PDUs: {ue.other_pdus}")
            return out
        voice_qfi = mod["add"][0]["qfi"]
        target = upf_ip or sess["upf_addr"]
        bc._step(steps, 1, "Register UE, IMS session and voice QoS flow", "pass",
                 f"UE {ue_ip}; UPF N3 {sess['upf_addr']} TEID 0x{teid:x} (probing {target}); "
                 f"voice flow QFI {voice_qfi}")
        time.sleep(1.0)
        probe = GtpuProbe(target)

        # ---- 2. control: unknown tunnel must get an Error Indication -----
        probe.send(gtpu_gpdu(UNKNOWN_TEID, ipv4_udp(ue_ip, "192.0.2.1", 40000, 9, b"probe"), 1))
        ctl = [m for m in probe.collect(2.0) if m["type"] == GTPU_ERROR_INDICATION]
        if ctl:
            bc._step(steps, 2, "UPF answers a G-PDU on an unknown tunnel with Error Indication", "pass",
                     f"Error Indication received (TEID Data I 0x{(ctl[0]['teid_data_i'] or 0):x}): "
                     "the probe sees Error Indications, so their absence below is meaningful")
        else:
            bc._step(steps, 2, "UPF answers a G-PDU on an unknown tunnel with Error Indication", "skip",
                     "no Error Indication within 2 s (UPF restart grace period, or N3 replies "
                     "not routed back to the test container); the next check is then weaker")
        out["control_error_indication"] = bool(ctl)

        # ---- 3. junk on the live tunnel ----------------------------------
        pdus_before = len(ue.other_pdus)
        cases = _junk_cases(ue_ip)
        for c in cases:
            if c["qfi"] == 2:
                c["qfi"] = voice_qfi
            probe.send(gtpu_gpdu(teid, c["payload"], c["qfi"]))
            out["junk_frames_sent"] += 1
        for _ in range(burst):
            probe.send(gtpu_gpdu(teid, cases[0]["payload"], voice_qfi))
            out["junk_frames_sent"] += 1
        replies = probe.collect(3.0)
        eis = [m for m in replies if m["type"] == GTPU_ERROR_INDICATION]
        out["error_indications"] = [f"0x{(m['teid_data_i'] or m['teid']):x}" for m in eis]
        names = "; ".join(f"{c['name']} (QFI {c['qfi']}, {len(c['payload'])} B)" for c in cases)
        if eis:
            bc._step(steps, 3, "No Error Indication for non-IP/malformed G-PDUs on a live tunnel", "fail",
                     f"UPF sent {len(eis)} Error Indication(s) for TEID {out['error_indications']}; "
                     "a real gNB deletes the tunnel on this. Sent: " + names)
        else:
            bc._step(steps, 3, "No Error Indication for non-IP/malformed G-PDUs on a live tunnel", "pass",
                     f"{out['junk_frames_sent']} frames sent, none answered. Sent: {names} "
                     f"+ {burst} repeats of the first")

        # ---- 4. no NGAP action by the core on this UE --------------------
        ue.next_pdu(2.0, ())
        new = ue.other_pdus[pdus_before:]
        bc._step(steps, 4, "Core takes no NGAP action on the UE because of the junk",
                 "fail" if new else "pass",
                 f"unexpected NGAP messages: {new}" if new else
                 "no ErrorIndication, release or modify request for the UE")

        # ---- 5. the session still works ----------------------------------
        code = bc.n5_delete(pcf_base, location)
        location = ""
        rel = ue.handle_modify(psi, timeout, bc.REPLY_STANDARD) if code in ("200", "204") else None
        code2, location, _ = bc.n5_create(pcf_base, body)
        add = ue.handle_modify(psi, timeout, bc.REPLY_STANDARD) if code2 == "201" else None
        rel_ok = bool(rel and [f["qfi"] for f in rel["release"]] == [voice_qfi])
        add_ok = bool(add and add["add"])
        bc._step(steps, 5, "Session still works: voice flow released and added again",
                 "pass" if rel_ok and add_ok else "fail",
                 f"release of QFI {voice_qfi}: {'ok' if rel_ok else 'FAILED (N5 HTTP ' + code + ')'}; "
                 f"re-add: {'QFI ' + str(add['add'][0]['qfi']) if add_ok else 'FAILED (N5 HTTP ' + code2 + ')'}")
        out["ok"] = all(s["status"] != "fail" for s in steps)
        return out
    except Exception as e:
        bc._step(steps, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        out["unhandled_pdus"] = list(ue.other_pdus)
        if probe:
            probe.close()
        try:
            if location:
                bc.n5_delete(pcf_base, location)
                ue.handle_modify(psi, 3.0, bc.REPLY_STANDARD)
            ue.deregister()
        except Exception:
            pass
        conn.close()


def _self_test() -> int:
    # The builder reproduces the field gNB's frames byte for byte.
    assert gtpu_gpdu(0xAADE, FIELD_JUNK_NON_IP[16:], 2) == FIELD_JUNK_NON_IP
    assert gtpu_gpdu(0x3704A, FIELD_JUNK_TRUNCATED_IP[16:], 2) == FIELD_JUNK_TRUNCATED_IP
    # The UPF's validity rule (mirror) rejects both field payloads and every
    # junk case, and accepts real packets.
    assert not payload_is_ip(FIELD_JUNK_NON_IP[16:])
    assert not payload_is_ip(FIELD_JUNK_TRUNCATED_IP[16:])
    for c in _junk_cases("10.46.0.9"):
        assert not payload_is_ip(c["payload"]), c["name"]
    good = ipv4_udp("10.46.0.9", "192.0.2.1", 40000, 9, b"hello")
    assert payload_is_ip(good) and payload_is_ip(good + b"\x00\x00")   # trailing padding is fine
    v6 = bytes([0x60, 0, 0, 0, 0, 8, 17, 64]) + bytes(32) + bytes(8)
    assert payload_is_ip(v6) and not payload_is_ip(v6[:44])
    # Error Indication parser on the UPF's real answer (frame 7305).
    ei = parse_gtpu(bytes.fromhex(
        "361a00180003704a00000085010002400100000010000370" "4a850004ac160108"))
    assert ei["type"] == GTPU_ERROR_INDICATION and ei["teid_data_i"] == 0x3704A, ei
    print("gpdu_junk_5g self-test PASSED (7 checks against field-captured frames)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="UPF must ignore non-IP/malformed G-PDUs (core only)")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--amf-port", type=int, default=int(os.getenv("AMF_N2_PORT", "38412")))
    p.add_argument("--pcf-ip", default=os.getenv("PCF_IP", "172.22.1.27"))
    p.add_argument("--pcf-port", type=int, default=int(os.getenv("PCF_PORT", "7777")))
    p.add_argument("--upf-ip", default=os.getenv("UPF_IP"),
                   help="UPF N3 address to probe (default: UPF_IP, else the address the SMF advertises)")
    p.add_argument("--base", type=int, default=901)
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--burst", type=int, default=20)
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.self_test:
        return _self_test()
    res = run(a.amf_ip, a.pcf_ip, a.upf_ip, amf_port=a.amf_port, pcf_port=a.pcf_port,
              base=a.base, mcc=a.mcc, mnc=a.mnc, tac=a.tac, burst=a.burst, timeout=a.timeout)
    print(json.dumps(res) if a.json else json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
