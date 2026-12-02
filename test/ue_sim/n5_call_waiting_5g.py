"""
N5 AppSession sharing with call waiting (Rev54 P-CSCF fix), end to end.

All calls of one UE share ONE N5 AppSession at the PCF (the P-CSCF keys it by
UE IP). Before Rev54, ending one of two parallel calls deleted that AppSession
and so released the voice QoS flow the OTHER call was still using. Rev54 adds a
per-AppSession call reference count in the P-CSCF (call_app_session_ref_count_map).

This test drives it like a phone does, through the real P-CSCF:
  * simulated gNB + UE register and open the IMS PDU session (real AMF/SMF/UPF)
  * a GTP-U/TUN user plane in the test container carries the UE's SIP to the
    P-CSCF over that PDU session (ue_userplane_5g)
  * the UE registers to IMS (AKA) and calls two FreeSWITCH conference rooms in
    parallel; the P-CSCF does N5 itself on the 183/200 answers
  * the simulated gNB answers every QoS-flow modify and records adds/releases

Steps:
  1 UE registered, IMS PDU session, user plane up
  2 IMS registration (SIP REGISTER + AKA) over the PDU session
  3 call 1: P-CSCF N5 makes the core add a voice QoS flow
  4 call 2 (call waiting): P-CSCF reuses the UE's AppSession (PATCH, no 2nd create)
  5 end call 1: AppSession kept, voice QoS flow NOT released
  6 end call 2: AppSession terminated, voice QoS flow released
  7 call 3: up with a voice QoS flow and a media session in rtpengine
  8 the UE releases its IMS PDU session (as on re-attach / radio loss, no BYE):
    the PCF sends /terminate (PDU_SESSION_TERMINATION) and the P-CSCF ends the
    call (BYE to the far end, TS 24.229 5.2.8) and deletes its rtpengine session
    (ViNR_01, 2026-12-01: media kept streaming to the dead UE address and the far
    end stayed in the call because nobody released it)

CLI:
    python3 -m ue_sim.n5_call_waiting_5g --json
"""

import argparse
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from . import keys5g
from . import ngap_client as ngap
from . import provisioner
from .bearer_cycle_5g import (BearerUE, REPLY_STANDARD, PC_PDU_SESSION_RESOURCE_RELEASE,
                              build_ul_nas_transport)
from .core_robustness_5g import answer_release
from .milenage import Milenage
from .sip_client import SIPClient
from .ue5g_simulator import LOAD_AMF, LOAD_IMSI_PREFIX, LOAD_K, LOAD_OPC
from .ue_userplane_5g import GtpTunUserPlane

logger = logging.getLogger(__name__)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class TunnelSIPClient(SIPClient):
    """SIPClient whose sockets are bound to the UE address, so its traffic is
    policy-routed into the PDU session instead of leaving via eth0."""

    def connect(self) -> bool:
        try:
            self._clear_last_error()
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.settimeout(5.0)
            self._sock.bind((self._local_ip, self._local_port))
            self._local_port = self._sock.getsockname()[1]
            self._tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._tcp_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._tcp_server.bind((self._local_ip, self._local_port))
            self._tcp_server.listen(4)
            self._tcp_server.setblocking(False)
            return True
        except Exception as e:
            self._set_last_error(f"bind {self._local_ip}:{self._local_port}: {e}")
            return False


class ModifyRecorder:
    """Background thread: answer every PDU session modify for ``psi`` like a
    standard gNB and record QoS-flow adds / releases with timestamps."""

    def __init__(self, ue: BearerUE, psi: int):
        self.ue, self.psi = ue, psi
        self.events: List[Dict[str, Any]] = []
        self._run = False
        self._t = None
        self._lock = threading.Lock()

    def start(self):
        self._run = True
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self):
        while self._run:
            try:
                mod = self.ue.handle_modify(self.psi, 0.5, REPLY_STANDARD)
            except Exception as e:
                logger.debug("modify handler: %s", e)
                continue
            if not mod:
                continue
            with self._lock:
                self.events.append({"t": time.time(),
                                    "add": [(f["qfi"], f.get("five_qi")) for f in mod.get("add", [])],
                                    "release": [f["qfi"] for f in mod.get("release", [])]})

    def since(self, t0: float) -> List[Dict[str, Any]]:
        with self._lock:
            return [e for e in self.events if e["t"] >= t0]

    def wait(self, t0: float, kind: str, timeout: float) -> Optional[Dict[str, Any]]:
        end = time.time() + timeout
        while time.time() < end:
            for e in self.since(t0):
                if e[kind]:
                    return e
            time.sleep(0.2)
        return None

    def stop(self):
        self._run = False
        if self._t:
            self._t.join(timeout=2.0)


