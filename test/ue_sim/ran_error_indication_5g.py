"""
NGAP ErrorIndication sent BY THE gNB to the AMF - negative test battery.

TS 38.413 8.7.4: a node sends Error Indication to report an error in a
received message that cannot be reported by a failure message. The standard
does not mandate what the receiver does with it; this test shows what the
AMF does with every kind a gNB can send, and checks the cases where the
answer is not open to interpretation.

open5gs AMF (2.7.7 and 2.8.0, ngap_handle_error_indication): a UE-associated
ErrorIndication whose UE can be found makes the AMF perform a LOCAL release -
the PDU sessions are deactivated at the SMF, the NG context is dropped, and
the UE goes to CM-IDLE; no UEContextReleaseCommand is sent. The UE is looked
up by AMF-UE-NGAP-ID first (any gNB), else by RAN-UE-NGAP-ID on the sending
gNB. One without UE IDs is only logged.

Each scenario registers a fresh test UE on simulated gNB A, sends one
ErrorIndication, then probes the UE context with a PDU Session Establishment
Request on the old NGAP IDs:
    kept     - the AMF serves it (PDUSessionResourceSetupRequest / DL NAS)
    released - the AMF answers ErrorIndication unknown-local-UE-NGAP-ID
A released UE must be able to register again (AMF state stays consistent).

Strict expectations (fail if not met):
    non-UE-associated ErrorIndication           -> UE kept
    unknown AMF-UE-NGAP-ID                       -> UE kept
    UE's IDs sent from ANOTHER gNB               -> UE kept (the IDs are not
                                                    that gNB's; acting on them
                                                    lets one gNB drop another
                                                    gNB's UEs)
    AMF alive afterwards, new NG Setup accepted
Reported (pass when the core stays consistent, detail says what it did):
    valid IDs with each Cause group, without Cause, RAN-UE-NGAP-ID only,
    mismatched RAN-UE-NGAP-ID

CLI:
    python3 -m ue_sim.ran_error_indication_5g --amf-ip 172.22.1.10 --json
    python3 -m ue_sim.ran_error_indication_5g --self-test
"""

import argparse
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from . import keys5g
from . import ngap_client as ngap
from .bearer_cycle_5g import (
    BearerUE, PC_ERROR_INDICATION, SM_ESTABLISHMENT_ACCEPT, SM_ESTABLISHMENT_REJECT,
    build_pdu_session_establishment_request, build_ul_nas_transport,
    encode_pdu_session_resource_setup_response, parse_dl_nas, setup_items,
)
from .ue5g_simulator import LOAD_AMF, LOAD_IMSI_PREFIX, LOAD_K, LOAD_OPC

logger = logging.getLogger(__name__)

IE_CAUSE = 15
KEPT, RELEASED, UNCLEAR = "kept", "released", "unclear"
STRICT_KEPT, REPORT = "kept", "report"

