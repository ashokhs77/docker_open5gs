"""
Negative test: the AMF holds a PDU session that the SMF no longer has.

Field case (2026-11-19, Core_side_Nov19_ViNR_03.pcap)
-----------------------------------------------------
The SMF removed a phone's IMS PDU session on its own side (after the gNB's
non-standard QoS-flow release reply), while the AMF kept the SM context.
The phone re-registered and asked for the IMS PDU session again with the same
PSI. The AMF treated it as a duplicate PSI, asked the SMF to release the old
SM context (UpdateSmContext, REL_DUE_TO_DUPLICATE_SESSION_ID), got 404 and
answered with NGAP ErrorIndication (protocol / semantic-error). The phone got
no 5GSM answer, retried every 16 s (T3580) and stayed without IMS until it
deregistered.

Expected behaviour (TS 24.501 5.4.5.2.3): the AMF releases the existing PDU
session and processes the new request. With the AMF fix in
src/amf/nsmf-handler.c the AMF releases the stale context locally and sends
CreateSmContext, so the UE gets a new IMS PDU session.

How the stale context is produced here
--------------------------------------
The SMF container is restarted. SMF sessions live in memory only, so the SMF
loses every SM context while the AMF keeps them - the "SMF loses a session
some other way" case. (The SMF's smContextRef is not exposed anywhere, so a
targeted release over SBI is not possible from outside.)

    !!! Restarting the SMF drops the PDU sessions of EVERY UE on this core. !!!

Steps (see run):
    1. register a test UE and establish its IMS PDU session (PSI 2)
    2. restart the SMF and wait until it is registered in the NRF and PFCP
       associated again
    3. UE sends PDU Session Establishment Request (initial) for the same PSI
       pass: PDUSessionResourceSetupRequest carrying an establishment accept
       fail: NGAP ErrorIndication, a 5GSM/5GMM rejection, or nothing
    4. the new session is really served by the SMF: a voice authorization
       over N5 makes the core add a QoS flow on it

CLI:
    python3 -m ue_sim.stale_sm_context_5g --amf-ip 172.22.1.10 --pcf-ip 172.22.1.27 --json
    python3 -m ue_sim.stale_sm_context_5g --self-test        (offline check)
"""

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from . import keys5g
from . import ngap_client as ngap
from .bearer_cycle_5g import (
    BearerUE, PC_ERROR_INDICATION, REPLY_STANDARD, SM_ESTABLISHMENT_ACCEPT,
    SM_ESTABLISHMENT_REJECT, build_pdu_session_establishment_request,
    build_ul_nas_transport, encode_initial_context_setup_response_sessions,
    encode_pdu_session_resource_setup_response, n5_body, n5_create, n5_delete,
    parse_dl_nas, setup_items,
)
from .ue5g_simulator import LOAD_AMF, LOAD_IMSI_PREFIX, LOAD_K, LOAD_OPC

logger = logging.getLogger(__name__)

IE_CAUSE = 15

OUTCOME_RECOVERED = "recovered"
OUTCOME_ERROR_INDICATION = "error-indication"
OUTCOME_REJECTED = "rejected"
OUTCOME_NO_RESPONSE = "no-response"

# NGAP ErrorIndication the AMF sent for the stuck IMS request in the field
# capture (frame 118): AMF-UE-NGAP-ID 574, RAN-UE-NGAP-ID 1001,
# Cause protocol / semantic-error.
FIELD_ERROR_INDICATION = bytes.fromhex(
    "00094016000003000a400320023e0055400340"
    "03e9000f400168")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


# ===========================================================================
# helpers
# ===========================================================================
def ngap_cause(pdu: Dict[str, Any]) -> str:
    """Cause IE as 'group/value' (e.g. 'protocol/semantic-error')."""
    val = pdu.get("ies", {}).get(IE_CAUSE)
    # Open type values decode as ('Cause', ('protocol', 'semantic-error')).
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[1], tuple):
        val = val[1]
    if isinstance(val, tuple) and len(val) == 2:
        return f"{val[0]}/{val[1]}"
    return str(val) if val is not None else "-"


