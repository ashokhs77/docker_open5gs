"""
5G core robustness / negative tests with a simulated gNB + UE (real core).

Three cases, each a list of steps the feature scripts map onto test cases:

  --case nas    NAS / 5GSM negatives on a registered UE
      1 register + IMS PDU session (baseline)
      2 PDU session for an unknown DNN            -> rejected with a cause, no hang
      3 PDU session for an unsubscribed S-NSSAI   -> rejected with a cause
      4 PDU session with reserved PSI 0           -> rejected / ignored, never accepted
      5 request with a wrong NAS MAC              -> discarded (TS 24.501 4.4.4.3 / TS 33.501 6.4)
      6 unprotected request after security        -> discarded (TS 24.501 4.4.4.3)
      7 valid request after the negatives         -> accepted (UE context intact)
      8 replay of the accepted request (same COUNT) -> no new session, no release

  --case reset  NG Reset and SCTP loss (TS 38.413 8.7.4, 8.7.1)
      1 three UEs registered, IMS PDU session each
      2 partial NG Reset (UE A)                   -> NGResetAcknowledge
      3 UE B unaffected by the partial reset      -> new PDU session accepted
      4 UE A re-registers and gets IMS again
      5 NG Reset (reset-all)                      -> NGResetAcknowledge
      6 UEs B and C re-register and get IMS again
      7 SCTP ABORT with UEs attached, new association -> NG Setup accepted
      8 UE re-registers + IMS session on the new association

  --case pfcp   PFCP peer loss (TS 23.527 4.4, TS 29.244 6.2.6)
      Target = the UPF that serves the internet DNN: the eUPF when it is
      deployed, else the Open5GS UPF. The target container is PAUSED (its PFCP
      stops answering; XDP/kernel forwarding of existing sessions may go on).
      1 UE registered, internet PDU session (baseline)
      2 pause target, SMF detects the loss (heartbeat) -> de-associated
      3 new internet PDU session while the peer is down -> clean reject, no hang,
        no silent fallback to another UPF
      4 ims PDU session on the other UPF still works (eUPF deployment only)
      5 unpause, SMF re-associates
      6 new internet PDU session accepted after recovery

CLI:
    python3 -m ue_sim.core_robustness_5g --case nas --json
    python3 -m ue_sim.core_robustness_5g --self-test
"""

import argparse
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from . import keys5g
from . import nas5g
from . import ngap_client as ngap
from .bearer_cycle_5g import (
    BearerUE, PC_ERROR_INDICATION, SM_ESTABLISHMENT_ACCEPT, SM_ESTABLISHMENT_REJECT,
    build_pdu_session_establishment_request, build_ul_nas_transport,
    encode_initial_context_setup_response_sessions,
    encode_pdu_session_resource_setup_response, parse_dl_nas, setup_items,
)
from .ue5g_simulator import LOAD_AMF, LOAD_IMSI_PREFIX, LOAD_K, LOAD_OPC

logger = logging.getLogger(__name__)

PC_NG_RESET = 20
IE_CAUSE = 15
IE_RESET_TYPE = 88
IE_UE_ASSOC_LIST_ACK = 111          # UE-associatedLogicalNG-connectionList in the ack

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# 5GSM / 5GMM causes worth naming in the evidence
SM_CAUSES = {26: "insufficient resources", 27: "missing or unknown DNN", 29: "user authentication failed",
             31: "request rejected, unspecified", 33: "requested service option not subscribed",
             43: "invalid PDU session identity", 46: "out of LADN service area",
             54: "PDU session does not exist", 68: "not supported SSC mode", 69: "insufficient resources for slice",
             70: "missing or unknown DNN in a slice", 91: "DNN not supported or not subscribed in the slice"}
MM_CAUSES = {62: "no network slices available", 90: "payload was not forwarded",
             91: "DNN not supported or not subscribed in the slice",
             92: "insufficient user-plane resources for the PDU session"}


# ===========================================================================
# NGAP encoders
# ===========================================================================
def encode_ng_reset(ue_ids: Optional[List[Dict[str, int]]] = None,
                    cause=("radioNetwork", "unspecified")) -> bytes:
    """gNB -> AMF NGReset. ``ue_ids`` None = reset-all, else partOfNG-Interface
    with [{'amf': id, 'ran': id}, ...]."""
    pdu = ngap._get_pdu_cls()
    if ue_ids is None:
        reset_type = ("nG-Interface", "reset-all")
    else:
        reset_type = ("partOfNG-Interface", [
            {"aMF-UE-NGAP-ID": int(u["amf"]), "rAN-UE-NGAP-ID": int(u["ran"])} for u in ue_ids])
    with ngap._NGAP_CODEC_LOCK:
        pdu.set_val(("initiatingMessage", {
            "procedureCode": PC_NG_RESET,
            "criticality": "reject",
            "value": ("NGReset", {"protocolIEs": [
                ngap._ie(IE_CAUSE, "ignore", "Cause", cause),
                ngap._ie(IE_RESET_TYPE, "reject", "ResetType", reset_type),
            ]}),
        }))
        return pdu.to_aper()