# (key, title, ids, cause, expectation)
#   ids:   "none" | "valid" | "unknown-amf" | "ran-only" | "wrong-ran" | "other-gnb"
#   cause: (group, value) or None (Cause IE omitted)
SCENARIOS: List[Tuple[str, str, str, Optional[Tuple[str, str]], str]] = [
    ("non_ue", "Non-UE-associated (no UE IDs), protocol/transfer-syntax-error",
     "none", ("protocol", "transfer-syntax-error"), STRICT_KEPT),
    ("radio_lost", "Valid UE IDs, radioNetwork/radio-connection-with-ue-lost",
     "valid", ("radioNetwork", "radio-connection-with-ue-lost"), REPORT),
    ("transport", "Valid UE IDs, transport/transport-resource-unavailable",
     "valid", ("transport", "transport-resource-unavailable"), REPORT),
    ("nas", "Valid UE IDs, nas/normal-release",
     "valid", ("nas", "normal-release"), REPORT),
    ("protocol", "Valid UE IDs, protocol/semantic-error",
     "valid", ("protocol", "semantic-error"), REPORT),
    ("abstract_syntax", "Valid UE IDs, protocol/abstract-syntax-error-falsely-constructed-message",
     "valid", ("protocol", "abstract-syntax-error-falsely-constructed-message"), REPORT),
    ("misc", "Valid UE IDs, misc/unspecified",
     "valid", ("misc", "unspecified"), REPORT),
    ("no_cause", "Valid UE IDs, Cause IE omitted",
     "valid", None, REPORT),
    ("unknown_amf_id", "Unknown AMF-UE-NGAP-ID, radioNetwork/unknown-local-UE-NGAP-ID",
     "unknown-amf", ("radioNetwork", "unknown-local-UE-NGAP-ID"), STRICT_KEPT),
    ("ran_id_only", "RAN-UE-NGAP-ID only, radioNetwork/unspecified",
     "ran-only", ("radioNetwork", "unspecified"), REPORT),
    ("wrong_ran_id", "UE's AMF-UE-NGAP-ID with a wrong RAN-UE-NGAP-ID, "
     "radioNetwork/unknown-local-UE-NGAP-ID",
     "wrong-ran", ("radioNetwork", "unknown-local-UE-NGAP-ID"), REPORT),
    ("other_gnb", "UE's IDs sent from ANOTHER gNB, radioNetwork/radio-connection-with-ue-lost",
     "other-gnb", ("radioNetwork", "radio-connection-with-ue-lost"), STRICT_KEPT),
]


# ===========================================================================
# codec
# ===========================================================================
@ngap._serialized_ngap_codec
def encode_error_indication(amf_ue_id: Optional[int], ran_ue_id: Optional[int],
                            cause: Optional[Tuple[str, str]]) -> bytes:
    """gNB -> AMF ErrorIndication (TS 38.413 9.2.7.1); every IE is optional."""
    pdu = ngap._get_pdu_cls()
    ies = []
    if amf_ue_id is not None:
        ies.append(ngap._ie(ngap.IE_AMF_UE_NGAP_ID, "ignore", "AMF-UE-NGAP-ID", int(amf_ue_id)))
    if ran_ue_id is not None:
        ies.append(ngap._ie(ngap.IE_RAN_UE_NGAP_ID, "ignore", "RAN-UE-NGAP-ID", int(ran_ue_id)))
    if cause is not None:
        ies.append(ngap._ie(IE_CAUSE, "ignore", "Cause", cause))
    pdu.set_val(("initiatingMessage", {
        "procedureCode": PC_ERROR_INDICATION,
        "criticality": "ignore",
        "value": ("ErrorIndication", {"protocolIEs": ies}),
    }))
    return pdu.to_aper()


def ngap_cause(pdu: Dict[str, Any]) -> str:
    val = pdu.get("ies", {}).get(IE_CAUSE)
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[1], tuple):
        val = val[1]
    if isinstance(val, tuple) and len(val) == 2:
        return f"{val[0]}/{val[1]}"
    return "-" if val is None else str(val)


def classify_probe(pdu: Optional[Dict[str, Any]], psi: int) -> Tuple[str, str]:
    """Answer to the probe PDU Session Establishment Request -> (handling, detail)."""
    if pdu is None:
        return UNCLEAR, "no answer to the probe"
    code = pdu.get("procedure_code")
    if code == PC_ERROR_INDICATION:
        cause = ngap_cause(pdu)
        if "unknown-local-UE-NGAP-ID" in cause:
            return RELEASED, f"AMF answered the probe with ErrorIndication ({cause})"
        return UNCLEAR, f"AMF answered the probe with ErrorIndication ({cause})"
    if code == ngap.PC_PDU_SESSION_RESOURCE_SETUP:
        items = [i for i in setup_items(pdu) if i["psi"] == psi]
        nas = parse_dl_nas(items[0]["nas"]) if items and items[0]["nas"] else {}
        if nas.get("sm_type") == SM_ESTABLISHMENT_ACCEPT:
            return KEPT, f"AMF served the probe (PDU session {psi} established)"
        return KEPT, f"AMF served the probe ({pdu['message']})"
    if code == ngap.PC_DOWNLINK_NAS_TRANSPORT:
        nas = parse_dl_nas(pdu.get("nas_pdu") or b"")
        what = "5GSM reject" if nas.get("sm_type") == SM_ESTABLISHMENT_REJECT else "DL NAS"
        return KEPT, f"AMF answered the probe over NAS ({what})"
    if code == ngap.PC_UE_CONTEXT_RELEASE:
        return RELEASED, "AMF sent UEContextReleaseCommand"
    return UNCLEAR, f"unexpected answer {pdu.get('message')}"


