"""
Audio -> video upgrade: QoS signalling the core sends (5G core only).

Field faults this replays (Nov 2026, real gNB, N5_MEDIA_QOS=1):
  * ViNR / upgrade: the SMF re-sent the EXISTING audio QoS rule and QoS flow
    as "Create new" next to the new video one, once with 0 packet filters,
    once with filters 5-8 on top of the stale 1-4 (rtpengine had moved the
    audio leg); the unchanged audio QFI was also re-sent to the RAN. One UE
    dropped off the radio right after.
  * Packet filter identifiers restarted at 1 in every QoS rule, so the video
    rule reused the audio rule's IDs and the default rule's ID 1. UEs that key
    filters by ID within the PDU session lost their IMS uplink filter.

The test plays the P-CSCF on N5 (same bodies, POST / PATCH merge-patch /
delete) and the gNB + UE on N2/N1 (simulated, answers every request), and
checks every PDU Session Modification it receives against the spec:

  TS 24.501 9.11.4.13 QoS rules / 9.11.4.12 QoS flow descriptions:
    - an existing rule / flow is never sent as "Create new"
    - a dedicated rule is never created without packet filters
    - a rule whose flows changed is "modify ... replace all packet filters"
    - packet filter IDs unique across all QoS rules of the PDU session
      (the default rule's match-all filter is ID 1)
  TS 23.502 4.3.3.2 / TS 38.413 9.3.4.3:
    - the RAN gets new QoS flows, not existing flows whose QoS is unchanged

Steps:
  1 UE registers, IMS PDU session established
  2 Audio call (N5 create): one voice QoS flow, rule created with filters
  3 Upgrade to video, audio unchanged (N5 PATCH): only the video flow is new
  4 Call end (N5 delete): both flows released
  5 Second audio call: filter IDs still unique, never 1
  6 Upgrade to video with the audio leg on new ports: audio rule REPLACED,
    video created, RAN gets only the video flow
  7 Call end: both flows released
  8 Repeated audio+upgrade+end cycles stay valid (no ID clash or overflow)
  9 Voice+video call, then the UE asks to delete BOTH rules in one PDU SESSION
    MODIFICATION REQUEST (5GSM cause #83, TS 24.501 6.3.2.4 / 6.4.2): both
    flows released with the UE's PTI, PDU session kept
 10 A request the SMF must reject (delete the default rule) gets PDU SESSION
    MODIFICATION REJECT and the PDU session still works (next call gets QoS)
 11 SMF log for the test UE has no QoS errors

Field fault behind 9/10 (30 Nov 2026, disaggregated gNB): a UE lost the radio
before an end-of-call delete reached it, then asked to delete rules 2 and 3
when the next call re-created them. The SMF accepted only one QoS flow per UE
request, rejected it (#96) and cleared the PDU session internally (no PFCP,
AMF or UE notice): every later request got 404 and the UE lost IMS.

CLI:
    python3 -m ue_sim.video_upgrade_5g --json
    python3 -m ue_sim.video_upgrade_5g --self-test
"""

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from . import keys5g
from . import ngap_client as ngap
from .bearer_cycle_5g import (BearerUE, REPLY_STANDARD, SM_MODIFICATION_REJECT,
                              build_pdu_session_modification_request,
                              build_ul_nas_transport, n5_body, n5_create,
                              n5_delete, parse_dl_nas, parse_qos_rules)
from .ue5g_simulator import LOAD_AMF, LOAD_IMSI_PREFIX, LOAD_K, LOAD_OPC

logger = logging.getLogger(__name__)

DEFAULT_RULE_PF_ID = 1          # gsm_encode_default_qos_rule(): match-all filter


