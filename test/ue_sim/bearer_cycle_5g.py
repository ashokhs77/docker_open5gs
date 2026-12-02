"""
VoNR dedicated-bearer cycle test against the 5G core, with a simulated gNB+UE.

Purpose
-------
Show, without any real radio, what the CORE does when a voice QoS flow is
added, released and added again on one IMS PDU session - the sequence a second
VoNR call produces. The simulated gNB/UE answers every request itself, so the
result isolates the core (AMF/SMF/PCF/UPF control plane) from the RAN.

Steps (see run_cycle):
    1. register a test UE and establish its IMS PDU session
    2. authorize voice media over N5 -> expect a QoS-flow ADD, answer it
    3. remove the authorization   -> expect a QoS-flow RELEASE, answer it the
       standard way (no qosFlowAddOrModifyResponseList)
    4. authorize again            -> expect a second ADD, answer it
    5. remove again, but answer the release the way the field gNB does: with
       the released QFI listed in qosFlowAddOrModifyResponseList
    6. authorize once more        -> does the core still have the session?

Steps 1-4 passing means the core handles add / release / re-add correctly when
the RAN answers per TS 38.413. Steps 5-6 show whether this core build tolerates
the non-standard release reply or drops the session.

The N5 requests mirror the body the P-CSCF sends (pcscf/route/mo.cfg).

CLI:
    python3 -m ue_sim.bearer_cycle_5g --amf-ip 172.22.1.10 --pcf-ip 172.22.1.27 --json
    python3 -m ue_sim.bearer_cycle_5g --self-test        (offline codec check)
"""

import argparse
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from . import keys5g
from . import nas5g
from . import ngap_client as ngap
from .ue5g_simulator import UE5G, LOAD_K, LOAD_OPC, LOAD_AMF, LOAD_IMSI_PREFIX

logger = logging.getLogger(__name__)

# --- NGAP (TS 38.413) ------------------------------------------------------
PC_ERROR_INDICATION = 9
PC_PDU_SESSION_RESOURCE_MODIFY = 26
PC_PDU_SESSION_RESOURCE_RELEASE = 28

IE_MODIFY_LIST_REQ = 64        # PDUSessionResourceModifyListModReq
IE_MODIFY_LIST_RES = 65        # PDUSessionResourceModifyListModRes
IE_SETUP_LIST_CXT_REQ = 71     # PDUSessionResourceSetupListCxtReq
IE_SETUP_LIST_CXT_RES = 72     # PDUSessionResourceSetupListCxtRes
IE_SETUP_LIST_SU_REQ = 74      # PDUSessionResourceSetupListSUReq
IE_SETUP_LIST_SU_RES = 75      # PDUSessionResourceSetupListSURes
IE_UE_NGAP_IDS = 114

TIE_QOS_ADD_OR_MODIFY_REQ = 135   # QosFlowAddOrModifyRequestList
TIE_QOS_SETUP_REQ = 136           # QosFlowSetupRequestList
TIE_QOS_TO_RELEASE = 137          # QosFlowListWithCause
TIE_UL_NGU_UP_TNL = 139           # UPTransportLayerInformation

# --- 5GSM (TS 24.501) ------------------------------------------------------
EPD_5GSM = 0x2E
SM_ESTABLISHMENT_REQUEST = 0xC1
SM_ESTABLISHMENT_ACCEPT = 0xC2
SM_ESTABLISHMENT_REJECT = 0xC3
SM_MODIFICATION_REQUEST = 0xC9
SM_MODIFICATION_REJECT = 0xCA
SM_MODIFICATION_COMMAND = 0xCB
SM_MODIFICATION_COMPLETE = 0xCC
SM_RELEASE_COMMAND = 0xD3

RULE_OP = {1: "create", 2: "delete", 3: "modify-add", 4: "modify-replace",
           5: "modify-delete", 6: "modify-no-filter"}
FLOW_OP = {1: "create", 2: "delete", 3: "modify"}

REPLY_STANDARD = "standard"
REPLY_FIELD_GNB = "field-gnb"


# ===========================================================================
# NGAP: transfers, encoders, extractors
# ===========================================================================
def _ngap_ie_type(name: str):
    from pycrate_asn1dir import NGAP
    return getattr(NGAP.NGAP_IEs, name)