def classify(pdu: Optional[Dict[str, Any]], psi: int) -> Dict[str, Any]:
    """Map the AMF's answer to a re-requested PSI onto an outcome."""
    if pdu is None:
        return {"outcome": OUTCOME_NO_RESPONSE}
    code = pdu.get("procedure_code")
    if code == PC_ERROR_INDICATION:
        return {"outcome": OUTCOME_ERROR_INDICATION, "cause": ngap_cause(pdu),
                "amf_ue_id": pdu.get("amf_ue_id"), "ran_ue_id": pdu.get("ran_ue_id")}
    if code in (ngap.PC_PDU_SESSION_RESOURCE_SETUP, ngap.PC_INITIAL_CONTEXT_SETUP):
        items = [i for i in setup_items(pdu) if i["psi"] == psi]
        if not items:
            return {"outcome": OUTCOME_REJECTED,
                    "detail": f"{pdu['message']} does not carry PDU session {psi}"}
        nas = parse_dl_nas(items[0]["nas"]) if items[0]["nas"] else {}
        if nas.get("sm_type") == SM_ESTABLISHMENT_ACCEPT and nas.get("ue_ipv4"):
            return {"outcome": OUTCOME_RECOVERED, "item": items[0], "nas": nas}
        return {"outcome": OUTCOME_REJECTED,
                "detail": f"{pdu['message']} without an establishment accept (5GSM 0x{(nas.get('sm_type') or 0):02x})"}
    if code == ngap.PC_DOWNLINK_NAS_TRANSPORT and pdu.get("nas_pdu"):
        nas = parse_dl_nas(pdu["nas_pdu"])
        if nas.get("sm_type") == SM_ESTABLISHMENT_REJECT and nas.get("psi") == psi:
            return {"outcome": OUTCOME_REJECTED,
                    "detail": f"PDU session establishment reject, 5GSM cause {nas.get('sm_cause')}"}
        if nas.get("mm_cause") is not None:
            return {"outcome": OUTCOME_REJECTED,
                    "detail": f"5GSM payload not forwarded, 5GMM cause {nas['mm_cause']}"}
    return {"outcome": None}           # unrelated PDU - keep waiting


def restart_container(name: str, markers: List[str], timeout: float) -> Optional[float]:
    """docker restart ``name`` and wait until every marker appears in its log
    after the restart. Returns seconds taken, or None on timeout/failure."""
    t0 = time.time()
    done = subprocess.run(["docker", "restart", name], capture_output=True, text=True,
                          timeout=timeout + 30)
    if done.returncode:
        logger.error("docker restart %s: %s", name, done.stderr.strip())
        return None
    since = str(int(t0))
    while time.time() - t0 < timeout:
        logs = subprocess.run(["docker", "logs", "--since", since, name],
                              capture_output=True, text=True, timeout=15)
        text = _ANSI.sub("", (logs.stdout or "") + (logs.stderr or ""))
        if all(re.search(m, text, re.I) for m in markers):
            return round(time.time() - t0, 1)
        time.sleep(1.0)
    return None


def _step(results, num, name, status, detail):
    results.append({"step": num, "name": name, "status": status, "detail": detail})
    logger.info("step %s %s: %s - %s", num, status.upper(), name, detail)


class StaleUE(BearerUE):
    """BearerUE that can re-request a PSI and report how the AMF answered."""

    def request_session(self, psi: int, dnn: str, sst: int, sd: Optional[int],
                        timeout: float) -> Dict[str, Any]:
        self._pti = (self._pti % 254) + 1
        self.send_nas(build_ul_nas_transport(
            build_pdu_session_establishment_request(psi, self._pti), psi,
            request_type=1, dnn=dnn, sst=sst, sd=sd))
        deadline = time.monotonic() + timeout
        procedures = (ngap.PC_PDU_SESSION_RESOURCE_SETUP, ngap.PC_INITIAL_CONTEXT_SETUP,
                      PC_ERROR_INDICATION, ngap.PC_DOWNLINK_NAS_TRANSPORT)
        while True:
            remaining = deadline - time.monotonic()
            pdu = self.next_pdu(remaining, procedures) if remaining > 0 else None
            res = classify(pdu, psi)
            res["pti"] = self._pti
            if res["outcome"] is None:
                self.other_pdus.append(pdu["message"])
                continue
            if res["outcome"] == OUTCOME_RECOVERED:
                sessions = [{"psi": psi, "qfis": [f["qfi"] for f in res["item"]["flows"]],
                             "teid": (0x5E570000 + psi).to_bytes(4, "big"),
                             "ipv4": self.gnb_ipv4}]
                enc = (encode_initial_context_setup_response_sessions
                       if pdu["procedure_code"] == ngap.PC_INITIAL_CONTEXT_SETUP
                       else encode_pdu_session_resource_setup_response)
                self.conn._send(enc(self.amf_ue_id, self.ran_ue_id, sessions))
                res["ue_ipv4"] = res["nas"]["ue_ipv4"]
                res["via"] = pdu["message"]
            return res


