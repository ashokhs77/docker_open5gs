"""
S1AP ErrorIndication sent BY THE eNB to the MME - negative test battery.

TS 36.413 8.7.5: a node sends Error Indication to report an error in a
received message that cannot be reported by a failure message. The standard
does not mandate what the receiver does with it; this test shows what the
MME does with every kind an eNB can send.

open5gs MME (2.7.7 and 2.8.0): S1AP ErrorIndication is not handled at all
(src/mme/s1ap-sm.c: "case S1AP_ProcedureCode_id_ErrorIndication: /* TODO */").
So the expected handling today is "ignored, UE context kept" for every
variant - unlike the 5G AMF, which performs a local release for a
UE-associated ErrorIndication. A UE whose eNB reported
radio-connection-with-ue-lost therefore stays ECM-CONNECTED in the MME until
something else (UEContextReleaseRequest, S1 reset, SCTP loss) releases it.

Each scenario attaches a test UE, sends one ErrorIndication from its eNB, then
probes the UE context with a NAS Detach Request (normal, not switch-off) on the
old S1AP IDs:
    kept     - the MME processes it (Detach Accept / UEContextReleaseCommand)
    released - the MME answers ErrorIndication (unknown MME/eNB UE S1AP ID)

Strict expectations (fail if not met):
    non-UE-associated ErrorIndication           -> UE kept
    unknown MME-UE-S1AP-ID                       -> UE kept
    UE's IDs sent from ANOTHER eNB               -> UE kept
    MME alive afterwards, new S1 Setup accepted
Reported (pass when the MME stays consistent, detail says what it did):
    valid IDs with each Cause group, without Cause, eNB-UE-S1AP-ID only,
    mismatched eNB-UE-S1AP-ID

CLI:
    python3 -m ue_sim.ran_error_indication_4g --json
    python3 -m ue_sim.ran_error_indication_4g --self-test
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .s1ap_client import (S1APClient, S1APDecoder, S1APEncoder, S1APProcedureCode,
                          _serialized_s1ap_codec)

logger = logging.getLogger(__name__)

PC_ERROR_INDICATION = int(S1APProcedureCode.ERROR_INDICATION)          # 15
PC_DL_NAS = int(S1APProcedureCode.DOWNLINK_NAS_TRANSPORT)             # 11
PC_UE_CONTEXT_RELEASE = int(S1APProcedureCode.UE_CONTEXT_RELEASE_COMMAND)  # 23
IE_MME_UE_S1AP_ID, IE_ENB_UE_S1AP_ID, IE_CAUSE = 0, 8, 2

KEPT, RELEASED, UNCLEAR = "kept", "released", "unclear"
STRICT_KEPT, REPORT = "kept", "report"

# (key, title, ids, cause, expectation) - same matrix as the 5G battery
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
    ("unknown_mme_id", "Unknown MME-UE-S1AP-ID, radioNetwork/unknown-mme-ue-s1ap-id",
     "unknown-mme", ("radioNetwork", "unknown-mme-ue-s1ap-id"), STRICT_KEPT),
    ("enb_id_only", "eNB-UE-S1AP-ID only, radioNetwork/unspecified",
     "enb-only", ("radioNetwork", "unspecified"), REPORT),
    ("wrong_enb_id", "UE's MME-UE-S1AP-ID with a wrong eNB-UE-S1AP-ID, "
     "radioNetwork/unknown-enb-ue-s1ap-id",
     "wrong-enb", ("radioNetwork", "unknown-enb-ue-s1ap-id"), REPORT),
    ("other_enb", "UE's IDs sent from ANOTHER eNB, radioNetwork/radio-connection-with-ue-lost",
     "other-enb", ("radioNetwork", "radio-connection-with-ue-lost"), STRICT_KEPT),
]


# ===========================================================================
# codec
# ===========================================================================
@_serialized_s1ap_codec
def encode_error_indication(mme_ue_id: Optional[int], enb_ue_id: Optional[int],
                            cause: Optional[Tuple[str, str]]) -> bytes:
    """eNB -> MME ErrorIndication (TS 36.413 9.1.10.2); every IE is optional."""
    if not S1APEncoder._init_pycrate():
        raise RuntimeError("pycrate S1AP is required for ErrorIndication")
    ies = []
    if mme_ue_id is not None:
        ies.append({"id": IE_MME_UE_S1AP_ID, "criticality": "ignore",
                    "value": ("MME-UE-S1AP-ID", int(mme_ue_id))})
    if enb_ue_id is not None:
        ies.append({"id": IE_ENB_UE_S1AP_ID, "criticality": "ignore",
                    "value": ("ENB-UE-S1AP-ID", int(enb_ue_id))})
    if cause is not None:
        ies.append({"id": IE_CAUSE, "criticality": "ignore", "value": ("Cause", cause)})
    pdu = S1APEncoder._get_pdu()
    pdu.set_val(("initiatingMessage", {
        "procedureCode": PC_ERROR_INDICATION, "criticality": "ignore",
        "value": ("ErrorIndication", {"protocolIEs": ies})}))
    return pdu.to_aper()


@_serialized_s1ap_codec
def decode_raw(data: bytes) -> Dict[str, Any]:
    """Minimal pycrate decode: procedure, message name, IDs, cause."""
    S1APEncoder._init_pycrate()
    pdu = S1APEncoder._get_pdu()
    pdu.from_aper(data)
    kind, body = pdu.get_val()
    name, val = body["value"]
    out: Dict[str, Any] = {"pdu_type": kind, "procedure_code": body["procedureCode"],
                           "message": name, "cause": "-"}
    for ie in val.get("protocolIEs", []):
        v = ie["value"][1]
        if ie["id"] == IE_MME_UE_S1AP_ID:
            out["mme_ue_id"] = v
        elif ie["id"] == IE_ENB_UE_S1AP_ID:
            out["enb_ue_id"] = v
        elif ie["id"] == IE_CAUSE and isinstance(v, tuple):
            out["cause"] = f"{v[0]}/{v[1]}"
    return out


def classify_probe(pdus: List[Dict[str, Any]]) -> Tuple[str, str]:
    """MME answers to the probe Detach Request -> (handling, detail)."""
    if not pdus:
        return UNCLEAR, "no answer to the probe Detach Request"
    names = [p["message"] for p in pdus]
    for p in pdus:
        if p["procedure_code"] == PC_ERROR_INDICATION:
            return RELEASED, f"MME answered the probe with ErrorIndication ({p['cause']})"
    if any(p["procedure_code"] in (PC_DL_NAS, PC_UE_CONTEXT_RELEASE) for p in pdus):
        return KEPT, f"MME processed the probe Detach Request ({', '.join(names)})"
    return UNCLEAR, f"unexpected answer {names}"


# ===========================================================================
# helpers
# ===========================================================================
def _new_s1(enb_id: int) -> Optional[S1APClient]:
    """Standalone S1 association with its own eNB ID (Config.ENB_ID is read
    at S1 Setup time, so it is swapped only around that call)."""
    saved = Config.ENB_ID
    Config.ENB_ID = enb_id
    try:
        c = S1APClient()
        if c.connect() and c.s1_setup():
            return c
        c.disconnect()
        return None
    finally:
        Config.ENB_ID = saved


def _collect(s1: S1APClient, seconds: float) -> List[Dict[str, Any]]:
    seen, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        data = s1._receive(max(0.1, end - time.monotonic()))
        if not data:
            break
        try:
            seen.append(decode_raw(data))
        except Exception as e:
            seen.append({"procedure_code": -1, "message": f"undecodable ({e})", "cause": "-"})
    return seen


def mme_container_state(name: str = "mme") -> Dict[str, Any]:
    try:
        out = subprocess.run(["docker", "inspect", "-f",
                              "{{.State.Running}} {{.RestartCount}} {{.State.StartedAt}}", name],
                             capture_output=True, text=True, timeout=10).stdout.split()
        return {"running": out[0] == "true", "restarts": int(out[1]), "started": out[2]}
    except Exception:
        return {}


# ===========================================================================
# the test
# ===========================================================================
def run(subscriber_index: int = 0, other_enb_offset: int = 0x111,
        only: Optional[List[str]] = None) -> Dict[str, Any]:
    from .ue_simulator import UESimulator
    subs = Config.default_subscribers()
    sub = subs[subscriber_index % len(subs)]
    out: Dict[str, Any] = {"ok": False, "mme": f"{Config.MME_IP}:{Config.MME_PORT}",
                           "imsi": sub.imsi, "scenarios": [], "health": {},
                           "mme_before": mme_container_state()}
    try:
        for key, title, ids, cause, expect in SCENARIOS:
            if only and key not in only:
                continue
            sc: Dict[str, Any] = {"key": key, "title": title, "expect": expect,
                                  "status": "fail", "handling": UNCLEAR}
            out["scenarios"].append(sc)
            ue = UESimulator(imsi=sub.imsi, ki=sub.ki, opc=sub.opc, msisdn=sub.msisdn,
                             imei_sv=sub.imei_sv)
            if not ue.attach():
                sc["detail"] = (f"test UE attach failed at {ue.metrics.error_stage}: "
                                f"{ue.metrics.error_message}")
                try:
                    ue._s1ap.disconnect()
                except Exception:
                    pass
                continue
            s1 = ue._s1ap
            time.sleep(0.5)
            _collect(s1, 0.3)                          # drop leftovers of the attach

            mme_id, enb_id = s1.mme_ue_id, s1.enb_ue_id
            sender, other = s1, None
            if ids == "none":
                mme_id = enb_id = None
            elif ids == "unknown-mme":
                mme_id = (s1.mme_ue_id or 0) + 900000
            elif ids == "enb-only":
                mme_id = None
            elif ids == "wrong-enb":
                enb_id = (s1.enb_ue_id or 0) + 5000
            elif ids == "other-enb":
                other = _new_s1((Config.ENB_ID + other_enb_offset) & 0xFFFFF)
                if other is None:
                    sc["detail"] = "cannot set up the second simulated eNB"
                    s1.disconnect()
                    continue
                sender = other
            sc["sent"] = {"mme_ue_s1ap_id": mme_id, "enb_ue_s1ap_id": enb_id,
                          "cause": "/".join(cause) if cause else None,
                          "from": "eNB B" if other else "eNB A",
                          "ue_ids": [s1.mme_ue_id, s1.enb_ue_id]}
            sender._send(encode_error_indication(mme_id, enb_id, cause))
            after = _collect(s1, 1.0)
            sc["mme_sent_after"] = [p["message"] for p in after]

            # ---- probe: normal Detach Request on the old S1AP IDs --------
            s1.send_nas(ue._nas.build_detach_request(switch_off=False))
            answers = _collect(s1, 4.0)
            handling, detail = classify_probe(answers)
            sc["handling"] = handling
            if sc["mme_sent_after"]:
                detail += f"; MME sent right after the ErrorIndication: {sc['mme_sent_after']}"

            if handling == UNCLEAR:
                sc["status"] = "fail"
            elif expect == STRICT_KEPT:
                sc["status"] = "pass" if handling == KEPT else "fail"
                if handling != KEPT:
                    detail = "MME released a UE it should not have: " + detail
            else:
                sc["status"] = "pass"
                detail = (("MME released the UE context" if handling == RELEASED
                           else "MME ignored it (UE context kept)") + ": " + detail)
            sc["detail"] = detail
            # Leaving the association removes the eNB and anything left of the UE.
            if other:
                other.disconnect()
            s1.disconnect()
            time.sleep(0.5)

        after = mme_container_state()
        probe = _new_s1((Config.ENB_ID + other_enb_offset + 1) & 0xFFFFF)
        out["health"] = {
            "mme_running": after.get("running", None),
            "mme_restarted": (bool(out["mme_before"]) and bool(after)
                              and (after.get("restarts") != out["mme_before"].get("restarts")
                                   or after.get("started") != out["mme_before"].get("started"))),
            "s1_setup_after": probe is not None,
        }
        if probe:
            probe.disconnect()
        out["ok"] = all(s["status"] == "pass" for s in out["scenarios"]) and \
            out["health"]["s1_setup_after"] and not out["health"]["mme_restarted"]
        return out
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out


# ===========================================================================
# offline self-test
# ===========================================================================
def _self_test() -> int:
    checks = []
    for key, title, ids, cause, _ in SCENARIOS:
        mme_id = None if ids in ("none", "enb-only") else 7
        enb_id = None if ids == "none" else 1
        try:
            dec = decode_raw(encode_error_indication(mme_id, enb_id, cause))
            ok = (dec["procedure_code"] == PC_ERROR_INDICATION and dec["message"] == "ErrorIndication"
                  and dec.get("mme_ue_id") == mme_id and dec.get("enb_ue_id") == enb_id
                  and dec["cause"] == ("/".join(cause) if cause else "-"))
        except Exception as e:
            ok = False
            title += f" ({e})"
        checks.append((f"encode/decode: {title}", ok))
    ei = decode_raw(encode_error_indication(7, 1, ("radioNetwork", "unknown-mme-ue-s1ap-id")))
    checks.append(("probe classifier: ErrorIndication -> released", classify_probe([ei])[0] == RELEASED))
    checks.append(("probe classifier: silence -> unclear", classify_probe([])[0] == UNCLEAR))
    failed = [n for n, ok in checks if not ok]
    for n, ok in checks:
        print(f"  {'ok ' if ok else 'BAD'} {n}")
    if failed:
        print("self-test FAILED: " + "; ".join(failed))
        return 1
    print(f"self-test PASSED: {len(checks)} checks ({len(SCENARIOS)} ErrorIndication variants encoded)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="eNB -> MME S1AP ErrorIndication battery (negative)")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--subscriber", type=int, default=0, help="index into Config.default_subscribers()")
    p.add_argument("--only", default="", help="comma-separated scenario keys")
    p.add_argument("--list", action="store_true")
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
    res = run(a.subscriber, only=[k for k in a.only.split(",") if k] or None)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["scenarios"]:
            print(f"{s['status'].upper():4} {s['key']:16} {s['handling']:9} {s.get('detail', '')}")
        print(f"health: {res.get('health')}  {res.get('error', '')}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