def _pcscf_log(since: float, container: str = "pcscf") -> str:
    # docker takes Unix time with a fraction; whole seconds would pull in earlier lines
    r = subprocess.run(["docker", "logs", "--since", f"{since:.3f}", container],
                       capture_output=True, text=True, timeout=20)
    return _ANSI.sub("", (r.stdout or "") + (r.stderr or ""))


def _terminate_diag(log: str, container: str = "pcscf") -> str:
    """Why the P-CSCF did not log "PCF terminated AppSession ... of UE": no
    /terminate request, no UE found for its AppSession, or an old config."""
    m = re.search(r"N5: PCF terminated AppSession (\S+) \(([^)]*)\) - no UE known for it", log)
    if m:
        return (f"/terminate for AppSession {m.group(1)} ({m.group(2)}) arrived, but no UE is mapped to "
                "that AppSession (ue_ip_to_*_app_session_map)")
    if "N5: termination request without an AppSession" in log:
        return "/terminate arrived without a usable resUri"
    got = "url: /terminate" in log
    try:
        r = subprocess.run(["docker", "exec", container, "grep", "-c", "route[N5_TERMINATE_NOTIFY]",
                            "/etc/kamailio_pcscf/kamailio_pcscf.cfg"], capture_output=True, text=True, timeout=15)
        has_route = (r.stdout or "").strip() not in ("", "0")
    except Exception:
        has_route = None
    if has_route is False:
        return ("the running P-CSCF config has no route N5_TERMINATE_NOTIFY (copy the new "
                "pcscf/kamailio_pcscf.cfg and route/*.cfg, then restart the pcscf container)")
    if got:
        return "/terminate arrived but route N5_TERMINATE_NOTIFY logged nothing"
    return ("no /terminate request reached the P-CSCF (check the PCF log for the "
            "Npcf_PolicyAuthorization_Notify towards the AF notifUri)")


def rtpengine_sessions(container: str = "rtpengine", cli_port: int = 9901) -> Optional[str]:
    """Text of rtpengine's "list sessions all", or None if it cannot be read."""
    try:
        r = subprocess.run(["docker", "exec", container, "rtpengine-ctl", "-port", str(cli_port),
                            "list", "sessions", "all"], capture_output=True, text=True, timeout=15)
    except Exception as e:
        logger.debug("rtpengine-ctl: %s", e)
        return None
    if r.returncode != 0 and not r.stdout:
        return None
    return r.stdout


def fs_conference_count(room: str, container: str = "freeswitch") -> Optional[int]:
    """Members in a FreeSWITCH conference room (0 if the room no longer exists),
    or None if fs_cli cannot be run."""
    try:
        r = subprocess.run(["docker", "exec", container, "/usr/local/freeswitch/bin/fs_cli", "-x",
                            f"conference {room} list count"], capture_output=True, text=True, timeout=15)
    except Exception as e:
        logger.debug("fs_cli: %s", e)
        return None
    text = (r.stdout or "").strip()
    if not text and r.returncode != 0:
        return None
    if "not found" in text.lower():
        return 0
    m = re.search(r"\d+", text)
    return int(m.group(0)) if m else None


def build_pdu_session_release_request(psi: int, pti: int, cause: int = 36) -> bytes:
    """UE-requested PDU SESSION RELEASE REQUEST (TS 24.501 8.3.12), cause #36
    regular deactivation."""
    return bytes([0x2E, psi & 0xFF, pti & 0xFF, 0xD1, 0x59, cause & 0xFF])


def _step(results, num, name, status, detail):
    results.append({"step": num, "name": name, "status": status, "detail": detail})
    logger.info("step %s %s: %s - %s", num, status.upper(), name, detail)