@ngap._serialized_ngap_codec
def _transfer_value(value: Any, type_name: str) -> Dict[str, Any]:
    """Return a transfer as a dict whether pycrate already decoded the
    CONTAINING octet string (tuple form) or left it as raw bytes."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict):
        return value[1]
    if isinstance(value, (bytes, bytearray)):
        obj = _ngap_ie_type(type_name)
        obj.from_aper(bytes(value))
        return obj.get_val()
    raise ValueError(f"unexpected {type_name} encoding: {type(value).__name__}")


def _ies_of(transfer: Dict[str, Any]) -> Dict[int, Any]:
    return {ie["id"]: ie["value"][1] for ie in transfer.get("protocolIEs", [])}


def _five_qi(params: Dict[str, Any]) -> Optional[int]:
    kind, val = params.get("qosCharacteristics", (None, {}))
    if kind == "nonDynamic5QI":
        return val.get("fiveQI")
    if kind == "dynamic5QI":
        return val.get("fiveQI")
    return None


def setup_items(pdu: Dict[str, Any]) -> List[Dict[str, Any]]:
    """PDU sessions to set up, from PDUSessionResourceSetupRequest or
    InitialContextSetupRequest."""
    out = []
    for ie_id, nas_key in ((IE_SETUP_LIST_SU_REQ, "pDUSessionNAS-PDU"),
                           (IE_SETUP_LIST_CXT_REQ, "nAS-PDU")):
        if ie_id not in pdu["ies"]:
            continue
        for item in pdu["ies"][ie_id][1]:
            tr = _ies_of(_transfer_value(
                item["pDUSessionResourceSetupRequestTransfer"],
                "PDUSessionResourceSetupRequestTransfer"))
            flows = [{"qfi": f["qosFlowIdentifier"],
                      "five_qi": _five_qi(f.get("qosFlowLevelQosParameters", {}))}
                     for f in tr.get(TIE_QOS_SETUP_REQ, [])]
            tnl = tr.get(TIE_UL_NGU_UP_TNL)
            upf_teid = upf_addr = None
            if tnl and tnl[0] == "gTPTunnel":
                upf_teid = bytes(tnl[1]["gTP-TEID"]).hex()
                addr_int, addr_bits = tnl[1]["transportLayerAddress"]
                if addr_bits == 32:
                    upf_addr = socket.inet_ntoa(addr_int.to_bytes(4, "big"))
            out.append({"psi": item["pDUSessionID"],
                        "nas": bytes(item[nas_key]) if item.get(nas_key) else None,
                        "flows": flows, "upf_teid": upf_teid, "upf_addr": upf_addr})
    return out


def modify_items(pdu: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Per-session content of a PDUSessionResourceModifyRequest."""
    out = []
    for item in pdu["ies"].get(IE_MODIFY_LIST_REQ, (None, []))[1]:
        tr = _ies_of(_transfer_value(
            item["pDUSessionResourceModifyRequestTransfer"],
            "PDUSessionResourceModifyRequestTransfer"))
        add = []
        for f in tr.get(TIE_QOS_ADD_OR_MODIFY_REQ, []):
            params = f.get("qosFlowLevelQosParameters", {})
            add.append({"qfi": f["qosFlowIdentifier"], "five_qi": _five_qi(params),
                        "gbr": params.get("gBR-QosInformation")})
        release = [{"qfi": f["qosFlowIdentifier"], "cause": list(f.get("cause", ()))}
                   for f in tr.get(TIE_QOS_TO_RELEASE, [])]
        out.append({"psi": item["pDUSessionID"],
                    "nas": bytes(item["nAS-PDU"]) if item.get("nAS-PDU") else None,
                    "add": add, "release": release})
    return out


def _gtp_tunnel(teid: bytes, ipv4: str) -> tuple:
    return ("gTPTunnel", {
        "gTP-TEID": teid,
        "transportLayerAddress": (int.from_bytes(socket.inet_aton(ipv4), "big"), 32),
    })


def _setup_response_list(sessions) -> list:
    return [{
        "pDUSessionID": s["psi"],
        "pDUSessionResourceSetupResponseTransfer": (
            "PDUSessionResourceSetupResponseTransfer", {
                "dLQosFlowPerTNLInformation": {
                    "uPTransportLayerInformation": _gtp_tunnel(s["teid"], s["ipv4"]),
                    "associatedQosFlowList": [
                        {"qosFlowIdentifier": q} for q in s["qfis"]],
                }}),
    } for s in sessions]