# ===========================================================================
# helpers
# ===========================================================================
def _step(results, num, name, status, detail):
    results.append({"step": num, "name": name, "status": status, "detail": detail})
    logger.info("step %s %s: %s - %s", num, status.upper(), name, detail)


def _connect(amf_ip, amf_port, mcc, mnc, tac, sst, sd, gnb_id, timeout):
    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=gnb_id,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if not conn.connect() or not conn.ng_setup():
        conn.close()
        return None
    return conn


def _gnb_ip(conn) -> str:
    try:
        return conn._sock.getsockname()[0]
    except Exception:
        return os.getenv("LOCAL_IP", "172.22.1.200")


def _new_ue(base: int, conn, cfg) -> BearerUE:
    imsi = f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    return BearerUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF,
                    mcc=cfg["mcc"], mnc=cfg["mnc"], sst=cfg["sst"], sd=cfg["sd"],
                    gnb_ipv4=_gnb_ip(conn))


def _cause_text(nas: Dict[str, Any]) -> str:
    if nas.get("sm_cause") is not None:
        c = nas["sm_cause"]
        return f"5GSM cause #{c} ({SM_CAUSES.get(c, 'see TS 24.501 9.11.4.2')})"
    if nas.get("mm_cause") is not None:
        c = nas["mm_cause"]
        return f"5GMM cause #{c} ({MM_CAUSES.get(c, 'see TS 24.501 9.11.3.2')})"
    return "no cause"


SM_ESTABLISHMENT_REQUEST = 0xC1
SM_RELEASE_COMMAND = 0xD3
SM_RELEASE_COMPLETE = 0xD4
MT_5GMM_STATUS = 0x64
IE_RELEASE_LIST_CMD = 79            # PDUSessionResourceToReleaseListRelCmd
IE_RELEASED_LIST_RES = 70           # PDUSessionResourceReleasedListRelRes


def dl_nas_info(raw: bytes) -> Dict[str, Any]:
    """5GMM view of a downlink NAS PDU: mm_type, mm_cause and the 5GSM message
    type carried in a DL NAS TRANSPORT. Unlike bearer_cycle's generic scanner it
    knows the DL NAS TRANSPORT trailer (PDU session ID is TV-2, 5GMM cause TV-2),
    so 'payload was not forwarded' answers are recognised."""
    out: Dict[str, Any] = {"mm_type": None, "mm_cause": None, "sm_type": None}
    try:
        _, _, inner = nas5g.nas_decapsulate(raw)
    except Exception:
        return out
    if len(inner) < 3 or inner[0] != nas5g.EPD_5GMM:
        return out
    out["mm_type"] = inner[2]
    if inner[2] == MT_5GMM_STATUS and len(inner) >= 4:
        out["mm_cause"] = inner[3]
        return out
    if inner[2] != nas5g.MT_DL_NAS_TRANSPORT or len(inner) < 6:
        return out
    ln = int.from_bytes(inner[4:6], "big")
    sm = inner[6:6 + ln]
    if len(sm) >= 4:
        out["sm_type"], out["psi"] = sm[3], sm[1]
    i, tail = 0, inner[6 + ln:]
    while i < len(tail):
        iei = tail[i]
        if iei >= 0x80:                      # half-octet IE
            i += 1
        elif iei in (0x12, 0x58):            # PDU session ID, 5GMM cause: TV, 2 octets
            if iei == 0x58 and i + 1 < len(tail):
                out["mm_cause"] = tail[i + 1]
            i += 2
        else:                                # additional information (0x24), back-off timer (0x37): TLV
            if i + 1 >= len(tail):
                break
            i += 2 + tail[i + 1]
    return out