# ===========================================================================
# N5 bodies and transport (what the P-CSCF sends)
# ===========================================================================
def av_body(ue_ip: str, peer_ip: str, notify: str, gpsi: str, *,
            audio_peer_port: int, audio_ue_port: int = 50000,
            video_peer_port: Optional[int] = None,
            video_ue_port: int = 53000) -> Dict[str, Any]:
    """Audio media component, plus a video one when ``video_peer_port``."""
    body = n5_body(ue_ip, peer_ip, notify, gpsi, ue_port=audio_ue_port,
                   peer_port=audio_peer_port, kbps=128)
    if video_peer_port is not None:
        body["ascReqData"]["medComponents"]["1"] = {
            "medCompN": 2, "medType": "VIDEO",
            "codecs": ["downlink\n0\n", "uplink\n0\n"],
            "medSubComps": {"0": {
                "fNum": 2,
                "fDescs": [
                    f"permit out 17 from {peer_ip} {video_peer_port} to {ue_ip} {video_ue_port}",
                    f"permit in 17 from {ue_ip} {video_ue_port} to {peer_ip} {video_peer_port}",
                    f"permit out 17 from {peer_ip} {video_peer_port + 1} to {ue_ip} {video_ue_port + 1}",
                    f"permit in 17 from {ue_ip} {video_ue_port + 1} to {peer_ip} {video_peer_port + 1}",
                ],
                "fStatus": "ENABLED",
                "marBwDl": "384 Kbps", "marBwUl": "384 Kbps",
                "flowUsage": "NO_INFO"}}}
    return body


def n5_patch(pcf_base: str, location: str, body: Dict[str, Any],
             timeout: float = 15.0) -> Tuple[str, str]:
    """PATCH the AppSession like the P-CSCF (merge-patch, full ascReqData)."""
    path = re.sub(r"^https?://[^/]+", "", location)
    with tempfile.TemporaryDirectory(prefix="n5p-") as d:
        req, rsp = os.path.join(d, "req.json"), os.path.join(d, "rsp.txt")
        with open(req, "w") as f:
            json.dump(body, f)
        done = subprocess.run(
            ["curl", "--silent", "--show-error", "--http2-prior-knowledge",
             "--max-time", str(int(timeout)), "-X", "PATCH",
             "-H", "Content-Type: application/merge-patch+json",
             "-H", "accept: application/json",
             "--data-binary", "@" + req, "-o", rsp, "-w", "%{http_code}",
             pcf_base + path],
            text=True, capture_output=True, timeout=timeout + 5)
        if done.returncode:
            return "000", "curl: " + done.stderr.strip()
        text = open(rsp).read() if os.path.exists(rsp) else ""
        return done.stdout.strip(), text