# ===========================================================================
# helpers
# ===========================================================================
def _connect(amf_ip, amf_port, mcc, mnc, tac, sst, sd, gnb_id, timeout):
    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=gnb_id,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if conn.connect() and conn.ng_setup():
        return conn
    conn.close()
    return None


def _drain(ue: BearerUE, seconds: float) -> List[str]:
    """Collect what the AMF sends to this UE right after the ErrorIndication."""
    seen, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        pdu = ue.conn.wait_for(ue.ran_ue_id, max(0.05, end - time.monotonic()))
        if pdu is None:
            break
        seen.append(pdu["message"])
        if pdu["procedure_code"] == ngap.PC_UE_CONTEXT_RELEASE:
            from .bearer_cycle_5g import encode_ue_context_release_complete
            ue.conn._send(encode_ue_context_release_complete(ue.amf_ue_id, ue.ran_ue_id))
    return seen


def _probe(ue: BearerUE, psi: int, dnn: str, sst: int, sd: Optional[int],
           timeout: float) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    ue._pti = (ue._pti % 254) + 1
    ue.send_nas(build_ul_nas_transport(
        build_pdu_session_establishment_request(psi, ue._pti), psi,
        request_type=1, dnn=dnn, sst=sst, sd=sd))
    pdu = ue.next_pdu(timeout, (ngap.PC_PDU_SESSION_RESOURCE_SETUP, PC_ERROR_INDICATION,
                                ngap.PC_DOWNLINK_NAS_TRANSPORT, ngap.PC_UE_CONTEXT_RELEASE))
    handling, detail = classify_probe(pdu, psi)
    if pdu is not None and pdu["procedure_code"] == ngap.PC_PDU_SESSION_RESOURCE_SETUP:
        items = [i for i in setup_items(pdu) if i["psi"] == psi]
        if items:
            ue.conn._send(encode_pdu_session_resource_setup_response(
                ue.amf_ue_id, ue.ran_ue_id,
                [{"psi": psi, "qfis": [f["qfi"] for f in items[0]["flows"]],
                  "teid": (0x5E580000 + psi).to_bytes(4, "big"), "ipv4": ue.gnb_ipv4}]))
    return handling, detail, pdu


def amf_container_state(name: str = "amf") -> Dict[str, Any]:
    import subprocess
    try:
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}} {{.RestartCount}} {{.State.StartedAt}}", name],
                             capture_output=True, text=True, timeout=10).stdout.split()
        return {"running": out[0] == "true", "restarts": int(out[1]), "started": out[2]}
    except Exception:
        return {}