# ===========================================================================
# the test
# ===========================================================================
def run(amf_ip: str, pcf_ip: str, *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT,
        pcf_port: int = 7777, imsi: Optional[str] = None, base: int = 901,
        mcc: str = "001", mnc: str = "01", tac: int = 1, sst: int = 1,
        sd: Optional[int] = 0x000001, dnn: str = "ims", psi: int = 2,
        gnb_id: int = 0x5E6, gnb_ipv4: Optional[str] = None,
        smf_container: str = "smf", smf_restart_timeout: float = 60.0,
        settle: float = 3.0, timeout: float = 10.0) -> Dict[str, Any]:
    imsi = imsi or f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    pcf_base = f"http://{pcf_ip}:{pcf_port}"
    results: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"ok": False, "imsi": imsi, "psi": psi, "dnn": dnn,
                           "amf": f"{amf_ip}:{amf_port}", "steps": results,
                           "outcome": "not-reached", "retry_outcome": None,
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

    ue = StaleUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF,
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
        out["ue_ipv4_before"] = sess["ue_ipv4"]
        _step(results, 1, "Register UE and establish IMS PDU session", "pass",
              f"PSI {psi} DNN {dnn}: UE {sess['ue_ipv4']} ({sess['via']}, "
              f"AMF-UE-NGAP-ID {ue.amf_ue_id})")
        time.sleep(1.0)

        # ---- 2. SMF loses the session ------------------------------------
        took = restart_container(smf_container, [r"NF registered", r"PFCP associated"],
                                 smf_restart_timeout)
        if took is None:
            _step(results, 2, "SMF restarted (loses every SM context)", "fail",
                  f"'{smf_container}' did not come back (NRF registration + PFCP "
                  f"association) within {smf_restart_timeout:.0f}s")
            return out
        out["smf_restart_seconds"] = took
        time.sleep(settle)
        _step(results, 2, "SMF restarted (loses every SM context)", "pass",
              f"SMF re-registered with the NRF and re-associated PFCP in {took}s; "
              f"the AMF still holds PSI {psi} for this UE")

        # ---- 3. the UE asks for the same PSI again -----------------------
        res = ue.request_session(psi, dnn, sst, sd, timeout)
        out["outcome"] = res["outcome"]
        name = "Re-requested PSI gets a new PDU session (no ErrorIndication)"
        if res["outcome"] == OUTCOME_RECOVERED:
            out["ue_ipv4_after"] = res["ue_ipv4"]
            _step(results, 3, name, "pass",
                  f"AMF released the stale SM context and created a new one: "
                  f"{res['via']} with establishment accept, UE {res['ue_ipv4']} (PTI {res['pti']})")
        else:
            if res["outcome"] == OUTCOME_ERROR_INDICATION:
                # Show that it stays stuck, as the phone did in the field.
                time.sleep(2.0)
                retry = ue.request_session(psi, dnn, sst, sd, timeout)
                out["retry_outcome"] = retry["outcome"]
                detail = (f"AMF answered with NGAP ErrorIndication (cause {res['cause']}, "
                          f"AMF-UE-NGAP-ID {res['amf_ue_id']}) and sent the UE nothing; "
                          f"a retry got: {retry['outcome']}. The AMF lacks the duplicate-PSI "
                          "recovery fix (src/amf/nsmf-handler.c): expect "
                          "'Error Indication [state:19]' in the AMF log and 'Not found "
                          ".../modify' in the SMF log")
            elif res["outcome"] == OUTCOME_REJECTED:
                detail = f"AMF/SMF rejected the request: {res.get('detail')}"
            else:
                detail = f"no answer from the AMF in {timeout:.0f}s; other PDUs: {ue.other_pdus}"
            _step(results, 3, name, "fail", detail)
            return out

        # ---- 4. the new session is served by the SMF ---------------------
        time.sleep(1.0)
        ue_ip = res["ue_ipv4"]
        body = n5_body(ue_ip, gnb_ipv4, f"http://{gnb_ipv4}:7777", "msisdn-" + imsi[-10:])
        code, location, text = n5_create(pcf_base, body)
        name = "New session is served by the SMF (voice QoS flow added)"
        if code != "201" or not location:
            location = ""
            _step(results, 4, name, "fail",
                  f"PCF answered HTTP {code} to the N5 authorization for UE {ue_ip}: {text[:300]}")
            return out
        mod = ue.handle_modify(psi, timeout, REPLY_STANDARD)
        if mod is None or not mod.get("add"):
            _step(results, 4, name, "fail",
                  f"PCF accepted the authorization but the core sent no QoS-flow add for "
                  f"PSI {psi} in {timeout:.0f}s; other PDUs: {ue.other_pdus}")
            return out
        flow = mod["add"][0]
        out["ok"] = True
        _step(results, 4, name, "pass",
              f"N5 authorization added QFI {flow['qfi']} (5QI {flow['five_qi']}) on the new session")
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
# offline self-test
# ===========================================================================
def _self_test() -> int:
    checks = []

    pdu = ngap.decode_pdu(FIELD_ERROR_INDICATION)
    res = classify(pdu, 2)
    checks.append(("field ErrorIndication decodes",
                   pdu["procedure_code"] == PC_ERROR_INDICATION and pdu["message"] == "ErrorIndication"))
    checks.append(("field ErrorIndication classified",
                   res["outcome"] == OUTCOME_ERROR_INDICATION and res["cause"] == "protocol/semantic-error"
                   and res["amf_ue_id"] == 574 and res["ran_ue_id"] == 1001))
    checks.append(("no answer classified", classify(None, 2)["outcome"] == OUTCOME_NO_RESPONSE))

    nas = build_ul_nas_transport(build_pdu_session_establishment_request(2, 7), 2,
                                 request_type=1, dnn="ims", sst=1, sd=1)
    checks.append(("UL NAS transport: PSI 2, initial request, DNN ims",
                   nas[2] == 0x67 and b"\x12\x02\x81" in nas and nas.endswith(b"\x25\x04\x03ims")))

    failed = [n for n, ok in checks if not ok]
    for n, ok in checks:
        print(f"  {'ok ' if ok else 'BAD'} {n}")
    if failed:
        print("self-test FAILED: " + "; ".join(failed))
        return 1
    print(f"self-test PASSED: {len(checks)} checks (ErrorIndication from the field capture)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="AMF holds a PDU session the SMF lost (negative test)")
    p.add_argument("--self-test", action="store_true", help="offline check, no core needed")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--amf-port", type=int, default=int(os.getenv("AMF_N2_PORT", "38412")))
    p.add_argument("--pcf-ip", default=os.getenv("PCF_IP", "172.22.1.27"))
    p.add_argument("--pcf-port", type=int, default=int(os.getenv("PCF_PORT", "7777")))
    p.add_argument("--imsi", default=None)
    p.add_argument("--base", type=int, default=901, help="load-subscriber number (IMSI suffix)")
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--sst", type=int, default=1)
    p.add_argument("--sd", type=lambda x: int(x, 0), default=0x000001)
    p.add_argument("--dnn", default="ims")
    p.add_argument("--psi", type=int, default=2)
    p.add_argument("--gnb-ip", default=None, help="address advertised as the gNB N3 endpoint")
    p.add_argument("--smf-container", default=os.getenv("SMF_CONTAINER", "smf"))
    p.add_argument("--smf-restart-timeout", type=float, default=60.0)
    p.add_argument("--settle", type=float, default=3.0,
                   help="seconds to wait after the SMF is back before the re-request")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.self_test:
        return _self_test()
    res = run(a.amf_ip, a.pcf_ip, amf_port=a.amf_port, pcf_port=a.pcf_port, imsi=a.imsi,
              base=a.base, mcc=a.mcc, mnc=a.mnc, tac=a.tac, sst=a.sst, sd=a.sd,
              dnn=a.dnn, psi=a.psi, gnb_ipv4=a.gnb_ip, smf_container=a.smf_container,
              smf_restart_timeout=a.smf_restart_timeout, settle=a.settle, timeout=a.timeout)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["steps"]:
            print(f"step {s['step']} {s['status'].upper():4} {s['name']}: {s['detail']}")
        print(f"outcome: {res['outcome']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