# ===========================================================================
# UE-side model of the PDU session's QoS rules / flows
# ===========================================================================
class QosModel:
    """What a UE holds after applying every Modification Command, and the
    spec checks on each one."""

    def __init__(self):
        self.rules: Dict[int, Dict[str, Any]] = {}     # dedicated rules only
        self.flows: Dict[int, int] = {}                # dedicated QFI -> 5QI

    def pf_ids(self) -> List[int]:
        ids = [DEFAULT_RULE_PF_ID]
        for r in self.rules.values():
            ids += r["pf_ids"]
        return ids

    def check_and_apply(self, mods: List[Dict[str, Any]],
                        qos_changed_qfis: Optional[set] = None) -> List[str]:
        """Return spec violations found in ``mods`` (applied in order)."""
        errs: List[str] = []
        qos_changed_qfis = qos_changed_qfis or set()
        for m in mods:
            existed_qfis = set(self.flows)
            # --- N2: the RAN gets new flows and QoS-changed ones only -------
            for f in m.get("add", []):
                if f["qfi"] in existed_qfis and f["qfi"] not in qos_changed_qfis:
                    errs.append(f"N2 re-sent existing QFI {f['qfi']} with unchanged QoS "
                                "to the RAN (TS 23.502 4.3.3.2)")
            # --- NAS QoS rules ----------------------------------------------
            for r in m.get("nas_rules", []):
                rid, op, ids = r["id"], r["op"], r.get("pf_ids", [])
                if len(set(ids)) != len(ids):
                    errs.append(f"rule {rid} {op}: duplicate packet filter IDs {ids}")
                if op == "create":
                    if rid in self.rules:
                        errs.append(f"rule {rid} already exists but was sent as 'Create new QoS rule' "
                                    f"(TS 24.501 9.11.4.13; expected a modify operation)")
                    if not ids:
                        errs.append(f"rule {rid} created with 0 packet filters "
                                    "(only the default QoS rule may have no packet filter set)")
                    self.rules[rid] = {"qfi": r.get("qfi"), "pf_ids": list(ids)}
                elif op == "modify-replace":
                    if rid not in self.rules:
                        errs.append(f"rule {rid} 'replace all packet filters' for an unknown rule")
                    if not ids:
                        errs.append(f"rule {rid} 'replace all packet filters' with 0 filters")
                    self.rules.setdefault(rid, {"qfi": r.get("qfi"), "pf_ids": []})["pf_ids"] = list(ids)
                elif op == "modify-add":
                    if rid not in self.rules:
                        errs.append(f"rule {rid} 'add packet filters' for an unknown rule")
                    self.rules.setdefault(rid, {"qfi": r.get("qfi"), "pf_ids": []})["pf_ids"] += list(ids)
                elif op == "modify-delete":
                    if rid in self.rules:
                        self.rules[rid]["pf_ids"] = [x for x in self.rules[rid]["pf_ids"] if x not in ids]
                elif op == "delete":
                    self.rules.pop(rid, None)
            # --- NAS QoS flow descriptions ----------------------------------
            for fd in m.get("nas_flows", []):
                qfi, op = fd["qfi"], fd["op"]
                if op == "create":
                    if qfi in self.flows:
                        errs.append(f"QFI {qfi} already exists but was sent as 'Create new QoS flow "
                                    "description' (TS 24.501 9.11.4.12; expected modify)")
                    self.flows[qfi] = fd.get("five_qi")
                elif op == "modify":
                    if qfi not in self.flows:
                        errs.append(f"QFI {qfi} 'modify' for an unknown QoS flow description")
                elif op == "delete":
                    self.flows.pop(qfi, None)
            # Flows released on N2 without a NAS description are gone too
            for f in m.get("release", []):
                self.flows.pop(f["qfi"], None)
            # --- packet filter IDs unique in the PDU session ----------------
            ids = self.pf_ids()
            dup = sorted({x for x in ids if ids.count(x) > 1})
            if dup:
                owners = {rid: r["pf_ids"] for rid, r in self.rules.items()}
                errs.append(f"packet filter ID(s) {dup} used by more than one QoS rule of the PDU session "
                            f"(default rule has ID {DEFAULT_RULE_PF_ID}; dedicated rules {owners})")
        return errs


def _collect(ue: BearerUE, psi: int, first_timeout: float, settle: float = 2.0) -> List[Dict[str, Any]]:
    """Every PDU session modify for ``psi``: wait for the first, then any that
    follow within ``settle`` seconds of the previous one."""
    mods: List[Dict[str, Any]] = []
    wait = first_timeout
    while True:
        m = ue.handle_modify(psi, wait, REPLY_STANDARD)
        if not m:
            break
        if not m.get("psi_missing"):
            mods.append(m)
        wait = settle
    return mods


def _wait_released(ue: BearerUE, psi: int, model: QosModel, qfis: set,
                   timeout: float) -> Tuple[List[Dict[str, Any]], List[str]]:
    mods: List[Dict[str, Any]] = []
    errs: List[str] = []
    end = time.time() + timeout
    while time.time() < end and (qfis & set(model.flows)):
        got = _collect(ue, psi, max(0.5, end - time.time()), settle=1.0)
        if not got:
            break
        errs += model.check_and_apply(got)
        mods += got
    return mods, errs