def provision_ims(imsi: str, msisdn: str, pyhss_ip: str, mysql_ip: str, ims_domain: str) -> str:
    api = f"http://{pyhss_ip}:8080"
    sub = {"imsi": imsi, "ki": LOAD_K, "opc": LOAD_OPC, "amf": LOAD_AMF, "msisdn": msisdn}
    auc = provisioner._create_auc(api, sub)
    sub["auc_id"] = auc or 1
    provisioner._create_subscriber(api, sub)
    provisioner._create_ims_subscriber(api, sub, ims_domain)
    try:
        provisioner._fix_auc_mapping(mysql_ip, [sub], ims_domain)
    except Exception as e:
        return f"auc_id {auc}; mapping fix skipped: {e}"
    return f"auc_id {auc}"


def run(amf_ip: str, *, amf_port: int = ngap.AMF_N2_PORT_DEFAULT, base: int = 960,
        msisdn: Optional[str] = None, mcc: str = "001", mnc: str = "01", tac: int = 1,
        sst: int = 1, sd: Optional[int] = 0x000001, upf_ip: str = "172.22.1.8",
        pcscf_ip: str = "172.22.1.21", pcscf_port: int = 5060, pyhss_ip: str = "172.22.1.18",
        mysql_ip: str = "172.22.1.17", ims_domain: str = "ims.mnc001.mcc001.3gppnetwork.org",
        rooms=("1018", "1019"), timeout: float = 10.0) -> Dict[str, Any]:
    imsi = f"{LOAD_IMSI_PREFIX}{str(base).zfill(10)}"
    msisdn = msisdn or f"9876549{str(base).zfill(3)[-3:]}"
    results: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"ok": False, "imsi": imsi, "msisdn": msisdn, "rooms": list(rooms),
                           "steps": results, "qos_events": []}
    out["provisioning"] = provision_ims(imsi, msisdn, pyhss_ip, mysql_ip, ims_domain)

    conn = ngap.NGAPConnection(
        amf_ip, amf_port, plmn=keys5g.encode_plmn(mcc, mnc), gnb_id=0x5EA,
        tac=tac.to_bytes(3, "big"), nr_cell_id=1, sst=bytes([sst]),
        sd=(int(sd).to_bytes(3, "big") if sd is not None else None), timeout=timeout)
    if not conn.connect() or not conn.ng_setup():
        _step(results, 1, "UE registered, IMS PDU session, user plane up", "fail", "NG Setup failed")
        conn.close()
        return out
    gnb_ip = conn._sock.getsockname()[0]
    ue = BearerUE(imsi, conn, ki=LOAD_K, opc=LOAD_OPC, amf=LOAD_AMF, mcc=mcc, mnc=mnc,
                  sst=sst, sd=sd, gnb_ipv4=gnb_ip)
    up: Optional[GtpTunUserPlane] = None
    rec: Optional[ModifyRecorder] = None
    sip: Optional[TunnelSIPClient] = None
    dialogs: List[Any] = []
    try:
        # 1 ----------------------------------------------------------------
        reg = ue.register(timeout)
        if not reg.success:
            _step(results, 1, "UE registered, IMS PDU session, user plane up", "fail",
                  f"registration failed at {reg.stage}: {reg.error}")
            return out
        time.sleep(0.3)
        s = ue.establish_session(2, "ims", sst, sd, timeout)
        if not s["ok"] or not s.get("upf_teid"):
            _step(results, 1, "UE registered, IMS PDU session, user plane up", "fail",
                  f"IMS PDU session: {s.get('error')}")
            return out
        ue_ip = s["ue_ipv4"]
        qfi = (s.get("flows") or [{"qfi": 1}])[0]["qfi"]
        up = GtpTunUserPlane(ue_ip, int(s["upf_teid"], 16), upf_ip, qfi=qfi)
        if not up.start():
            _step(results, 1, "UE registered, IMS PDU session, user plane up", "fail",
                  "could not create the TUN/GTP-U user plane (privileged test container, UDP 2152 free?)")
            return out
        rec = ModifyRecorder(ue, 2)
        rec.start()
        out["ue_ipv4"] = ue_ip
        _step(results, 1, "UE registered, IMS PDU session, user plane up", "pass",
              f"UE {ue_ip}, UL TEID 0x{s['upf_teid']} -> UPF {upf_ip} (QFI {qfi}), DL on {gnb_ip}:2152")

        # 2 ----------------------------------------------------------------
        sip = TunnelSIPClient(pcscf_ip=pcscf_ip, pcscf_port=pcscf_port, local_ip=ue_ip, local_port=5060,
                              ims_domain=ims_domain, milenage=Milenage.from_hex(LOAD_K, LOAD_OPC, LOAD_AMF),
                              imsi=imsi, msisdn=msisdn, imei_sv="3569380356438091")
        if not sip.register():
            _step(results, 2, "IMS registration over the PDU session", "fail",
                  f"{sip._last_error or 'REGISTER failed'} (GTP UL {up.ul_packets} / DL {up.dl_packets} packets)")
            return out
        _step(results, 2, "IMS registration over the PDU session", "pass",
              f"sip:{msisdn} registered via P-CSCF {pcscf_ip} (GTP UL {up.ul_packets} / DL {up.dl_packets})")

        # 3 ----------------------------------------------------------------
        t3 = time.time()
        d1 = sip.establish_call_dialog(rooms[0])
        if not d1:
            _step(results, 3, "Call 1: N5 adds a voice QoS flow", "fail",
                  f"call to {rooms[0]} not established: {sip._last_error}")
            return out
        dialogs.append(d1)
        add = rec.wait(t3, "add", timeout)
        if not add:
            log = _pcscf_log(t3)
            hint = "N5 skipped by the P-CSCF (Contact gate?)" if "DOING RX" not in log else "N5 sent, no QoS-flow add reached the gNB"
            _step(results, 3, "Call 1: N5 adds a voice QoS flow", "fail", f"call up, but no QoS-flow add in {timeout:.0f}s: {hint}")
            return out
        voice_qfi = add["add"][0][0]
        _step(results, 3, "Call 1: N5 adds a voice QoS flow", "pass",
              f"call to room {rooms[0]} up; core added QFI {voice_qfi} (5QI {add['add'][0][1]})")

        # 4 ----------------------------------------------------------------
        t4 = time.time()
        d2 = sip.establish_call_dialog(rooms[1])
        if not d2:
            _step(results, 4, "Call 2 (call waiting) reuses the UE's AppSession", "fail",
                  f"second call to {rooms[1]} not established: {sip._last_error}")
            return out
        dialogs.append(d2)
        time.sleep(2.0)
        # Count over both calls: exactly one AppSession create (call 1), patches after call 2 started.
        log34 = _pcscf_log(t3 - 0.5)
        creates = len(re.findall(rf"Creating N5 QoS Auth session for UE with IP {re.escape(ue_ip)}\b", log34))
        patches = len(re.findall(rf"session already exists for UE with IP {re.escape(ue_ip)}\b", _pcscf_log(t4)))
        if creates == 1 and patches >= 1:
            _step(results, 4, "Call 2 (call waiting) reuses the UE's AppSession", "pass",
                  f"one AppSession create for both calls; call 2 PATCHed it ({patches} patch line(s))")
        else:
            _step(results, 4, "Call 2 (call waiting) reuses the UE's AppSession", "fail",
                  f"P-CSCF log over both calls: {creates} create(s) (expected 1), {patches} patch(es) after call 2 (expected >= 1)")

        # 5 ----------------------------------------------------------------
        t5 = time.time()
        sip.end_dialog(d1, tolerate_timeout=True)
        dialogs.remove(d1)
        time.sleep(6.0)
        rel = [e for e in rec.since(t5) if voice_qfi in e["release"]]
        log5 = _pcscf_log(t5)
        kept = re.search(r"Keeping AppSession with Id \S+ for UE with IP " + re.escape(ue_ip), log5)
        name = "End call 1: AppSession kept, voice QoS flow not released"
        if rel:
            _step(results, 5, name, "fail",
                  f"core RELEASED QFI {voice_qfi} while call 2 is still up: the P-CSCF deleted the shared AppSession "
                  "(Rev54 call_app_session_ref_count_map missing?)")
        elif kept:
            _step(results, 5, name, "pass", f"P-CSCF kept the AppSession (ref count) and QFI {voice_qfi} stayed for call 2")
        else:
            _step(results, 5, name, "pass",
                  f"QFI {voice_qfi} not released in 6 s (no 'Keeping AppSession' line seen in the P-CSCF log)")

        # 6 ----------------------------------------------------------------
        t6 = time.time()
        sip.end_dialog(d2, tolerate_timeout=True)
        dialogs.remove(d2)
        rel = None
        end = time.time() + timeout
        while time.time() < end and not rel:
            rel = next((e for e in rec.since(t6) if voice_qfi in e["release"]), None)
            time.sleep(0.3)
        term = re.search(r"Terminating AppSession with Id \S+ for UE with IP " + re.escape(ue_ip), _pcscf_log(t6))
        name = "End call 2: AppSession terminated, voice QoS flow released"
        if rel:
            _step(results, 6, name, "pass", f"QFI {voice_qfi} released{' after the AppSession delete' if term else ''}")
        else:
            _step(results, 6, name, "fail",
                  f"QFI {voice_qfi} not released in {timeout:.0f}s after the last call (AppSession leaked; "
                  f"P-CSCF terminate={'yes' if term else 'no'})")

        # 7 ----------------------------------------------------------------
        name7 = "Call 3: voice QoS flow and a media session in rtpengine"
        t7 = time.time()
        d3 = sip.establish_call_dialog(rooms[0])
        if not d3:
            _step(results, 7, name7, "fail", f"call to {rooms[0]} not established: {sip._last_error}")
            return out
        dialogs.append(d3)
        ci3 = d3["call_id"]
        add3 = rec.wait(t7, "add", timeout)
        sessions = rtpengine_sessions()
        if not add3:
            _step(results, 7, name7, "fail", f"call 3 up, but no QoS-flow add in {timeout:.0f}s")
            return out
        if sessions is not None and ci3 not in sessions:
            _step(results, 7, name7, "fail",
                  f"rtpengine lists no session for Call-ID {ci3} (P-CSCF did not anchor the media?)")
            return out
        _step(results, 7, name7, "pass",
              f"call to room {rooms[0]} up, QFI {add3['add'][0][0]}; rtpengine "
              + ("session present" if sessions is not None else "not queryable (rtpengine-ctl unavailable)")
              + f" for Call-ID {ci3}")

        # 8 ----------------------------------------------------------------
        name8 = ("UE loses its IMS PDU session (no BYE): on the PCF's /terminate the P-CSCF "
                 "ends the call towards the far end and deletes its rtpengine session")
        members_before = fs_conference_count(rooms[0])
        rec.stop()                       # this step reads the UE's PDUs itself
        t8 = time.time()
        ue._pti = (getattr(ue, "_pti", 0) % 254) + 1
        ue.send_nas(build_ul_nas_transport(build_pdu_session_release_request(2, ue._pti), 2))
        released = []
        end = time.time() + timeout
        while time.time() < end and not released:
            pdu = ue.next_pdu(max(0.2, end - time.time()), (PC_PDU_SESSION_RESOURCE_RELEASE,))
            if pdu is None:
                break
            released = answer_release(ue, pdu)
        up.stop()                        # the UE address is gone with the PDU session
        up = None
        dialogs.remove(d3)               # no BYE: that is the point of this step
        deleted = False
        log8 = ""
        end = time.time() + timeout
        while time.time() < end and not deleted:
            time.sleep(0.5)
            log8 = _pcscf_log(t8 - 0.5)
            deleted = f"deleted rtpengine session of call {ci3}" in log8
        ended = f"ended dialog of call {ci3}" in log8
        members_after = fs_conference_count(rooms[0])
        end = time.time() + timeout
        while (members_after or 0) > 0 and members_before and time.time() < end:
            time.sleep(0.5)
            members_after = fs_conference_count(rooms[0])
            ended = ended or f"ended dialog of call {ci3}" in _pcscf_log(t8 - 0.5)
        terminated = re.search(r"N5: PCF terminated AppSession \S+ of UE " + re.escape(ue_ip), log8)
        sessions = rtpengine_sessions()
        still = sessions is not None and ci3 in sessions
        errs = []
        if not released:
            errs.append("core did not release PDU session 2 (no PDUSessionResourceReleaseCommand)")
        if not terminated:
            errs.append("P-CSCF logged no PCF termination for the UE: " + _terminate_diag(log8))
        if not ended:
            errs.append(f"P-CSCF did not end the dialog of Call-ID {ci3} (no BYE to the far end)")
        if members_before and (members_after or 0) > 0:
            errs.append(f"far end still in the call: conference {rooms[0]} has {members_after} member(s) "
                        f"(was {members_before})")
        if not deleted:
            errs.append(f"P-CSCF did not delete the rtpengine session of Call-ID {ci3}")
        if still:
            errs.append(f"rtpengine still has the session of Call-ID {ci3}: its media keeps streaming "
                        "to the dead UE address")
        if errs:
            _step(results, 8, name8, "fail", "; ".join(errs))
        else:
            _step(results, 8, name8, "pass",
                  f"PDU session {released} released; P-CSCF ended the dialog (BYE) and deleted the "
                  f"rtpengine session of {ci3}"
                  + (f"; conference {rooms[0]} members {members_before} -> {members_after}"
                     if members_before is not None else "")
                  + ("; rtpengine no longer lists it" if sessions is not None else ""))
        out["ok"] = all(x["status"] == "pass" for x in results)
        return out
    except Exception as e:
        _step(results, 0, "Test execution", "fail", f"{type(e).__name__}: {e}")
        return out
    finally:
        try:
            for d in list(dialogs):
                sip.end_dialog(d, tolerate_timeout=True)
            if sip:
                sip.unregister()
                sip.disconnect()
        except Exception:
            pass
        if rec:
            out["qos_events"] = [{"t": round(e["t"], 1), "add": e["add"], "release": e["release"]} for e in rec.events]
            rec.stop()
        if up:
            up.stop()
        try:
            ue.deregister()
        except Exception:
            pass
        conn.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="N5 AppSession sharing with call waiting (P-CSCF, end to end)")
    p.add_argument("--amf-ip", default=os.getenv("AMF_IP", "172.22.1.10"))
    p.add_argument("--base", type=int, default=960)
    p.add_argument("--msisdn", default=None)
    p.add_argument("--mcc", default=os.getenv("MCC", "001"))
    p.add_argument("--mnc", default=os.getenv("MNC", "01"))
    p.add_argument("--tac", type=int, default=int(os.getenv("TAC", "1")))
    p.add_argument("--upf-ip", default=os.getenv("UPF_IP", "172.22.1.8"),
                   help="UPF N3 to send uplink G-PDUs to (the IMS UPF's own address)")
    p.add_argument("--pcscf-ip", default=os.getenv("PCSCF_IP", "172.22.1.21"))
    p.add_argument("--pyhss-ip", default=os.getenv("PYHSS_IP", "172.22.1.18"))
    p.add_argument("--mysql-ip", default=os.getenv("MYSQL_IP", "172.22.1.17"))
    p.add_argument("--ims-domain", default=os.getenv("IMS_DOMAIN", "ims.mnc001.mcc001.3gppnetwork.org"))
    p.add_argument("--rooms", default=None, help="two conference rooms, e.g. 1018,1019")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    nib = int(os.getenv("NIB", "1"))
    rooms = tuple(a.rooms.split(",")) if a.rooms else (f"1{nib:02d}8", f"1{nib:02d}9")
    res = run(a.amf_ip, base=a.base, msisdn=a.msisdn, mcc=a.mcc, mnc=a.mnc, tac=a.tac,
              upf_ip=a.upf_ip, pcscf_ip=a.pcscf_ip, pyhss_ip=a.pyhss_ip, mysql_ip=a.mysql_ip,
              ims_domain=a.ims_domain, rooms=rooms, timeout=a.timeout)
    if a.json:
        print(json.dumps(res))
    else:
        for s in res["steps"]:
            print(f"step {s['step']} {s['status'].upper():4} {s['name']}: {s['detail']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