@ngap._serialized_ngap_codec
def encode_pdu_session_resource_release_response(amf_ue_id: int, ran_ue_id: int, psis) -> bytes:
    pdu = ngap._get_pdu_cls()
    ies = [
        ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", amf_ue_id),
        ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", ran_ue_id),
        ngap._ie(IE_RELEASED_LIST_RES, "ignore", "PDUSessionResourceReleasedListRelRes", [
            {"pDUSessionID": int(p), "pDUSessionResourceReleaseResponseTransfer":
                ("PDUSessionResourceReleaseResponseTransfer", {})} for p in psis]),
    ]
    pdu.set_val(("successfulOutcome", {
        "procedureCode": 28,
        "criticality": "reject",
        "value": ("PDUSessionResourceReleaseResponse", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


def answer_release(ue: BearerUE, pdu: Dict[str, Any]) -> List[int]:
    """Acknowledge a PDUSessionResourceReleaseCommand like a UE + gNB: N2
    release response and, for a NAS release command, PDU SESSION RELEASE COMPLETE.
    Returns the released PSIs."""
    items = pdu.get("ies", {}).get(IE_RELEASE_LIST_CMD)
    if isinstance(items, tuple):
        items = items[1]
    psis = [int(it.get("pDUSessionID")) for it in (items or []) if isinstance(it, dict)]
    if psis:
        ue.conn._send(encode_pdu_session_resource_release_response(ue.amf_ue_id, ue.ran_ue_id, psis))
    nas = parse_dl_nas(pdu["nas_pdu"]) if pdu.get("nas_pdu") else {}
    if nas.get("sm_type") == SM_RELEASE_COMMAND:
        sm = bytes([0x2E, nas["psi"], nas.get("pti", 0), SM_RELEASE_COMPLETE])
        try:
            ue.send_nas(build_ul_nas_transport(sm, nas["psi"]))
        except Exception as e:
            logger.debug("release complete: %s", e)
    return psis


def answer_setup(ue: BearerUE, pdu: Dict[str, Any], psi: int):
    """Acknowledge a PDU session resource setup so the AMF state stays sane."""
    items = [i for i in setup_items(pdu) if i["psi"] == psi] or setup_items(pdu)
    if not items:
        return
    sessions = [{"psi": it["psi"], "qfis": [f["qfi"] for f in it["flows"]],
                 "teid": (0x5E570000 + it["psi"]).to_bytes(4, "big"), "ipv4": ue.gnb_ipv4}
                for it in items]
    enc = (encode_initial_context_setup_response_sessions
           if pdu["procedure_code"] == ngap.PC_INITIAL_CONTEXT_SETUP
           else encode_pdu_session_resource_setup_response)
    ue.conn._send(enc(ue.amf_ue_id, ue.ran_ue_id, sessions))


def watch(ue: BearerUE, psi: int, seconds: float) -> Dict[str, Any]:
    """Collect this UE's PDUs for ``seconds`` (or until a decisive answer) and
    classify how the core handled a request for ``psi``.

    outcome: accepted | rejected | released | error-indication | none
    """
    deadline = time.monotonic() + seconds
    seen: List[str] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"outcome": "none", "seen": seen}
        pdu = ue.conn.wait_for(ue.ran_ue_id, remaining)
        if pdu is None:
            return {"outcome": "none", "seen": seen}
        if pdu.get("amf_ue_id") is not None:
            ue.amf_ue_id = pdu["amf_ue_id"]
        code = pdu.get("procedure_code")
        seen.append(pdu["message"])
        if code == PC_ERROR_INDICATION:
            return {"outcome": "error-indication", "seen": seen}
        if code in (ngap.PC_PDU_SESSION_RESOURCE_SETUP, ngap.PC_INITIAL_CONTEXT_SETUP):
            items = [i for i in setup_items(pdu) if i["psi"] == psi]
            answer_setup(ue, pdu, psi)
            if items:
                nas = parse_dl_nas(items[0]["nas"]) if items[0]["nas"] else {}
                if nas.get("sm_type") == SM_ESTABLISHMENT_ACCEPT:
                    return {"outcome": "accepted", "seen": seen, "ue_ipv4": nas.get("ue_ipv4"),
                            "upf_addr": items[0].get("upf_addr"), "via": pdu["message"]}
                return {"outcome": "rejected", "seen": seen, "cause": _cause_text(nas)}
            continue
        if code == 28:                        # PDUSessionResourceRelease
            released = answer_release(ue, pdu)
            if psi in released:
                return {"outcome": "released", "seen": seen}
            seen[-1] += f"(PSI {released}, answered)"
            continue
        if code == ngap.PC_DOWNLINK_NAS_TRANSPORT and pdu.get("nas_pdu"):
            nas = parse_dl_nas(pdu["nas_pdu"])
            mm = dl_nas_info(pdu["nas_pdu"])
            if nas.get("sm_type") == SM_ESTABLISHMENT_REJECT:
                return {"outcome": "rejected", "seen": seen, "cause": _cause_text(nas)}
            if mm["mm_type"] == MT_5GMM_STATUS:
                return {"outcome": "rejected", "seen": seen,
                        "cause": "5GMM STATUS, " + _cause_text({"mm_cause": mm["mm_cause"]})}
            if mm["mm_cause"] is not None or mm["sm_type"] == SM_ESTABLISHMENT_REQUEST:
                # AMF sent our own 5GSM request back: payload not forwarded to any SMF
                return {"outcome": "rejected", "seen": seen,
                        "cause": "payload not forwarded, " + _cause_text({"mm_cause": mm["mm_cause"]})
                                 if mm["mm_cause"] is not None else "payload not forwarded (request returned)"}
            seen[-1] += f"(mm=0x{(mm['mm_type'] or 0):02x})"


def protected_request(ue: BearerUE, psi: int, dnn: str, sst: int, sd: Optional[int],
                      *, corrupt_mac: bool = False, plain: bool = False) -> bytes:
    """Build (and send) a PDU session establishment request; returns the bytes sent."""
    ue._pti = (ue._pti % 254) + 1
    inner = build_ul_nas_transport(build_pdu_session_establishment_request(psi, ue._pti), psi,
                                   request_type=1, dnn=dnn, sst=sst, sd=sd)
    if plain:
        raw = inner
    else:
        raw = bytearray(nas5g.nas_protect(inner, ue.knas_int, count=ue.ul_count,
                                          sht=nas5g.SHT_INTEGRITY_CIPHERED,
                                          knas_enc=ue.knas_enc, nea_id=ue.sel_nea))
        ue.ul_count += 1
        if corrupt_mac:
            raw[2] ^= 0xFF                    # first MAC octet (EPD, SHT, MAC[4], SQN)
        raw = bytes(raw)
    ue.conn.send_uplink_nas(ue.amf_ue_id, ue.ran_ue_id, raw)
    return raw


def docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def wait_log(container: str, pattern: str, since: float, timeout: float) -> Optional[float]:
    """Seconds until ``pattern`` appears in ``container`` logs after ``since``."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = docker("logs", "--since", f"{since:.3f}", container, timeout=20)
        if re.search(pattern, _ANSI.sub("", (r.stdout or "") + (r.stderr or ""))):
            return round(time.time() - since, 1)
        time.sleep(1.0)
    return None


def logs_since(container: str, since: float) -> str:
    r = docker("logs", "--since", f"{since:.3f}", container, timeout=20)
    return _ANSI.sub("", (r.stdout or "") + (r.stderr or ""))


def _register_with_ims(ue: BearerUE, cfg, psi: int = 2) -> Dict[str, Any]:
    reg = ue.register(cfg["timeout"])
    if not reg.success:
        return {"ok": False, "error": f"registration failed at {reg.stage}: {reg.error} (cause {reg.cause})"}
    time.sleep(0.3)
    s = ue.establish_session(psi, "ims", cfg["sst"], cfg["sd"], cfg["timeout"])
    if not s["ok"]:
        return {"ok": False, "error": f"IMS PDU session: {s.get('error')}; other PDUs {ue.other_pdus}"}
    return {"ok": True, "ue_ipv4": s["ue_ipv4"], "upf_addr": s.get("upf_addr")}


# ===========================================================================
# case: NAS / 5GSM negatives
# ===========================================================================
def run_nas(cfg) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    out = {"ok": False, "case": "nas", "steps": results}
    conn = _connect(cfg["amf_ip"], cfg["amf_port"], cfg["mcc"], cfg["mnc"], cfg["tac"],
                    cfg["sst"], cfg["sd"], 0x5E7, cfg["timeout"])
    if conn is None:
        _step(results, 1, "Register UE and establish IMS PDU session", "fail",
              f"cannot set up the simulated gNB towards AMF {cfg['amf_ip']}")
        return out
    ue = _new_ue(cfg["base"], conn, cfg)
    sst, sd, wait = cfg["sst"], cfg["sd"], cfg["neg_wait"]
    try:
        r = _register_with_ims(ue, cfg)
        if not r["ok"]:
            _step(results, 1, "Register UE and establish IMS PDU session", "fail", r["error"])
            return out
        _step(results, 1, "Register UE and establish IMS PDU session", "pass",
              f"{ue.imsi}: IMS UE {r['ue_ipv4']}")

        # 2 unknown DNN
        name = "PDU session for an unknown DNN is rejected"
        protected_request(ue, 5, "nosuchdnn.test", sst, sd)
        w = watch(ue, 5, cfg["timeout"])
        if w["outcome"] == "rejected":
            _step(results, 2, name, "pass", f"rejected with {w['cause']}")
        elif w["outcome"] == "accepted":
            _step(results, 2, name, "fail", f"core ACCEPTED a session for an unknown DNN (UE {w.get('ue_ipv4')})")
        else:
            _step(results, 2, name, "fail", f"no 5GSM/5GMM answer in {cfg['timeout']:.0f}s ({w['outcome']}; {w['seen']}) - the UE would retry T3580 forever")

        # 3 unsubscribed slice
        name = "PDU session on an unsubscribed S-NSSAI is rejected"
        protected_request(ue, 6, "internet", 2, 0x0000AA)
        w = watch(ue, 6, cfg["timeout"])
        if w["outcome"] == "rejected":
            _step(results, 3, name, "pass", f"SST 2 / SD 0x0000AA rejected with {w['cause']}")
        elif w["outcome"] == "accepted":
            _step(results, 3, name, "fail", "core ACCEPTED a session on a slice the UE is not allowed")
        else:
            _step(results, 3, name, "fail", f"no answer in {cfg['timeout']:.0f}s ({w['outcome']}; {w['seen']})")

        # 4 PSI 0
        name = "PDU session with reserved PSI 0 is not accepted"
        protected_request(ue, 0, "internet", sst, sd)
        w = watch(ue, 0, wait)
        if w["outcome"] == "accepted":
            _step(results, 4, name, "fail", "core ACCEPTED PSI 0 (reserved, TS 24.007 11.2.3.1b)")
        else:
            _step(results, 4, name, "pass",
                  f"{'rejected with ' + w['cause'] if w['outcome'] == 'rejected' else 'ignored (' + w['outcome'] + ')'}")

        # 5 wrong MAC
        name = "Request with a wrong NAS MAC is discarded"
        protected_request(ue, 3, "internet", sst, sd, corrupt_mac=True)
        w = watch(ue, 3, wait)
        if w["outcome"] == "accepted":
            _step(results, 5, name, "fail", "AMF ACTED on a NAS message with a wrong MAC (integrity check not enforced)")
        else:
            _step(results, 5, name, "pass", f"discarded: no session action in {wait:.0f}s ({w['outcome']})")

        # 6 plain NAS after security
        name = "Unprotected NAS request after security activation is discarded"
        protected_request(ue, 3, "internet", sst, sd, plain=True)
        w = watch(ue, 3, wait)
        if w["outcome"] == "accepted":
            _step(results, 6, name, "fail", "AMF ACTED on a plain (unprotected) UL NAS TRANSPORT after security mode")
        else:
            _step(results, 6, name, "pass", f"discarded: no session action in {wait:.0f}s ({w['outcome']})")

        # 7 valid request still works
        name = "Valid request after the negatives is accepted"
        good = protected_request(ue, 3, "internet", sst, sd)
        w = watch(ue, 3, cfg["timeout"])
        if w["outcome"] == "accepted":
            _step(results, 7, name, "pass", f"internet PSI 3 accepted, UE {w.get('ue_ipv4')}: UE context survived steps 2-6")
        else:
            _step(results, 7, name, "fail", f"{w['outcome']} {w.get('cause', '')} {w['seen']}")
            return out

        # 8 replay
        name = "Replayed NAS request (same COUNT) is discarded"
        time.sleep(0.5)
        ue.conn.send_uplink_nas(ue.amf_ue_id, ue.ran_ue_id, good)
        w = watch(ue, 3, wait)
        if w["outcome"] in ("accepted", "released"):
            _step(results, 8, name, "fail",
                  f"AMF processed a replayed message ({w['outcome']} PSI 3): NAS COUNT replay protection missing (TS 33.501 6.4.3.1)")
        else:
            _step(results, 8, name, "pass", f"replay ignored ({w['outcome']}; {w['seen'] or 'nothing sent'})")
        out["ok"] = all(s["status"] == "pass" for s in results)
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        out["unhandled_pdus"] = list(ue.other_pdus)
        try:
            ue.deregister()
        except Exception:
            pass
        conn.close()


# ===========================================================================
# case: NG Reset / SCTP abort
# ===========================================================================
def _wait_reset_ack(conn, timeout: float) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pdu = conn.wait_for(-1, max(0.1, deadline - time.monotonic()))
        if pdu and pdu.get("procedure_code") == PC_NG_RESET and pdu["pdu_type"] == "successfulOutcome":
            return pdu
    return None


def run_reset(cfg) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    out = {"ok": False, "case": "reset", "steps": results}
    gnb_id = 0x5E8
    conn = _connect(cfg["amf_ip"], cfg["amf_port"], cfg["mcc"], cfg["mnc"], cfg["tac"],
                    cfg["sst"], cfg["sd"], gnb_id, cfg["timeout"])
    if conn is None:
        _step(results, 1, "Three UEs registered with an IMS PDU session", "fail", "NG Setup failed")
        return out
    ues = {k: _new_ue(cfg["base"] + i, conn, cfg) for i, k in enumerate("ABC")}
    conns = [conn]
    try:
        for k, ue in ues.items():
            r = _register_with_ims(ue, cfg)
            if not r["ok"]:
                _step(results, 1, "Three UEs registered with an IMS PDU session", "fail", f"UE {k}: {r['error']}")
                return out
        _step(results, 1, "Three UEs registered with an IMS PDU session", "pass",
              ", ".join(f"{k}={u.imsi[-4:]} (AMF-UE {u.amf_ue_id})" for k, u in ues.items()))

        # 2 partial reset for A
        a = ues["A"]
        t2 = time.time()
        conn._send(encode_ng_reset([{"amf": a.amf_ue_id, "ran": a.ran_ue_id}]))
        ack = _wait_reset_ack(conn, cfg["timeout"])
        if ack:
            listed = ack.get("ies", {}).get(IE_UE_ASSOC_LIST_ACK)
            _step(results, 2, "Partial NG Reset (UE A) is acknowledged", "pass",
                  f"NGResetAcknowledge{' with the UE list' if listed else ''} in {time.time() - t2:.1f}s")
        else:
            _step(results, 2, "Partial NG Reset (UE A) is acknowledged", "fail",
                  f"no NGResetAcknowledge in {cfg['timeout']:.0f}s")

        # 3 B unaffected
        b = ues["B"]
        protected_request(b, 3, "internet", cfg["sst"], cfg["sd"])
        w = watch(b, 3, cfg["timeout"])
        _step(results, 3, "UE B unaffected by the partial reset", "pass" if w["outcome"] == "accepted" else "fail",
              f"UE B internet PSI 3: {w['outcome']} {w.get('ue_ipv4') or w.get('cause') or ''}")

        # 4 A re-registers
        a2 = _new_ue(cfg["base"], conn, cfg)
        r = _register_with_ims(a2, cfg)
        _step(results, 4, "UE A re-registers and gets its IMS session again", "pass" if r["ok"] else "fail",
              f"IMS UE {r.get('ue_ipv4')}" if r["ok"] else r["error"])
        ues["A"] = a2

        # 5 reset-all
        t5 = time.time()
        conn._send(encode_ng_reset(None))
        ack = _wait_reset_ack(conn, cfg["timeout"])
        _step(results, 5, "NG Reset (reset-all) is acknowledged", "pass" if ack else "fail",
              f"NGResetAcknowledge in {time.time() - t5:.1f}s" if ack else f"no acknowledge in {cfg['timeout']:.0f}s")
        time.sleep(1.0)

        # 6 B, C re-register
        bad = []
        for k in "BC":
            u = _new_ue(cfg["base"] + "ABC".index(k), conn, cfg)
            r = _register_with_ims(u, cfg)
            if not r["ok"]:
                bad.append(f"{k}: {r['error']}")
            ues[k] = u
        _step(results, 6, "UEs re-register and get IMS after reset-all", "fail" if bad else "pass",
              "; ".join(bad) if bad else "UE B and UE C registered again with IMS sessions")

        # 7 SCTP abort, new association
        t7 = time.time()
        try:
            conn._sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except Exception:
            pass
        conn.close()
        time.sleep(2.0)
        conn2 = _connect(cfg["amf_ip"], cfg["amf_port"], cfg["mcc"], cfg["mnc"], cfg["tac"],
                         cfg["sst"], cfg["sd"], gnb_id, cfg["timeout"])
        removed = re.search(r"gNB.*(removed|Removed)|Number of gNBs is now", logs_since("amf", t7))
        if conn2 is None:
            _step(results, 7, "SCTP ABORT, then a new association", "fail", "NG Setup on the new association failed")
            return out
        conns.append(conn2)
        _step(results, 7, "SCTP ABORT, then a new association", "pass",
              f"AMF {'logged the gNB removal and ' if removed else ''}accepted NG Setup from the same gNB-ID again")

        # 8 re-register on the new association
        u = _new_ue(cfg["base"] + 2, conn2, cfg)
        r = _register_with_ims(u, cfg)
        _step(results, 8, "UE re-registers with IMS on the new association", "pass" if r["ok"] else "fail",
              f"IMS UE {r.get('ue_ipv4')}" if r["ok"] else r["error"])
        try:
            u.deregister()
        except Exception:
            pass
        out["ok"] = all(s["status"] == "pass" for s in results)
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:
                pass


# ===========================================================================
# case: PFCP peer loss
# ===========================================================================
def run_pfcp(cfg) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    target, peer = cfg["pfcp_target"], cfg["pfcp_peer"]
    out = {"ok": False, "case": "pfcp", "steps": results, "target": target, "peer": peer,
           "eupf_mode": cfg["eupf_mode"]}
    conn = _connect(cfg["amf_ip"], cfg["amf_port"], cfg["mcc"], cfg["mnc"], cfg["tac"],
                    cfg["sst"], cfg["sd"], 0x5E9, cfg["timeout"])
    if conn is None:
        _step(results, 1, "UE registered with an internet PDU session", "fail", "NG Setup failed")
        return out
    ue = _new_ue(cfg["base"], conn, cfg)
    paused = False
    try:
        reg = ue.register(cfg["timeout"])
        if not reg.success:
            _step(results, 1, "UE registered with an internet PDU session", "fail",
                  f"registration failed at {reg.stage}: {reg.error}")
            return out
        protected_request(ue, 3, "internet", cfg["sst"], cfg["sd"])
        w = watch(ue, 3, cfg["timeout"])
        if w["outcome"] != "accepted":
            _step(results, 1, "UE registered with an internet PDU session", "fail",
                  f"internet session: {w['outcome']} {w.get('cause', '')}")
            return out
        _step(results, 1, "UE registered with an internet PDU session", "pass",
              f"UE {w.get('ue_ipv4')} on DNN internet (served by {target} {peer})")

        # 2 pause + detection
        t2 = time.time()
        r = docker("pause", target)
        if r.returncode:
            _step(results, 2, f"SMF detects loss of PFCP peer {target}", "fail", f"docker pause: {r.stderr.strip()}")
            return out
        paused = True
        took = wait_log("smf", rf"(de-associated|No Heartbeat|Heartbeat.*(fail|timeout)).*{re.escape(peer)}|{re.escape(peer)}.*(de-associated|No Heartbeat)",
                        t2, cfg["pfcp_detect_timeout"])
        if took is None:
            _step(results, 2, f"SMF detects loss of PFCP peer {target}", "fail",
                  f"no de-association / heartbeat failure for {peer} in SMF log within {cfg['pfcp_detect_timeout']:.0f}s")
        else:
            _step(results, 2, f"SMF detects loss of PFCP peer {target}", "pass", f"SMF declared {peer} lost after {took}s")

        # 3 internet request while down
        t3 = time.time()
        protected_request(ue, 4, "internet", cfg["sst"], cfg["sd"])
        w = watch(ue, 4, cfg["pfcp_reject_timeout"])
        upf_added = re.search(r"\[Added\] Number of UPF-Sessions", logs_since("upf", t3)) if cfg["eupf_mode"] else None
        name = "Internet PDU session while its UPF is down: clean reject"
        if w["outcome"] == "rejected":
            _step(results, 3, name, "pass", f"rejected with {w['cause']} in {time.time() - t3:.1f}s")
        elif w["outcome"] == "accepted":
            if cfg["eupf_mode"] and upf_added:
                _step(results, 3, name, "fail",
                      "SMF silently anchored the internet session on the Open5GS UPF (no_pfcp_rr_select missing in smf_init.sh INTERNET_UPF_IP block)")
            else:
                _step(results, 3, name, "fail", f"session ACCEPTED while {target} is paused (UE {w.get('ue_ipv4')})")
        else:
            _step(results, 3, name, "fail",
                  f"no answer in {cfg['pfcp_reject_timeout']:.0f}s ({w['outcome']}; {w['seen']}): UE left hanging on T3580")

        # 4 ims still works (eUPF only)
        name = "IMS PDU session on the other UPF still works"
        if cfg["eupf_mode"]:
            protected_request(ue, 2, "ims", cfg["sst"], cfg["sd"])
            w = watch(ue, 2, cfg["timeout"])
            _step(results, 4, name, "pass" if w["outcome"] == "accepted" else "fail",
                  f"ims PSI 2: {w['outcome']} {w.get('ue_ipv4') or w.get('cause') or ''}")
        else:
            _step(results, 4, name, "skip", "single-UPF deployment: no second UPF to keep serving")

        # 5 unpause + re-association
        t5 = time.time()
        docker("unpause", target)
        paused = False
        took = wait_log("smf", rf"PFCP associated \[{re.escape(peer)}\]", t5, cfg["pfcp_detect_timeout"])
        _step(results, 5, f"SMF re-associates with {target}", "pass" if took is not None else "fail",
              f"PFCP associated again after {took}s" if took is not None
              else f"no 'PFCP associated [{peer}]' within {cfg['pfcp_detect_timeout']:.0f}s")
        time.sleep(cfg["pfcp_settle"])

        # 6 recovery: up to three attempts; a reject right after re-association is reported
        attempts = []
        w = {"outcome": "none"}
        for psi_try in (5, 6, 7):
            protected_request(ue, psi_try, "internet", cfg["sst"], cfg["sd"])
            w = watch(ue, psi_try, cfg["timeout"])
            attempts.append(f"PSI {psi_try}: {w['outcome']} {w.get('ue_ipv4') or w.get('cause') or ''}".strip())
            if w["outcome"] == "accepted":
                break
            time.sleep(5.0)
        name = "Internet PDU session accepted after recovery"
        if w["outcome"] == "accepted" and len(attempts) == 1:
            _step(results, 6, name, "pass", attempts[0])
        elif w["outcome"] == "accepted":
            _step(results, 6, name, "fail",
                  f"accepted only on attempt {len(attempts)} ({'; '.join(attempts)}): SMF rejects new sessions for a while after the UPF is back")
        else:
            _step(results, 6, name, "fail", "; ".join(attempts))
        out["ok"] = all(s["status"] in ("pass", "skip") for s in results)
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        if paused:
            docker("unpause", target)
        out["unhandled_pdus"] = list(ue.other_pdus)
        try:
            ue.deregister()
        except Exception:
            pass
        conn.close()


# ===========================================================================
# offline self-test
# ===========================================================================
def _self_test() -> int:
    checks = []
    raw = encode_ng_reset(None)
    d = ngap.decode_pdu(raw)
    checks.append(("NGReset reset-all round-trip", d["procedure_code"] == PC_NG_RESET and d["message"] == "NGReset"))
    raw = encode_ng_reset([{"amf": 5, "ran": 7}])
    d = ngap.decode_pdu(raw)
    rt = d["ies"].get(IE_RESET_TYPE)
    checks.append(("NGReset partOfNG-Interface carries the UE IDs", "partOfNG-Interface" in str(rt) and "5" in str(rt)))
    plain = build_ul_nas_transport(build_pdu_session_establishment_request(5, 1), 5,
                                   request_type=1, dnn="nosuchdnn.test", sst=1, sd=1)
    checks.append(("UL NAS transport for an unknown DNN encodes", plain[0] == nas5g.EPD_5GMM and b"nosuchdnn" in plain))
    # DL NAS TRANSPORT returning our request: PSI 5 (TV-2), 5GMM cause #90, back-off timer
    dl = bytes.fromhex("7e0068" "01" "0004" "2e0501c1" "1205" "585a" "370100")
    info = dl_nas_info(dl)
    checks.append(("DL NAS 'payload not forwarded' decoded (5GMM cause #90)",
                   info["mm_cause"] == 90 and info["sm_type"] == SM_ESTABLISHMENT_REQUEST))
    rr = ngap.decode_pdu(encode_pdu_session_resource_release_response(3, 4, [5]))
    checks.append(("PDUSessionResourceReleaseResponse encodes",
                   rr["message"] == "PDUSessionResourceReleaseResponse" and rr.get("amf_ue_id") == 3))
    failed = [n for n, ok in checks if not ok]
    for n, ok in checks:
        print(f"  {'ok ' if ok else 'BAD'} {n}")
    if failed:
        print("self-test FAILED: " + "; ".join(failed))
        return 1
    print(f"self-test PASSED: {len(checks)} checks (NGReset/release codecs, NAS builders and parsers)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="5G core robustness / negative tests")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--case", choices=("nas", "reset", "pfcp"))
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--amf-port", type=int, default=int(os.getenv("AMF_N2_PORT", "38412")))
    p.add_argument("--base", type=int, default=None, help="load-subscriber number (IMSI suffix)")
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--sst", type=int, default=1)
    p.add_argument("--sd", type=lambda x: int(x, 0), default=0x000001)
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--neg-wait", type=float, default=5.0, help="seconds to watch for a reaction to a discarded message")
    p.add_argument("--pfcp-target", default="upf", help="container to pause (eupf or upf)")
    p.add_argument("--pfcp-peer", default=os.getenv("UPF_IP", "172.22.1.8"), help="its PFCP address")
    p.add_argument("--eupf-mode", action="store_true", help="internet on eUPF, ims on the Open5GS UPF")
    p.add_argument("--pfcp-detect-timeout", type=float, default=90.0)
    p.add_argument("--pfcp-reject-timeout", type=float, default=15.0)
    p.add_argument("--pfcp-settle", type=float, default=5.0,
                   help="seconds to wait after re-association before the recovery request")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.self_test:
        return _self_test()
    if not a.case:
        p.error("--case is required")
    base = a.base if a.base is not None else {"nas": 970, "reset": 975, "pfcp": 980}[a.case]
    cfg = {"amf_ip": a.amf_ip, "amf_port": a.amf_port, "base": base, "mcc": a.mcc, "mnc": a.mnc,
           "tac": a.tac, "sst": a.sst, "sd": a.sd, "timeout": a.timeout, "neg_wait": a.neg_wait,
           "pfcp_target": a.pfcp_target, "pfcp_peer": a.pfcp_peer, "eupf_mode": a.eupf_mode,
           "pfcp_detect_timeout": a.pfcp_detect_timeout, "pfcp_reject_timeout": a.pfcp_reject_timeout,
           "pfcp_settle": a.pfcp_settle}
    res = {"nas": run_nas, "reset": run_reset, "pfcp": run_pfcp}[a.case](cfg)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["steps"]:
            print(f"step {s['step']} {s['status'].upper():4} {s['name']}: {s['detail']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