def _describe(mods: List[Dict[str, Any]]) -> str:
    out = []
    for m in mods:
        add = ",".join(f"{f['qfi']}/5QI{f.get('five_qi')}" for f in m.get("add", []))
        rel = ",".join(str(f["qfi"]) for f in m.get("release", []))
        rules = "; ".join(f"rule {r['id']} {r['op']} pf{r.get('pf_ids', [])}" for r in m.get("nas_rules", []))
        flows = "; ".join(f"QFI {f['qfi']} {f['op']}" for f in m.get("nas_flows", []))
        out.append(f"[N2 add {add or '-'} rel {rel or '-'} | NAS rules {rules or '-'} | flows {flows or '-'}]")
    return " ".join(out) or "no modify"


def _step(results, num, name, status, detail):
    results.append({"step": num, "name": name, "status": status, "detail": detail})
    logger.info("step %s %s: %s - %s", num, status.upper(), name, detail)


def _smf_log(since: float) -> str:
    r = subprocess.run(["docker", "logs", "--since", f"{since:.3f}", "smf"],
                       capture_output=True, text=True, timeout=30)
    return re.sub(r"\x1b\[[0-9;]*m", "", (r.stdout or "") + (r.stderr or ""))


# ===========================================================================
# The test
# ===========================================================================
def run(amf_ip: str, pcf_ip: str, *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT,
        pcf_port: int = 7777, base: int = 980, mcc: str = "001", mnc: str = "01",
        tac: int = 1, sst: int = 1, sd: Optional[int] = 0x000001, psi: int = 6,
        cycles: int = 3, timeout: float = 10.0) -> Dict[str, Any]:
    imsi = f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    pcf_base = f"http://{pcf_ip}:{pcf_port}"
    results: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"ok": False, "imsi": imsi, "steps": results, "modifies": []}
    t_start = time.time()

    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=0x5EB,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if not conn.connect() or not conn.ng_setup():
        _step(results, 1, "UE registered, IMS PDU session", "fail", f"NG Setup towards {amf_ip} failed")
        conn.close()
        return out
    gnb_ip = conn._sock.getsockname()[0]
    peer = gnb_ip                                  # stands in for rtpengine
    ue = BearerUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF, mcc=mcc, mnc=mnc,
                  sst=sst, sd=sd, gnb_ipv4=gnb_ip)
    model = QosModel()
    location = ""

    def record(tag: str, mods: List[Dict[str, Any]]):
        for m in mods:
            out["modifies"].append({"step": tag,
                                    "add": [(f["qfi"], f.get("five_qi")) for f in m.get("add", [])],
                                    "release": [f["qfi"] for f in m.get("release", [])],
                                    "rules": [{"id": r["id"], "op": r["op"], "pf_ids": r.get("pf_ids", [])}
                                              for r in m.get("nas_rules", [])],
                                    "flows": [{"qfi": f["qfi"], "op": f["op"]} for f in m.get("nas_flows", [])]})

    def audio_call(num: int, name: str, audio_peer_port: int) -> Optional[int]:
        nonlocal location
        code, location, text = n5_create(pcf_base, av_body(
            ue_ip, peer, notify, gpsi, audio_peer_port=audio_peer_port))
        if code != "201" or not location:
            _step(results, num, name, "fail", f"PCF answered HTTP {code} to N5 create: {text[:200]}")
            return None
        mods = _collect(ue, psi, timeout)
        record(str(num), mods)
        errs = model.check_and_apply(mods)
        adds = [f for m in mods for f in m.get("add", [])]
        voice = [f["qfi"] for f in adds if f.get("five_qi") == 1]
        if not voice:
            _step(results, num, name, "fail", f"no 5QI-1 QoS flow added: {_describe(mods)}")
            return None
        if errs:
            _step(results, num, name, "fail", "; ".join(errs) + f" -- {_describe(mods)}")
            return None
        _step(results, num, name, "pass", f"voice QFI {voice[0]}; filter IDs {model.pf_ids()} -- {_describe(mods)}")
        return voice[0]

    def upgrade(num: int, name: str, audio_peer_port: int, audio_qfi: int,
                audio_moved: bool) -> Optional[int]:
        before = {rid: list(r["pf_ids"]) for rid, r in model.rules.items()}
        audio_rule = next((rid for rid, r in model.rules.items() if r.get("qfi") == audio_qfi), None)
        code, text = n5_patch(pcf_base, location, av_body(
            ue_ip, peer, notify, gpsi, audio_peer_port=audio_peer_port,
            video_peer_port=audio_peer_port + 1000))
        if code not in ("200", "204"):
            _step(results, num, name, "fail", f"PCF answered HTTP {code} to N5 PATCH: {text[:200]}")
            return None
        mods = _collect(ue, psi, timeout)
        record(str(num), mods)
        errs = model.check_and_apply(mods)
        adds = [f for m in mods for f in m.get("add", [])]
        video = [f["qfi"] for f in adds if f.get("five_qi") == 2]
        if not video:
            errs.append(f"no 5QI-2 (video) QoS flow added")
        if any(f["qfi"] == audio_qfi for f in adds):
            errs.append(f"audio QFI {audio_qfi} re-sent to the RAN although its QoS is unchanged")
        rules = [r for m in mods for r in m.get("nas_rules", [])]
        audio_ops = [r["op"] for r in rules if r["id"] == audio_rule]
        if audio_moved:
            if audio_ops != ["modify-replace"]:
                errs.append(f"audio rule {audio_rule} moved to new ports must be sent once as "
                            f"'modify existing QoS rule and replace all packet filters', got {audio_ops or 'nothing'}")
            elif model.rules.get(audio_rule, {}).get("pf_ids") == before.get(audio_rule):
                errs.append(f"audio rule {audio_rule} 'replace' kept the same filter IDs {before.get(audio_rule)}")
        elif audio_ops:
            errs.append(f"audio rule {audio_rule} is unchanged but was sent as {audio_ops}")
        if errs:
            _step(results, num, name, "fail", "; ".join(errs) + f" -- {_describe(mods)}")
            return None
        _step(results, num, name, "pass",
              f"video QFI {video[0]}; audio rule {'replaced' if audio_moved else 'untouched'}; "
              f"filter IDs {model.pf_ids()} -- {_describe(mods)}")
        return video[0]

    def call_end(num: int, name: str, qfis: set) -> bool:
        st = n5_delete(pcf_base, location)
        mods, errs = _wait_released(ue, psi, model, qfis, timeout)
        record(str(num), mods)
        left = qfis & set(model.flows)
        if st not in ("200", "204"):
            errs.insert(0, f"PCF answered HTTP {st} to N5 delete")
        if left:
            errs.append(f"QFI(s) {sorted(left)} not released")
        if model.rules:
            errs.append(f"dedicated rule(s) {sorted(model.rules)} left in the UE")
        if errs:
            _step(results, num, name, "fail", "; ".join(errs) + f" -- {_describe(mods)}")
            return False
        _step(results, num, name, "pass", f"released QFI {sorted(qfis)} -- {_describe(mods)}")
        return True

    try:
        # 1 ----------------------------------------------------------------
        reg = ue.register(timeout)
        if not reg.success:
            _step(results, 1, "UE registered, IMS PDU session", "fail",
                  f"registration failed at {reg.stage}: {reg.error}")
            return out
        time.sleep(0.5)
        s = ue.establish_session(psi, "ims", sst, sd, timeout)
        if not s["ok"]:
            _step(results, 1, "UE registered, IMS PDU session", "fail", f"IMS PDU session: {s.get('error')}")
            return out
        ue_ip = s["ue_ipv4"]
        gpsi = "msisdn-" + imsi[-10:]
        notify = f"http://{peer}:7777"
        out["ue_ipv4"] = ue_ip
        _step(results, 1, "UE registered, IMS PDU session", "pass",
              f"UE {ue_ip}, default flows {s.get('flows')}")
        time.sleep(1.0)

        # 2-4 ----------------------------------------------------------------
        a = audio_call(2, "Audio call: voice QoS flow created with packet filters", 49000)
        if a is None:
            return out
        v = upgrade(3, "Upgrade to video (audio unchanged): only the video flow is new",
                    49000, a, audio_moved=False)
        if v is None:
            return out
        if not call_end(4, "Call end: voice and video QoS flows released", {a, v}):
            return out

        # 5-7 ----------------------------------------------------------------
        a = audio_call(5, "Second audio call: filter IDs unique, never the default rule's", 49100)
        if a is None:
            return out
        v = upgrade(6, "Upgrade to video with audio on new ports: audio rule replaced, RAN gets video only",
                    49200, a, audio_moved=True)
        if v is None:
            return out
        if not call_end(7, "Call end after the upgrade: both QoS flows released", {a, v}):
            return out

        # 8 ----------------------------------------------------------------
        name8 = f"{cycles} more audio -> video -> end cycles stay valid"
        nres = len(results)
        for c in range(cycles):
            port = 49300 + 100 * c
            a = audio_call(80 + c, f"cycle {c + 1} audio", port)
            v = upgrade(80 + c, f"cycle {c + 1} upgrade", port + 50, a, True) if a else None
            ok = v is not None and call_end(80 + c, f"cycle {c + 1} end", {a, v})
            if not ok:
                bad = [x for x in results[nres:] if x["status"] == "fail"]
                del results[nres:]
                _step(results, 8, name8, "fail",
                      f"cycle {c + 1}: {bad[0]['name']}: {bad[0]['detail'] if bad else 'failed'}")
                break
        else:
            used = sorted({i for m in out["modifies"] if m["step"].startswith("8")
                           for r in m["rules"] for i in r["pf_ids"]})
            del results[nres:]
            _step(results, 8, name8, "pass", f"all cycles spec-valid; packet filter IDs used {used}")

        # 9 ----------------------------------------------------------------
        name9 = ("UE deletes voice and video rules in one request (cause #83): "
                 "both flows released, session kept")
        nres = len(results)
        a = audio_call(90, "audio", 49900)
        v = upgrade(90, "upgrade", 49900, a, audio_moved=False) if a else None
        bad = [x for x in results[nres:] if x["status"] == "fail"]
        del results[nres:]
        if v is None:
            _step(results, 9, name9, "fail",
                  f"call setup: {bad[0]['name']}: {bad[0]['detail']}" if bad else "call setup failed")
            return out
        ue._pti = (ue._pti % 254) + 1
        req_pti = ue._pti
        ue.other_pdus.clear()
        ue.send_nas(build_ul_nas_transport(build_pdu_session_modification_request(
            psi, req_pti, [a, v], cause=83), psi))
        mods = _collect(ue, psi, timeout)
        record("9", mods)
        errs = model.check_and_apply(mods)
        released = {f["qfi"] for m in mods for f in m.get("release", [])}
        adds = [f["qfi"] for m in mods for f in m.get("add", [])]
        rules = {r["id"]: r["op"] for m in mods for r in m.get("nas_rules", [])}
        if not mods:
            errs.append("no PDU Session Modification for the UE's request "
                        f"(got {ue.other_pdus or 'nothing'}; a reject or 404 means the SMF did not "
                        "accept a two-rule delete)")
        else:
            if released != {a, v}:
                errs.append(f"RAN released QFI {sorted(released)}, expected {sorted({a, v})}")
            if adds:
                errs.append(f"QFI {adds} added on a delete request")
            if rules.get(a) != "delete" or rules.get(v) != "delete":
                errs.append(f"NAS rules {rules}, expected rules {a} and {v} deleted")
            ptis = {m.get("nas_pti") for m in mods}
            if ptis != {req_pti}:
                errs.append(f"command PTI {sorted(p for p in ptis if p is not None)}, expected the "
                            f"request's PTI {req_pti} (TS 24.501 6.2.1)")
            if model.rules:
                errs.append(f"rule(s) {sorted(model.rules)} left in the UE")
        st = n5_delete(pcf_base, location)
        location = ""
        late = _collect(ue, psi, 3.0, settle=1.0)
        record("9", late)
        errs += model.check_and_apply(late)
        if st not in ("200", "204"):
            errs.append(f"PCF answered HTTP {st} to N5 delete after the UE's delete")
        if errs:
            _step(results, 9, name9, "fail", "; ".join(errs) + f" -- {_describe(mods + late)}")
        else:
            _step(results, 9, name9, "pass",
                  f"QFI {sorted(released)} released, rules {sorted(rules)} deleted, PTI {req_pti} "
                  f"-- {_describe(mods)}")

        # 10 ---------------------------------------------------------------
        name10 = "Rejected UE request (delete the default rule) keeps the PDU session"
        ue._pti = (ue._pti % 254) + 1
        req_pti = ue._pti
        ue.other_pdus.clear()
        ue.send_nas(build_ul_nas_transport(build_pdu_session_modification_request(
            psi, req_pti, [1], cause=83), psi))
        rej = None
        end = time.monotonic() + timeout
        while time.monotonic() < end and rej is None:
            pdu = ue.next_pdu(max(0.2, end - time.monotonic()), (ngap.PC_DOWNLINK_NAS_TRANSPORT,))
            if pdu is None:
                break
            nas = parse_dl_nas(pdu.get("nas_pdu") or b"")
            if nas.get("sm_type"):
                rej = nas
        errs = []
        if rej is None:
            errs.append(f"no 5GSM answer to the request (got {ue.other_pdus or 'nothing'})")
        elif rej.get("sm_type") != SM_MODIFICATION_REJECT:
            errs.append(f"expected PDU SESSION MODIFICATION REJECT, got 5GSM type 0x{rej['sm_type']:02x}")
        nres = len(results)
        a = audio_call(100, "audio after reject", 50100)
        ok_end = a is not None and call_end(100, "end", {a})
        bad = [x for x in results[nres:] if x["status"] == "fail"]
        del results[nres:]
        if a is None or not ok_end:
            errs.append("session no longer usable after the reject: "
                        + (f"{bad[0]['name']}: {bad[0]['detail']}" if bad else "call failed"))
        if errs:
            _step(results, 10, name10, "fail", "; ".join(errs))
        else:
            _step(results, 10, name10, "pass",
                  f"reject cause #{rej.get('sm_cause')} (PTI {rej.get('pti')}); next call got voice QFI {a}")

        # 11 ---------------------------------------------------------------
        log = _smf_log(t_start - 1)
        bad = [l for l in log.splitlines()
               if re.search(r"Overflow: PacketFilter|Invalid flags|No QoS rule to encode|"
                            r"No QoS flow description to encode|State machine exception", l)]
        replaced = len(re.findall(r"replacing packet filters", log))
        if bad:
            _step(results, 11, "SMF log has no QoS errors", "fail", " | ".join(bad[:3]))
        else:
            _step(results, 11, "SMF log has no QoS errors", "pass",
                  f"no overflow / invalid-flag / encode errors; 'replacing packet filters' logged {replaced}x")
        out["ok"] = all(x["status"] == "pass" for x in results)
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        if location:
            try:
                n5_delete(pcf_base, location)
            except Exception:
                pass
        try:
            ue.deregister()
        except Exception:
            pass
        conn.close()