@ngap._serialized_ngap_codec
def encode_pdu_session_resource_setup_response(amf_ue_id: int, ran_ue_id: int,
                                               sessions) -> bytes:
    """sessions: [{psi, qfis, teid(bytes4), ipv4}]"""
    pdu = ngap._get_pdu_cls()
    ies = [
        ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", amf_ue_id),
        ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", ran_ue_id),
        ngap._ie(IE_SETUP_LIST_SU_RES, "ignore", "PDUSessionResourceSetupListSURes",
                 _setup_response_list(sessions)),
    ]
    pdu.set_val(("successfulOutcome", {
        "procedureCode": ngap.PC_PDU_SESSION_RESOURCE_SETUP,
        "criticality": "reject",
        "value": ("PDUSessionResourceSetupResponse", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


@ngap._serialized_ngap_codec
def encode_initial_context_setup_response_sessions(amf_ue_id: int, ran_ue_id: int,
                                                   sessions) -> bytes:
    pdu = ngap._get_pdu_cls()
    ies = [
        ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", amf_ue_id),
        ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", ran_ue_id),
        ngap._ie(IE_SETUP_LIST_CXT_RES, "ignore", "PDUSessionResourceSetupListCxtRes",
                 _setup_response_list(sessions)),
    ]
    pdu.set_val(("successfulOutcome", {
        "procedureCode": ngap.PC_INITIAL_CONTEXT_SETUP,
        "criticality": "reject",
        "value": ("InitialContextSetupResponse", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


@ngap._serialized_ngap_codec
def encode_pdu_session_resource_modify_response(amf_ue_id: int, ran_ue_id: int,
                                                sessions) -> bytes:
    """sessions: [{psi, add_or_modify: [qfi, ...]}]. An empty list produces a
    transfer without qosFlowAddOrModifyResponseList (the standard reply to a
    pure QoS-flow release)."""
    items = []
    for s in sessions:
        transfer: Dict[str, Any] = {}
        if s["add_or_modify"]:
            transfer["qosFlowAddOrModifyResponseList"] = [
                {"qosFlowIdentifier": q} for q in s["add_or_modify"]]
        items.append({
            "pDUSessionID": s["psi"],
            "pDUSessionResourceModifyResponseTransfer": (
                "PDUSessionResourceModifyResponseTransfer", transfer),
        })
    pdu = ngap._get_pdu_cls()
    ies = [
        ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", amf_ue_id),
        ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", ran_ue_id),
        ngap._ie(IE_MODIFY_LIST_RES, "ignore", "PDUSessionResourceModifyListModRes",
                 items),
    ]
    pdu.set_val(("successfulOutcome", {
        "procedureCode": PC_PDU_SESSION_RESOURCE_MODIFY,
        "criticality": "reject",
        "value": ("PDUSessionResourceModifyResponse", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


@ngap._serialized_ngap_codec
def encode_ue_context_release_complete(amf_ue_id: int, ran_ue_id: int) -> bytes:
    pdu = ngap._get_pdu_cls()
    ies = [
        ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", amf_ue_id),
        ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", ran_ue_id),
    ]
    pdu.set_val(("successfulOutcome", {
        "procedureCode": ngap.PC_UE_CONTEXT_RELEASE,
        "criticality": "reject",
        "value": ("UEContextReleaseComplete", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


# ===========================================================================
# NAS: 5GSM builders and parsers (plain octets; security is added by the UE)
# ===========================================================================
def build_ul_nas_transport(sm_message: bytes, psi: int, *, request_type: Optional[int] = None,
                           dnn: Optional[str] = None, sst: Optional[int] = None,
                           sd: Optional[int] = None) -> bytes:
    """5GMM UL NAS TRANSPORT carrying one N1 SM container (TS 24.501 8.2.10)."""
    out = bytes([nas5g.EPD_5GMM, 0x00, nas5g.MT_UL_NAS_TRANSPORT, 0x01])
    out += len(sm_message).to_bytes(2, "big") + sm_message
    out += bytes([0x12, psi & 0xFF])                       # PDU session ID
    if request_type is not None:
        out += bytes([0x80 | (request_type & 0x07)])       # Request type
    if sst is not None:
        val = bytes([sst & 0xFF]) + (int(sd).to_bytes(3, "big") if sd is not None else b"")
        out += bytes([0x22, len(val)]) + val               # S-NSSAI
    if dnn:
        label = dnn.encode()
        val = bytes([len(label)]) + label
        out += bytes([0x25, len(val)]) + val               # DNN
    return out


def build_pdu_session_establishment_request(psi: int, pti: int) -> bytes:
    """Minimal IPv4, SSC mode 1 request (TS 24.501 8.3.1)."""
    return bytes([EPD_5GSM, psi & 0xFF, pti & 0xFF, SM_ESTABLISHMENT_REQUEST,
                  0xFF, 0xFF,      # integrity protection maximum data rate: full
                  0x91,            # PDU session type: IPv4
                  0xA1])           # SSC mode 1


def build_pdu_session_modification_complete(psi: int, pti: int) -> bytes:
    return bytes([EPD_5GSM, psi & 0xFF, pti & 0xFF, SM_MODIFICATION_COMPLETE])


def build_pdu_session_modification_request(psi: int, pti: int, delete_rule_ids: List[int],
                                           cause: Optional[int] = None) -> bytes:
    """UE-requested PDU SESSION MODIFICATION REQUEST deleting QoS rules
    (TS 24.501 8.3.7): optional 5GSM cause (IEI 0x59) and Requested QoS rules
    (IEI 0x7A, TLV-E), one "delete existing QoS rule" entry per ID (9.11.4.13:
    rule ID, length 1, operation code 2 / no packet filters)."""
    out = bytes([EPD_5GSM, psi & 0xFF, pti & 0xFF, SM_MODIFICATION_REQUEST])
    if cause is not None:
        out += bytes([0x59, cause & 0xFF])
    rules = b"".join(bytes([rid & 0xFF, 0x00, 0x01, 0x40]) for rid in delete_rule_ids)
    return out + bytes([0x7A]) + len(rules).to_bytes(2, "big") + rules


def build_deregistration_request(suci: bytes, ngksi: int = 0) -> bytes:
    """UE-originating de-registration, switch-off, 3GPP access (TS 24.501 8.2.12)."""
    out = bytes([nas5g.EPD_5GMM, 0x00, nas5g.MT_DEREGISTRATION_REQ_UE,
                 ((ngksi & 0x0F) << 4) | 0x09])
    return out + len(suci).to_bytes(2, "big") + suci


_TLV_E = {0x74, 0x75, 0x77, 0x78, 0x79, 0x7A, 0x7B, 0x7C, 0x7D}
_TV2 = {0x59, 0x56}


def _scan_optional_ies(buf: bytes) -> Dict[int, bytes]:
    """Walk 5GSM optional IEs. Unknown IEIs are treated as TLV, which is the
    format of every remaining optional 5GSM IE."""
    out: Dict[int, bytes] = {}
    i = 0
    while i < len(buf):
        iei = buf[i]
        if iei >= 0x80:                      # half-octet IEI, value in low nibble
            out[iei & 0xF0] = bytes([iei & 0x0F])
            i += 1
        elif iei in _TV2:
            out[iei] = buf[i + 1:i + 2]
            i += 2
        elif iei in _TLV_E:
            ln = int.from_bytes(buf[i + 1:i + 3], "big")
            out[iei] = buf[i + 3:i + 3 + ln]
            i += 3 + ln
        else:
            if i + 1 >= len(buf):
                break
            ln = buf[i + 1]
            out[iei] = buf[i + 2:i + 2 + ln]
            i += 2 + ln
    return out


def parse_qos_rules(buf: bytes) -> List[Dict[str, Any]]:
    rules, i = [], 0
    while i + 3 <= len(buf):
        rule_id = buf[i]
        ln = int.from_bytes(buf[i + 1:i + 3], "big")
        body = buf[i + 3:i + 3 + ln]
        i += 3 + ln
        if not body:
            continue
        op = body[0] >> 5
        rule = {"id": rule_id, "op": RULE_OP.get(op, str(op)),
                "filters": body[0] & 0x0F, "qfi": None, "pf_ids": []}
        # Packet filter identifiers (TS 24.501 9.11.4.13): create / add /
        # replace carry [dir|id, length, contents] per filter; "modify
        # existing QoS rule and delete packet filters" carries one id octet
        # per filter; delete / modify-without-filters carry none.
        k = 1
        for _ in range(rule["filters"]):
            if k >= len(body):
                break
            rule["pf_ids"].append(body[k] & 0x0F)
            if op in (1, 3, 4):
                if k + 1 >= len(body):
                    break
                k += 2 + body[k + 1]
            else:
                k += 1
        # Precedence and QFI trail the packet filters for every operation that
        # carries them (all except "delete existing QoS rule").
        if op != 2 and len(body) >= 3:
            rule["qfi"] = body[-1] & 0x3F
        rules.append(rule)
    return rules


def parse_qos_flow_descriptions(buf: bytes) -> List[Dict[str, Any]]:
    flows, i = [], 0
    while i + 3 <= len(buf):
        qfi = buf[i] & 0x3F
        op = buf[i + 1] >> 5
        count = buf[i + 2] & 0x3F
        i += 3
        flow = {"qfi": qfi, "op": FLOW_OP.get(op, str(op)), "five_qi": None}
        for _ in range(count):
            if i + 2 > len(buf):
                break
            pid, plen = buf[i], buf[i + 1]
            val = buf[i + 2:i + 2 + plen]
            if pid == 0x01 and val:
                flow["five_qi"] = val[0]
            i += 2 + plen
        flows.append(flow)
    return flows


def parse_dl_nas(raw: bytes) -> Dict[str, Any]:
    """Decode a downlink NAS PDU far enough for this test.

    Returns {mm_type, sm_type, psi, pti, ...}; sm_* keys are present only when
    the message is a DL NAS TRANSPORT carrying an N1 SM container."""
    _, _, inner = nas5g.nas_decapsulate(raw)
    out: Dict[str, Any] = {"mm_type": None, "sm_type": None}
    if len(inner) < 3 or inner[0] != nas5g.EPD_5GMM:
        return out
    out["mm_type"] = inner[2]
    if inner[2] != nas5g.MT_DL_NAS_TRANSPORT or len(inner) < 6:
        return out
    ln = int.from_bytes(inner[4:6], "big")
    sm = inner[6:6 + ln]
    trailer = _scan_optional_ies(inner[6 + ln:])
    if 0x58 in trailer and trailer[0x58]:
        out["mm_cause"] = trailer[0x58][0]       # payload was not forwarded
    if len(sm) < 4 or sm[0] != EPD_5GSM:
        return out
    out.update({"psi": sm[1], "pti": sm[2], "sm_type": sm[3]})
    body = sm[4:]
    if sm[3] == SM_ESTABLISHMENT_ACCEPT and len(body) >= 3:
        rules_len = int.from_bytes(body[1:3], "big")
        out["rules"] = parse_qos_rules(body[3:3 + rules_len])
        j = 3 + rules_len
        ambr_len = body[j] if j < len(body) else 0
        ies = _scan_optional_ies(body[j + 1 + ambr_len:])
        addr = ies.get(0x29)
        if addr and (addr[0] & 0x07) == 1 and len(addr) >= 5:
            out["ue_ipv4"] = socket.inet_ntoa(addr[1:5])
        out["flows"] = parse_qos_flow_descriptions(ies.get(0x79, b""))
        if 0x59 in ies and ies[0x59]:
            out["sm_cause"] = ies[0x59][0]
    elif sm[3] == SM_MODIFICATION_COMMAND:
        ies = _scan_optional_ies(body)
        out["rules"] = parse_qos_rules(ies.get(0x7A, b""))
        out["flows"] = parse_qos_flow_descriptions(ies.get(0x79, b""))
    elif sm[3] in (SM_ESTABLISHMENT_REJECT, SM_RELEASE_COMMAND,
                   SM_MODIFICATION_REJECT) and body:
        out["sm_cause"] = body[0]
    return out


# ===========================================================================
# Simulated UE + gNB behaviour
# ===========================================================================
class BearerUE(UE5G):
    """UE5G plus IMS PDU session handling and QoS-flow modification."""

    def __init__(self, *args, gnb_ipv4: str = "172.22.1.200", **kwargs):
        super().__init__(*args, **kwargs)
        self.gnb_ipv4 = gnb_ipv4
        self._ngksi = 0
        self.other_pdus: List[str] = []     # names of PDUs we did not act on
        self._pti = 0

    def _answer_authentication(self, msg) -> bool:
        ksi = nas5g.extract_auth_request(msg).get("ngksi")
        if ksi is not None:
            self._ngksi = ksi
        return super()._answer_authentication(msg)

    # -- transport helpers --------------------------------------------------
    def send_nas(self, inner: bytes):
        if self.sel_nea != 0:
            raise RuntimeError(
                f"AMF selected 5G-EA{self.sel_nea}; this simulator supports "
                "null ciphering only (put NEA0 first in amf.yaml ciphering_order)")
        protected = nas5g.nas_protect(
            inner, self.knas_int, count=self.ul_count,
            sht=nas5g.SHT_INTEGRITY_CIPHERED,
            knas_enc=self.knas_enc, nea_id=self.sel_nea)
        self.ul_count += 1
        self.conn.send_uplink_nas(self.amf_ue_id, self.ran_ue_id, protected)

    def next_pdu(self, timeout: float, procedures) -> Optional[Dict[str, Any]]:
        """Next initiating PDU for this UE whose procedure is in ``procedures``.
        Everything else is noted in ``other_pdus`` and skipped."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            pdu = self.conn.wait_for(self.ran_ue_id, remaining)
            if pdu is None:
                return None
            if pdu.get("amf_ue_id") is not None:
                self.amf_ue_id = pdu["amf_ue_id"]
            if pdu["pdu_type"] == "initiatingMessage" and \
                    pdu["procedure_code"] in procedures:
                return pdu
            note = pdu["message"]
            if pdu.get("nas_pdu"):
                nas = parse_dl_nas(pdu["nas_pdu"])
                note += f"(mm=0x{(nas['mm_type'] or 0):02x}"
                if nas.get("sm_type"):
                    note += f",sm=0x{nas['sm_type']:02x}"
                if nas.get("mm_cause") is not None:
                    note += f",5gmm_cause={nas['mm_cause']}"
                if nas.get("sm_cause") is not None:
                    note += f",5gsm_cause={nas['sm_cause']}"
                note += ")"
            self.other_pdus.append(note)

    # -- PDU session --------------------------------------------------------
    def establish_session(self, psi: int, dnn: str, sst: int, sd: Optional[int],
                          timeout: float) -> Dict[str, Any]:
        self._pti = (self._pti % 254) + 1
        self.send_nas(build_ul_nas_transport(
            build_pdu_session_establishment_request(psi, self._pti), psi,
            request_type=1, dnn=dnn, sst=sst, sd=sd))
        pdu = self.next_pdu(timeout, (ngap.PC_PDU_SESSION_RESOURCE_SETUP,
                                      ngap.PC_INITIAL_CONTEXT_SETUP))
        if pdu is None:
            return {"ok": False, "error": "no PDU session resource setup from the AMF",
                    "other": list(self.other_pdus)}
        items = [i for i in setup_items(pdu) if i["psi"] == psi]
        if not items:
            return {"ok": False, "error": f"setup request does not carry PDU session {psi}"}
        item = items[0]
        nas = parse_dl_nas(item["nas"]) if item["nas"] else {}
        sessions = [{"psi": psi, "qfis": [f["qfi"] for f in item["flows"]],
                     "teid": (0x5E570000 + psi).to_bytes(4, "big"),
                     "ipv4": self.gnb_ipv4}]
        if pdu["procedure_code"] == ngap.PC_INITIAL_CONTEXT_SETUP:
            self.conn._send(encode_initial_context_setup_response_sessions(
                self.amf_ue_id, self.ran_ue_id, sessions))
        else:
            self.conn._send(encode_pdu_session_resource_setup_response(
                self.amf_ue_id, self.ran_ue_id, sessions))
        return {"ok": nas.get("sm_type") == SM_ESTABLISHMENT_ACCEPT and bool(nas.get("ue_ipv4")),
                "ue_ipv4": nas.get("ue_ipv4"), "flows": item["flows"],
                "upf_teid": item["upf_teid"], "upf_addr": item["upf_addr"],
                "nas_sm_type": nas.get("sm_type"), "via": pdu["message"],
                "error": None if nas.get("ue_ipv4") else "no UE address in establishment accept"}

    # -- QoS flow modification ---------------------------------------------
    def handle_modify(self, psi: int, timeout: float, release_reply: str) -> Optional[Dict[str, Any]]:
        """Wait for one PDUSessionResourceModifyRequest and answer it.

        ``release_reply`` chooses how a QoS-flow RELEASE is acknowledged:
        REPLY_STANDARD  - no qosFlowAddOrModifyResponseList (TS 38.413)
        REPLY_FIELD_GNB - released QFIs listed in qosFlowAddOrModifyResponseList
        """
        pdu = self.next_pdu(timeout, (PC_PDU_SESSION_RESOURCE_MODIFY,))
        if pdu is None:
            return None
        items = [i for i in modify_items(pdu) if i["psi"] == psi]
        if not items:
            return {"psi_missing": True, "add": [], "release": []}
        item = items[0]
        listed = [f["qfi"] for f in item["add"]]
        if release_reply == REPLY_FIELD_GNB:
            listed += [f["qfi"] for f in item["release"]]
        self.conn._send(encode_pdu_session_resource_modify_response(
            self.amf_ue_id, self.ran_ue_id, [{"psi": psi, "add_or_modify": listed}]))
        nas = parse_dl_nas(item["nas"]) if item["nas"] else {}
        if nas.get("sm_type") == SM_MODIFICATION_COMMAND:
            self.send_nas(build_ul_nas_transport(
                build_pdu_session_modification_complete(psi, nas.get("pti", 0)), psi))
        return {"add": item["add"], "release": item["release"],
                "nas_rules": nas.get("rules", []), "nas_flows": nas.get("flows", []),
                "nas_sm_type": nas.get("sm_type"), "nas_pti": nas.get("pti"),
                "replied_listing": listed}

    def deregister(self, timeout: float = 3.0):
        try:
            self.send_nas(build_deregistration_request(self.suci, self._ngksi))
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                pdu = self.conn.wait_for(-1, 0.3) or self.conn.wait_for(self.ran_ue_id, 0.3)
                if pdu and pdu["procedure_code"] == ngap.PC_UE_CONTEXT_RELEASE:
                    self.conn._send(encode_ue_context_release_complete(
                        self.amf_ue_id, self.ran_ue_id))
                    return True
        except Exception as e:                      # best effort
            logger.debug("deregister: %s", e)
        return False


# ===========================================================================
# N5 (Npcf_PolicyAuthorization) - same body the P-CSCF sends
# ===========================================================================
def n5_body(ue_ipv4: str, peer_ipv4: str, notify_uri: str, gpsi: str,
            ue_port: int = 50000, peer_port: int = 49000, kbps: int = 128) -> Dict[str, Any]:
    return {"ascReqData": {
        "afAppId": '+g.3gpp.icsi-ref="urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel"',
        "dnn": "ims",
        "medComponents": {"0": {
            "medCompN": 1, "medType": "AUDIO",
            "codecs": ["downlink\n0\n", "uplink\n0\n"],
            "medSubComps": {"0": {
                "fNum": 1,
                "fDescs": [
                    f"permit out 17 from {peer_ipv4} {peer_port} to {ue_ipv4} {ue_port}",
                    f"permit in 17 from {ue_ipv4} {ue_port} to {peer_ipv4} {peer_port}",
                    f"permit out 17 from {peer_ipv4} {peer_port + 1} to {ue_ipv4} {ue_port + 1}",
                    f"permit in 17 from {ue_ipv4} {ue_port + 1} to {peer_ipv4} {peer_port + 1}",
                ],
                "fStatus": "ENABLED",
                "marBwDl": f"{kbps} Kbps", "marBwUl": f"{kbps} Kbps",
                "flowUsage": "NO_INFO"}}}},
        "evSubsc": {"events": [
            {"event": "QOS_NOTIF", "notifMethod": "PERIODIC"},
            {"event": "ANI_REPORT", "notifMethod": "ONE_TIME"}]},
        "notifUri": notify_uri,
        "sponStatus": "SPONSOR_DISABLED",
        "gpsi": gpsi,
        "suppFeat": "2",
        "ueIpv4": ue_ipv4}}


def _http2_post(url: str, body: Dict[str, Any], timeout: float = 15.0) -> Tuple[str, str, str]:
    """POST JSON over cleartext HTTP/2 (the SBI transport). Returns
    (status, Location or '', response text)."""
    with tempfile.TemporaryDirectory(prefix="n5-") as d:
        req, hdr, rsp = (os.path.join(d, n) for n in ("req.json", "hdr.txt", "rsp.txt"))
        with open(req, "w") as f:
            json.dump(body, f)
        done = subprocess.run(
            ["curl", "--silent", "--show-error", "--http2-prior-knowledge",
             "--max-time", str(int(timeout)), "-X", "POST",
             "-H", "Content-Type: application/json", "--data-binary", "@" + req,
             "-D", hdr, "-o", rsp, "-w", "%{http_code}", url],
            text=True, capture_output=True, timeout=timeout + 5)
        if done.returncode:
            return "000", "", "curl: " + done.stderr.strip()
        headers = open(hdr).read() if os.path.exists(hdr) else ""
        text = open(rsp).read() if os.path.exists(rsp) else ""
        loc = re.findall(r"(?im)^location:\s*(\S+)\s*$", headers)
        return done.stdout.strip(), (loc[-1] if loc else ""), text


def n5_create(pcf_base: str, body: Dict[str, Any]) -> Tuple[str, str, str]:
    return _http2_post(pcf_base + "/npcf-policyauthorization/v1/app-sessions", body)


def n5_delete(pcf_base: str, location: str) -> str:
    # Keep the request on the PCF we were given even if Location names another host.
    path = re.sub(r"^https?://[^/]+", "", location)
    return _http2_post(pcf_base + path + "/delete", {})[0]


# ===========================================================================
# The test
# ===========================================================================
def _step(results, num, name, status, detail):
    results.append({"step": num, "name": name, "status": status, "detail": detail})
    logger.info("step %s %s: %s - %s", num, status.upper(), name, detail)


def _describe_add(mod) -> str:
    flows = ", ".join(f"QFI {f['qfi']} (5QI {f['five_qi']})" for f in mod["add"])
    nas = ", ".join(f"rule {r['id']} {r['op']} -> QFI {r['qfi']}" for r in mod["nas_rules"])
    return f"NGAP add [{flows}]; NAS [{nas}]"


def run_cycle(amf_ip: str, pcf_ip: str, *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT,
              pcf_port: int = 7777, imsi: Optional[str] = None, base: int = 900,
              mcc: str = "001", mnc: str = "01", tac: int = 1, sst: int = 1,
              sd: Optional[int] = 0x000001, dnn: str = "ims", psi: int = 6,
              gnb_id: int = 0x5E5, gnb_ipv4: Optional[str] = None,
              peer_ipv4: Optional[str] = None, timeout: float = 10.0,
              probe_timeout: float = 8.0) -> Dict[str, Any]:
    imsi = imsi or f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    pcf_base = f"http://{pcf_ip}:{pcf_port}"
    results: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"ok": False, "imsi": imsi, "amf": f"{amf_ip}:{amf_port}",
                           "pcf": pcf_base, "steps": results, "qfi_sequence": [],
                           "nonstandard_release_reply": "not-reached",
                           "unhandled_pdus": []}

    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=gnb_id,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if not conn.connect() or not conn.ng_setup():
        _step(results, 1, "Register UE and establish IMS PDU session", "fail",
              f"cannot set up the simulated gNB towards AMF {amf_ip}:{amf_port}")
        conn.close()
        return out

    if gnb_ipv4 is None:
        try:
            gnb_ipv4 = conn._sock.getsockname()[0]
        except Exception:
            gnb_ipv4 = os.getenv("LOCAL_IP", "172.22.1.200")
    peer_ipv4 = peer_ipv4 or gnb_ipv4
    gpsi = "msisdn-" + imsi[-10:]
    notify = f"http://{peer_ipv4}:7777"
    ue = BearerUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF,
                  mcc=mcc, mnc=mnc, sst=sst, sd=sd, gnb_ipv4=gnb_ipv4)
    location = ""
    try:
        # ---- 1. registration + IMS PDU session ---------------------------
        reg = ue.register(timeout)
        if not reg.success:
            _step(results, 1, "Register UE and establish IMS PDU session", "fail",
                  f"registration failed at {reg.stage}: {reg.error} (cause {reg.cause})")
            return out
        time.sleep(0.5)
        sess = ue.establish_session(psi, dnn, sst, sd, timeout)
        if not sess["ok"]:
            _step(results, 1, "Register UE and establish IMS PDU session", "fail",
                  f"{sess.get('error')}; other PDUs: {ue.other_pdus}")
            return out
        ue_ip = sess["ue_ipv4"]
        out["ue_ipv4"] = ue_ip
        _step(results, 1, "Register UE and establish IMS PDU session", "pass",
              f"UE {ue_ip}, default flows {sess['flows']}, UPF N3 {sess['upf_addr']} "
              f"TEID 0x{sess['upf_teid']} ({sess['via']})")
        time.sleep(1.0)
        body = n5_body(ue_ip, peer_ipv4, notify, gpsi)

        def add_flow(num, name) -> Optional[int]:
            nonlocal location
            code, location, text = n5_create(pcf_base, body)
            if code != "201" or not location:
                _step(results, num, name, "fail",
                      f"PCF answered HTTP {code} to the N5 authorization: {text[:300]}")
                return None
            mod = ue.handle_modify(psi, timeout, REPLY_STANDARD)
            if mod is None:
                _step(results, num, name, "fail",
                      "PCF accepted the authorization (201) but the core sent no "
                      f"PDUSessionResourceModifyRequest in {timeout:.0f}s; other PDUs: {ue.other_pdus}")
                return None
            if not mod["add"]:
                _step(results, num, name, "fail", f"modify request adds no QoS flow: {mod}")
                return None
            qfi = mod["add"][0]["qfi"]
            nas_qfis = {r["qfi"] for r in mod["nas_rules"] if r["op"] == "create"}
            problems = []
            if mod["add"][0]["five_qi"] != 1:
                problems.append(f"5QI {mod['add'][0]['five_qi']} is not 1")
            if not mod["add"][0]["gbr"]:
                problems.append("no GBR information")
            if mod["nas_sm_type"] != SM_MODIFICATION_COMMAND:
                problems.append("no NAS PDU session modification command")
            elif nas_qfis != {qfi}:
                problems.append(f"NAS QoS rule targets QFI {sorted(nas_qfis)}, NGAP adds QFI {qfi}")
            out["qfi_sequence"].append(qfi)
            _step(results, num, name, "fail" if problems else "pass",
                  _describe_add(mod) + ("; PROBLEMS: " + "; ".join(problems) if problems else ""))
            return None if problems else qfi

        def release_flow(num, name, qfi, reply) -> bool:
            nonlocal location
            code = n5_delete(pcf_base, location)
            location = ""
            if code not in ("200", "204"):
                _step(results, num, name, "fail", f"PCF answered HTTP {code} to the N5 delete")
                return False
            mod = ue.handle_modify(psi, timeout, reply)
            if mod is None:
                _step(results, num, name, "fail",
                      f"core sent no PDUSessionResourceModifyRequest for the release in {timeout:.0f}s")
                return False
            released = [f["qfi"] for f in mod["release"]]
            nas_deleted = [r["id"] for r in mod["nas_rules"] if r["op"] == "delete"]
            ok = released == [qfi]
            _step(results, num, name, "pass" if ok else "fail",
                  f"NGAP releases QFI {released} (cause {mod['release'][0]['cause'] if mod['release'] else '-'}); "
                  f"NAS deletes rule {nas_deleted}; replied with "
                  f"{'no' if not mod['replied_listing'] else 'QFI ' + str(mod['replied_listing']) + ' in'} "
                  f"qosFlowAddOrModifyResponseList ({reply} reply)")
            return ok

        # ---- 2-4. add, standard release, add again ------------------------
        qfi1 = add_flow(2, "First voice authorization adds a QoS flow")
        if qfi1 is None:
            return out
        time.sleep(1.0)
        if not release_flow(3, "Release with a standard gNB reply", qfi1, REPLY_STANDARD):
            return out
        time.sleep(1.5)
        qfi2 = add_flow(4, "Second voice authorization adds a QoS flow again")
        if qfi2 is None:
            return out
        out["ok"] = True          # the core handled add / release / re-add
        time.sleep(1.0)

        # ---- 5-6. release answered the way the field gNB does -------------
        if not release_flow(5, "Release with the field gNB's non-standard reply",
                            qfi2, REPLY_FIELD_GNB):
            return out
        time.sleep(2.0)
        code, location, text = n5_create(pcf_base, body)
        mod = ue.handle_modify(psi, probe_timeout, REPLY_STANDARD) if code == "201" else None
        if mod is not None and mod["add"]:
            out["qfi_sequence"].append(mod["add"][0]["qfi"])
            out["nonstandard_release_reply"] = "tolerated"
            _step(results, 6, "Core keeps the session after the non-standard reply", "pass",
                  "third authorization still produced a QoS-flow add: " + _describe_add(mod))
        else:
            out["nonstandard_release_reply"] = "session-dropped"
            _step(results, 6, "Core keeps the session after the non-standard reply", "fail",
                  f"third authorization got HTTP {code} and no PDUSessionResourceModifyRequest in "
                  f"{probe_timeout:.0f}s: the SMF no longer serves this PDU session "
                  "(expect 'No QoS flow' / 'Removed Session' in the SMF log). "
                  f"Other PDUs seen: {ue.other_pdus}")
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        out["unhandled_pdus"] = list(ue.other_pdus)
        try:
            if location:
                n5_delete(pcf_base, location)
                ue.handle_modify(psi, 3.0, REPLY_STANDARD)
            ue.deregister()
        except Exception:
            pass
        conn.close()


# ===========================================================================
# Offline self-test against messages captured from a real gNB and real phones
# ===========================================================================
_FIXTURES: Dict[str, str] = {}


def _load_fixtures():
    path = os.path.join(os.path.dirname(__file__), "bearer_cycle_5g_fixtures.json")
    if os.path.exists(path):
        with open(path) as f:
            _FIXTURES.update({k: v for k, v in json.load(f).items()
                              if not k.startswith("_")})


def _fx(name: str) -> Dict[str, Any]:
    return ngap.decode_pdu(bytes.fromhex(_FIXTURES[name]))


def _self_test() -> int:
    checks = 0

    # Encoders: structural round trip (always possible).
    empty = encode_pdu_session_resource_modify_response(
        2, 1001, [{"psi": 6, "add_or_modify": []}])
    item = ngap.decode_pdu(empty)["ies"][IE_MODIFY_LIST_RES][1][0]
    tr = _transfer_value(item["pDUSessionResourceModifyResponseTransfer"],
                         "PDUSessionResourceModifyResponseTransfer")
    assert "qosFlowAddOrModifyResponseList" not in tr, tr
    assert ngap.decode_pdu(encode_ue_context_release_complete(1, 2))["message"] ==         "UEContextReleaseComplete"
    assert build_ul_nas_transport(
        build_pdu_session_establishment_request(6, 1), 6, request_type=1,
        dnn="ims", sst=1, sd=1).hex() ==         "7e00670100082e0601c1ffff91a112068122040100000125040369" "6d73"
    body = n5_body("10.50.0.6", "172.22.1.200", "http://172.22.1.200:7777", "msisdn-0000000900")
    assert body["ascReqData"]["ueIpv4"] == "10.50.0.6" and "qosReference" not in json.dumps(body)
    checks += 4

    if not _FIXTURES:
        print(f"bearer_cycle_5g self-test PASSED ({checks} structural checks; "
              "fixture file not found, real-message checks skipped)")
        return 0

    # Encoders must reproduce, byte for byte, what the real gNB sent.
    real = _fx("setup_response")
    it = real["ies"][IE_SETUP_LIST_SU_RES][1][0]
    tr = _transfer_value(it["pDUSessionResourceSetupResponseTransfer"],
                         "PDUSessionResourceSetupResponseTransfer")["dLQosFlowPerTNLInformation"]
    tnl = tr["uPTransportLayerInformation"][1]
    mine = encode_pdu_session_resource_setup_response(
        real["amf_ue_id"], real["ran_ue_id"], [{
            "psi": it["pDUSessionID"],
            "qfis": [q["qosFlowIdentifier"] for q in tr["associatedQosFlowList"]],
            "teid": bytes(tnl["gTP-TEID"]),
            "ipv4": socket.inet_ntoa(tnl["transportLayerAddress"][0].to_bytes(4, "big"))}])
    assert mine.hex() == _FIXTURES["setup_response"], (mine.hex(), _FIXTURES["setup_response"])

    real = _fx("ics_response")
    it = real["ies"][IE_SETUP_LIST_CXT_RES][1][0]
    tr = _transfer_value(it["pDUSessionResourceSetupResponseTransfer"],
                         "PDUSessionResourceSetupResponseTransfer")["dLQosFlowPerTNLInformation"]
    tnl = tr["uPTransportLayerInformation"][1]
    mine = encode_initial_context_setup_response_sessions(
        real["amf_ue_id"], real["ran_ue_id"], [{
            "psi": it["pDUSessionID"],
            "qfis": [q["qosFlowIdentifier"] for q in tr["associatedQosFlowList"]],
            "teid": bytes(tnl["gTP-TEID"]),
            "ipv4": socket.inet_ntoa(tnl["transportLayerAddress"][0].to_bytes(4, "big"))}])
    assert mine.hex() == _FIXTURES["ics_response"], (mine.hex(), _FIXTURES["ics_response"])

    real = _fx("modify_response")
    mine = encode_pdu_session_resource_modify_response(
        real["amf_ue_id"], real["ran_ue_id"], [{"psi": 6, "add_or_modify": [2]}])
    assert mine.hex() == _FIXTURES["modify_response"], (mine.hex(), _FIXTURES["modify_response"])
    # The field gNB's reply to a RELEASE of QFI 2 is the same message again.
    assert _FIXTURES["modify_release_response_field_gnb"] == _FIXTURES["modify_response"]
    checks += 4

    # Request extractors and NAS parsers on the real requests.
    it = setup_items(_fx("setup"))
    assert it and it[0]["psi"] == 6 and it[0]["flows"] == [{"qfi": 1, "five_qi": 5}], it
    assert it[0]["upf_teid"] == "0001dc00" and it[0]["upf_addr"] == "10.2.110.205", it
    a = parse_dl_nas(it[0]["nas"])
    assert a["sm_type"] == SM_ESTABLISHMENT_ACCEPT and a["psi"] == 6, a
    assert a.get("ue_ipv4") == "10.50.0.6", a
    assert a["rules"][0]["qfi"] == 1 and a["flows"][0]["five_qi"] == 5, a

    it = modify_items(_fx("modify_add"))
    assert it[0]["add"][0]["qfi"] == 2 and it[0]["add"][0]["five_qi"] == 1, it
    assert it[0]["add"][0]["gbr"]["guaranteedFlowBitRateDL"] == 128000 and not it[0]["release"], it
    c = parse_dl_nas(it[0]["nas"])
    assert c["sm_type"] == SM_MODIFICATION_COMMAND and c["pti"] == 0, c
    assert [(r["id"], r["op"], r["qfi"]) for r in c["rules"]] == [(2, "create", 2)], c
    assert [(f["qfi"], f["op"], f["five_qi"]) for f in c["flows"]] == [(2, "create", 1)], c

    it = modify_items(_fx("modify_release"))
    assert [f["qfi"] for f in it[0]["release"]] == [2] and not it[0]["add"], it
    r = parse_dl_nas(it[0]["nas"])
    assert [(x["id"], x["op"]) for x in r["rules"]] == [(2, "delete")], r
    assert [(f["qfi"], f["op"]) for f in r["flows"]] == [(2, "delete")], r
    checks += 3

    # NAS builders against what a real phone sent (inner message, after the
    # security header).
    phone = nas5g.nas_decapsulate(_fx("ul_modification_complete")["nas_pdu"])[2]
    assert build_ul_nas_transport(build_pdu_session_modification_complete(6, 0), 6) == phone,         phone.hex()
    phone = nas5g.nas_decapsulate(_fx("ul_establishment_request")["nas_pdu"])[2]
    assert phone[:4] == bytes([nas5g.EPD_5GMM, 0, nas5g.MT_UL_NAS_TRANSPORT, 1]), phone.hex()
    ln = int.from_bytes(phone[4:6], "big")
    assert phone[6] == EPD_5GSM and phone[9] == SM_ESTABLISHMENT_REQUEST, phone.hex()
    assert phone[6 + ln:6 + ln + 3] == bytes([0x12, 6, 0x81]), phone.hex()   # PSI, initial request
    checks += 2

    print(f"bearer_cycle_5g self-test PASSED ({checks} checks, "
          f"{len(_FIXTURES)} real-message fixtures)")
    return 0


# ===========================================================================
# CLI
# ===========================================================================
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="VoNR QoS-flow add/release/re-add test (core only)")
    p.add_argument("--self-test", action="store_true", help="offline codec check, no core needed")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--amf-port", type=int, default=int(os.getenv("AMF_N2_PORT", "38412")))
    p.add_argument("--pcf-ip", default=os.getenv("PCF_IP", "172.22.1.27"))
    p.add_argument("--pcf-port", type=int, default=int(os.getenv("PCF_PORT", "7777")))
    p.add_argument("--imsi", default=None)
    p.add_argument("--base", type=int, default=900, help="load-subscriber number (IMSI suffix)")
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--sst", type=int, default=1)
    p.add_argument("--sd", type=lambda x: int(x, 0), default=0x000001)
    p.add_argument("--dnn", default="ims")
    p.add_argument("--psi", type=int, default=6)
    p.add_argument("--gnb-ip", default=None, help="address advertised as the gNB N3 endpoint")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _load_fixtures()
    if args.self_test:
        return _self_test()
    res = run_cycle(args.amf_ip, args.pcf_ip, amf_port=args.amf_port, pcf_port=args.pcf_port,
                    imsi=args.imsi, base=args.base, mcc=args.mcc, mnc=args.mnc, tac=args.tac,
                    sst=args.sst, sd=(None if args.sd < 0 else args.sd), dnn=args.dnn,
                    psi=args.psi, gnb_ipv4=args.gnb_ip, timeout=args.timeout)
    print(json.dumps(res) if args.json else json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