# ===========================================================================
# the test
# ===========================================================================
def run(amf_ip: str, *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT, base: int = 910,
        mcc: str = "001", mnc: str = "01", tac: int = 1, sst: int = 1,
        sd: Optional[int] = 0x000001, dnn: str = "internet", psi: int = 1,
        gnb_a: int = 0x5E7, gnb_b: int = 0x5E8, timeout: float = 8.0,
        only: Optional[List[str]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ok": False, "amf": f"{amf_ip}:{amf_port}", "scenarios": [],
                           "health": {}, "amf_before": amf_container_state()}
    conn_a = _connect(amf_ip, amf_port, mcc, mnc, tac, sst, sd, gnb_a, timeout)
    if conn_a is None:
        out["error"] = f"cannot set up simulated gNB A towards AMF {amf_ip}:{amf_port}"
        return out
    conn_b = None
    try:
        gnb_ipv4 = conn_a._sock.getsockname()[0]
    except Exception:
        gnb_ipv4 = os.getenv("LOCAL_IP", "172.22.1.200")

    try:
        for idx, (key, title, ids, cause, expect) in enumerate(SCENARIOS):
            if only and key not in only:
                continue
            imsi = f"{LOAD_IMSI_PREFIX}{str(base + idx).zfill(10)}"
            sc: Dict[str, Any] = {"key": key, "title": title, "imsi": imsi, "expect": expect,
                                  "status": "fail", "handling": UNCLEAR}
            out["scenarios"].append(sc)
            ue = BearerUE(imsi, conn_a, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF,
                          mcc=mcc, mnc=mnc, sst=sst, sd=sd, gnb_ipv4=gnb_ipv4)
            reg = ue.register(timeout)
            if not reg.success:
                sc["detail"] = f"test UE registration failed at {reg.stage}: {reg.error}"
                continue
            time.sleep(0.3)

            # ---- send the ErrorIndication -------------------------------
            sender = conn_a
            amf_id, ran_id = ue.amf_ue_id, ue.ran_ue_id
            if ids == "none":
                amf_id = ran_id = None
            elif ids == "unknown-amf":
                amf_id = (ue.amf_ue_id or 0) + 900000
            elif ids == "ran-only":
                amf_id = None
            elif ids == "wrong-ran":
                ran_id = (ue.ran_ue_id or 0) + 5000
            elif ids == "other-gnb":
                if conn_b is None:
                    conn_b = _connect(amf_ip, amf_port, mcc, mnc, tac, sst, sd, gnb_b, timeout)
                if conn_b is None:
                    sc["detail"] = "cannot set up the second simulated gNB"
                    ue.deregister()
                    continue
                sender = conn_b
            sc["sent"] = {"amf_ue_ngap_id": amf_id, "ran_ue_ngap_id": ran_id,
                          "cause": "/".join(cause) if cause else None,
                          "from": "gNB B" if sender is conn_b else "gNB A",
                          "ue_ids": [ue.amf_ue_id, ue.ran_ue_id]}
            sender._send(encode_error_indication(amf_id, ran_id, cause))
            sc["amf_sent_after"] = _drain(ue, 1.0)

            # ---- probe the UE context -----------------------------------
            handling, pdetail, _ = _probe(ue, psi, dnn, sst, sd, timeout)
            sc["handling"] = handling
            detail = pdetail
            if sc["amf_sent_after"]:
                detail += f"; AMF sent right after the ErrorIndication: {sc['amf_sent_after']}"

            # ---- consistency: a released UE must register again --------
            if handling == RELEASED:
                again = ue.register(timeout)
                sc["reregistered"] = bool(again.success)
                detail += ("; UE registered again fine" if again.success
                           else f"; UE could NOT register again ({again.stage}: {again.error})")

            if handling == UNCLEAR:
                sc["status"] = "fail"
            elif expect == STRICT_KEPT:
                sc["status"] = "pass" if handling == KEPT else "fail"
                if handling != KEPT:
                    detail = "AMF released a UE it should not have: " + detail
            else:   # REPORT
                consistent = handling == KEPT or sc.get("reregistered", False)
                sc["status"] = "pass" if consistent else "fail"
                detail = (("AMF performed a local release (UE to CM-IDLE)" if handling == RELEASED
                           else "AMF ignored it (UE context kept)") + ": " + detail)
            sc["detail"] = detail
            ue.deregister()
            time.sleep(0.3)

        # ---- AMF health after the battery -------------------------------
        after = amf_container_state()
        conn_c = _connect(amf_ip, amf_port, mcc, mnc, tac, sst, sd, gnb_b + 1, timeout)
        out["health"] = {
            "amf_running": after.get("running", None),
            "amf_restarted": (bool(out["amf_before"]) and bool(after)
                              and (after.get("restarts") != out["amf_before"].get("restarts")
                                   or after.get("started") != out["amf_before"].get("started"))),
            "ng_setup_after": conn_c is not None,
        }
        if conn_c:
            conn_c.close()
        out["ok"] = all(s["status"] == "pass" for s in out["scenarios"]) and \
            out["health"]["ng_setup_after"] and not out["health"]["amf_restarted"]
        return out
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    finally:
        conn_a.close()
        if conn_b:
            conn_b.close()


# ===========================================================================
# offline self-test
# ===========================================================================
def _self_test() -> int:
    checks = []
    for key, title, ids, cause, _ in SCENARIOS:
        amf_id = None if ids in ("none", "ran-only") else 574
        ran_id = None if ids == "none" else 1001
        try:
            raw = encode_error_indication(amf_id, ran_id, cause)
            dec = ngap.decode_pdu(raw)
            ok = (dec["procedure_code"] == PC_ERROR_INDICATION
                  and dec.get("amf_ue_id") == amf_id and dec.get("ran_ue_id") == ran_id
                  and ngap_cause(dec) == ("/".join(cause) if cause else "-"))
        except Exception as e:
            ok = False
            title += f" ({e})"
        checks.append((f"encode/decode: {title}", ok))
    # The AMF's own ErrorIndication from the field capture (frame 118) and the
    # probe classifier.
    field = ngap.decode_pdu(bytes.fromhex("00094016000003000a400320023e005540034003e9000f400168"))
    checks.append(("field ErrorIndication decodes", ngap_cause(field) == "protocol/semantic-error"))
    released = ngap.decode_pdu(encode_error_indication(574, 1001, ("radioNetwork", "unknown-local-UE-NGAP-ID")))
    checks.append(("probe classifier: unknown-local -> released", classify_probe(released, 1)[0] == RELEASED))
    checks.append(("probe classifier: silence -> unclear", classify_probe(None, 1)[0] == UNCLEAR))
    failed = [n for n, ok in checks if not ok]
    for n, ok in checks:
        print(f"  {'ok ' if ok else 'BAD'} {n}")
    if failed:
        print("self-test FAILED: " + "; ".join(failed))
        return 1
    print(f"self-test PASSED: {len(checks)} checks ({len(SCENARIOS)} ErrorIndication variants encoded)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="gNB -> AMF NGAP ErrorIndication battery (negative)")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--amf-port", type=int, default=int(os.getenv("AMF_N2_PORT", "38412")))
    p.add_argument("--base", type=int, default=910, help="first load-subscriber number")
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--sst", type=int, default=1)
    p.add_argument("--sd", type=lambda x: int(x, 0), default=0x000001)
    p.add_argument("--dnn", default="internet", help="DNN of the probe PDU session")
    p.add_argument("--timeout", type=float, default=8.0)
    p.add_argument("--only", default="", help="comma-separated scenario keys")
    p.add_argument("--list", action="store_true", help="list scenario keys")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.list:
        for key, title, _, _, expect in SCENARIOS:
            print(f"{key:16} [{expect:6}] {title}")
        return 0
    if a.self_test:
        return _self_test()
    res = run(a.amf_ip, amf_port=a.amf_port, base=a.base, mcc=a.mcc, mnc=a.mnc, tac=a.tac,
              sst=a.sst, sd=a.sd, dnn=a.dnn, timeout=a.timeout,
              only=[k for k in a.only.split(",") if k] or None)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["scenarios"]:
            print(f"{s['status'].upper():4} {s['key']:16} {s['handling']:9} {s.get('detail', '')}")
        print(f"health: {res.get('health')}  {res.get('error', '')}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