# ===========================================================================
# Offline self-test of the NAS parsing / model checks
# ===========================================================================
def _rule_bytes(rid: int, op: int, ids: List[int], qfi: int, prec: int = 1) -> bytes:
    body = bytes([(op << 5) | len(ids)])
    for i in ids:                           # one "match all" component each
        body += bytes([0x30 | i, 1, 0x01])
    if op in (1, 3, 4):
        body += bytes([prec, qfi])
    return bytes([rid]) + len(body).to_bytes(2, "big") + body


def self_test() -> int:
    ok = True
    r = parse_qos_rules(_rule_bytes(2, 1, [2, 3, 4, 5], 2) + _rule_bytes(3, 4, [6, 7], 3))
    if [x["pf_ids"] for x in r] != [[2, 3, 4, 5], [6, 7]] or [x["op"] for x in r] != ["create", "modify-replace"]:
        print("parse_qos_rules pf_ids FAILED:", r)
        ok = False
    # field fault 1: existing audio rule re-sent as create with 0 filters, video reusing IDs 1-4
    m = QosModel()
    m.check_and_apply([{"add": [{"qfi": 2, "five_qi": 1}],
                        "nas_rules": [{"id": 2, "op": "create", "pf_ids": [1, 2, 3, 4], "qfi": 2}],
                        "nas_flows": [{"qfi": 2, "op": "create"}]}])
    errs = m.check_and_apply([{"add": [{"qfi": 2, "five_qi": 1}, {"qfi": 3, "five_qi": 2}],
                               "nas_rules": [{"id": 2, "op": "create", "pf_ids": [], "qfi": 2},
                                             {"id": 3, "op": "create", "pf_ids": [1, 2, 3, 4], "qfi": 3}],
                               "nas_flows": [{"qfi": 2, "op": "create"}, {"qfi": 3, "op": "create"}]}])
    want = ["N2 re-sent existing QFI 2", "rule 2 already exists", "0 packet filters",
            "QFI 2 already exists", "used by more than one QoS rule"]
    if not all(any(w in e for e in errs) for w in want):
        print("model did not flag the field fault:", errs)
        ok = False
    # correct sequence passes
    m = QosModel()
    e1 = m.check_and_apply([{"add": [{"qfi": 2, "five_qi": 1}],
                             "nas_rules": [{"id": 2, "op": "create", "pf_ids": [2, 3, 4, 5], "qfi": 2}],
                             "nas_flows": [{"qfi": 2, "op": "create"}]}])
    e2 = m.check_and_apply([{"add": [{"qfi": 3, "five_qi": 2}],
                             "nas_rules": [{"id": 2, "op": "modify-replace", "pf_ids": [6, 7, 8, 9], "qfi": 2},
                                           {"id": 3, "op": "create", "pf_ids": [10, 11, 12, 13], "qfi": 3}],
                             "nas_flows": [{"qfi": 3, "op": "create"}]}])
    e3 = m.check_and_apply([{"release": [{"qfi": 2}, {"qfi": 3}],
                             "nas_rules": [{"id": 2, "op": "delete"}, {"id": 3, "op": "delete"}],
                             "nas_flows": [{"qfi": 2, "op": "delete"}, {"qfi": 3, "op": "delete"}]}])
    if e1 or e2 or e3 or m.rules or m.flows:
        print("model flagged a correct sequence:", e1, e2, e3, m.rules, m.flows)
        ok = False
    req = build_pdu_session_modification_request(6, 7, [2, 3], cause=83)
    want = bytes([0x2E, 6, 7, 0xC9, 0x59, 83, 0x7A, 0x00, 0x08,
                  2, 0x00, 0x01, 0x40, 3, 0x00, 0x01, 0x40])
    dec = parse_qos_rules(req[9:])
    if req != want or [(x["id"], x["op"]) for x in dec] != [(2, "delete"), (3, "delete")]:
        print("modification request encoding FAILED:", req.hex(), dec)
        ok = False
    print("self-test PASSED: rule/filter parsing and spec checks (field fault flagged, correct sequence clean)"
          if ok else "self-test FAILED")
    return 0 if ok else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Audio->video upgrade QoS signalling check (5G core only)")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--pcf-ip", default=os.getenv("PCF_IP", "172.22.1.27"))
    p.add_argument("--base", type=int, default=980)
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--cycles", type=int, default=3)
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    if a.self_test:
        return self_test()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    res = run(a.amf_ip, a.pcf_ip, base=a.base, mcc=a.mcc, mnc=a.mnc, tac=a.tac,
              cycles=a.cycles, timeout=a.timeout)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["steps"]:
            print(f"step {s['step']} {s['status'].upper():4} {s['name']}: {s['detail']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
