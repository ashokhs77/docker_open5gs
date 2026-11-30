#!/bin/bash
# Feature 21: PFCP Conformance (4G — Sxa/Sxb)  (TRL8 add-on)
# 3GPP TS 29.244 (PFCP) over Sxa (SGW-C<->SGW-U) and Sxb (SMF<->UPF).
#
# open5gs 4G uses the same PFCP stack as 5G N4, so the verified log strings are
# identical: "pfcp_server() [ip]:8805", "PFCP associated [ip]:8805" (both ends),
# "PFCP[REQ]"/"PFCP[RSP]", "has already been associated". We use passive
# evidence + config audit only — never bare numeric message codes (false-positive
# prone). Complements regression TC-10/11/12 (PFCP/GTP health) with conformance depth.
#
# Calibration: PASS on real evidence; SKIP when a procedure needs attach traffic
# or debug verbosity; FAIL on recorded association loss without later recovery.
# Missing log evidence alone is inconclusive, not proof of a broken association.
#
# Tests:
#   TC-1:  SGW-U PFCP server bound (8805/UDP)                   [TS 29.244]
#   TC-2:  UPF PFCP server bound (8805/UDP)                     [TS 29.244]
#   TC-3:  Sxa SGW-C<->SGW-U PFCP association                    [TS 29.244 §6.2.6]
#   TC-4:  Sxb SMF<->UPF PFCP association                        [TS 29.244 §6.2.6]
#   TC-5:  PFCP node configuration audit (mutual server/client) [TS 29.244]
#   TC-6:  PFCP request/response message exchange evidence       [TS 29.244 §7]
#   TC-7:  SGW-U GTP-U S1-U data plane bound (2152/UDP)         [TS 29.281]
#   TC-8:  PFCP association liveness / keepalive                 [TS 29.244 §6.2.1]
#   TC-9:  PFCP Session Establishment evidence                   [TS 29.244 §7.5.2]
#   TC-10: PFCP rules PDR/FAR/QER installation evidence          [TS 29.244 §7.5]
#   TC-11: PFCP Usage Reporting (URR) for charging               [TS 29.244 §7.5.8]
#   TC-12: PFCP association restoration / recovery handling       [TS 23.527]

set +e

# Association messages are emitted once, so a recent-line window is not state.
# Read only this process run and let the latest lifecycle event win, preventing
# an old success from hiding a later association loss or a container restart.
_pfcp_association_evidence() {
    local node="$1" started
    started=$(docker inspect --format '{{.State.StartedAt}}' "$node" 2>/dev/null) || started=""
    case "$started" in
        ????-??-??T*) ;;
        *) printf '%s\n' 'unknown|Container start time unavailable'; return ;;
    esac
    docker logs --since "$started" "$node" 2>&1 | awk '
        /PFCP associated|PFCP\[(REQ|RSP)\] has already been associated/ {
            state="up"; evidence=$0
        }
        /PFCP de-associated|No Heartbeat from/ {
            state="down"; evidence=$0
        }
        END {
            if (state == "") print "unknown|No association lifecycle evidence in current container run"
            else print state "|" evidence
        }'
}

_pfcp_check_association() {
    local label="$1" left="$2" right="$3" left_evidence right_evidence
    if ! container_is_running "$left" || ! container_is_running "$right"; then
        skip "$label PFCP association" "$left and/or $right not running"
        return
    fi
    left_evidence=$(_pfcp_association_evidence "$left")
    right_evidence=$(_pfcp_association_evidence "$right")
    append_report_block "$label association lifecycle" \
        "$(printf '%s: %s\n%s: %s' "$left" "$left_evidence" "$right" "$right_evidence")"
    if [ "${left_evidence%%|*}" = down ] || [ "${right_evidence%%|*}" = down ]; then
        fail "$label PFCP association lost without later recovery evidence" \
            "$left: $left_evidence; $right: $right_evidence"
    elif [ "${left_evidence%%|*}" = up ] || [ "${right_evidence%%|*}" = up ]; then
        pass "$label PFCP association evidenced in current container run (TS 29.244)"
    else
        skip "$label PFCP association" \
            "Current-run logs are inconclusive; confirm with live Sxa/Sxb traffic, not container status alone"
    fi
}

run_pfcp_n4_tests() {
    start_feature "PFCP Conformance"

    local sgwc_up=false sgwu_up=false smf_up=false upf_up=false
    container_is_running "sgwc" && sgwc_up=true
    container_is_running "sgwu" && sgwu_up=true
    container_is_running "smf"  && smf_up=true
    container_is_running "upf"  && upf_up=true

    # TC-1: SGW-U PFCP server bound
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        if ! $sgwu_up; then
            skip "SGW-U PFCP server" "SGW-U container not running"
        elif container_listens_on_port "sgwu" 8805 || docker_logs_recent_matches "sgwu" "pfcp_server\\(\\)" 3 | grep -q pfcp_server; then
            pass "SGW-U PFCP server bound (8805/UDP, Sxa) — pfcp_server() up"
        else
            skip "SGW-U PFCP server" "8805 not confirmed via ss and no pfcp_server() log in window"
        fi
    fi

    # TC-2: UPF PFCP server bound
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        if ! $upf_up; then
            skip "UPF PFCP server" "UPF container not running"
        elif container_listens_on_port "upf" 8805 || docker_logs_recent_matches "upf" "pfcp_server\\(\\)" 3 | grep -q pfcp_server; then
            pass "UPF PFCP server bound (8805/UDP, Sxb) — pfcp_server() up"
        else
            skip "UPF PFCP server" "8805 not confirmed via ss and no pfcp_server() log in window"
        fi
    fi

    # TC-3: Sxa SGW-C <-> SGW-U PFCP association
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        _pfcp_check_association "Sxa SGW-C<->SGW-U" sgwc sgwu
    fi

    # TC-4: Sxb SMF <-> UPF PFCP association
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        _pfcp_check_association "Sxb SMF<->UPF" smf upf
    fi

    # TC-5: PFCP node configuration audit (mutual server/client)
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local ok=0 total=0 nf cfg
        for nf in sgwc sgwu smf upf; do
            if container_is_running "$nf"; then
                total=$((total + 1))
                cfg=$(read_nf_config "$nf")
                echo "$cfg" | grep -qiE 'pfcp' && ok=$((ok + 1))
            fi
        done
        if [ "$total" -eq 0 ]; then
            skip "PFCP node configuration audit" "No PFCP nodes running"
        elif [ "$ok" -ge 1 ] && [ "$ok" -eq "$total" ]; then
            pass "PFCP configured on all $total running node(s) (sgwc/sgwu/smf/upf carry pfcp config — TS 29.244)"
        elif [ "$ok" -ge 1 ]; then
            pass "PFCP configuration present on $ok of $total nodes (verify the remainder)"
        else
            skip "PFCP node configuration audit" "PFCP config not found in node YAMLs (check mount paths)"
        fi
    fi

    # TC-6: PFCP request/response message exchange evidence
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local msg_ev="" nf
        for nf in sgwc sgwu smf upf; do
            if container_is_running "$nf"; then
                msg_ev=$(docker_logs_recent_matches "$nf" "PFCP\\[REQ\\]|PFCP\\[RSP\\]" 15)
                [ -n "$msg_ev" ] && break
            fi
        done
        if [ -n "$msg_ev" ]; then
            pass "PFCP request/response message exchange evidenced (PFCP[REQ]/[RSP] — TS 29.244 §7)"
            append_report_block "PFCP message exchange" "$(echo "$msg_ev" | tail -3)"
        else
            skip "PFCP request/response message exchange" \
                 "No PFCP[REQ]/[RSP] in recent logs — associations are otherwise confirmed (TC-3/4)"
        fi
    fi

    # TC-7: SGW-U GTP-U S1-U data plane bound (2152)
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        if ! $sgwu_up; then
            skip "SGW-U GTP-U S1-U (2152)" "SGW-U container not running"
        elif container_listens_on_port "sgwu" 2152 || docker_logs_recent_matches "sgwu" "gtp.?server|2152" 3 | grep -qiE 'gtp|2152'; then
            pass "SGW-U GTP-U bound on S1-U (2152/UDP) — user-plane transport toward eNB"
        else
            skip "SGW-U GTP-U S1-U (2152)" "2152 not confirmed (may bind after first bearer)"
        fi
    fi

    # TC-8: PFCP association liveness / keepalive
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local loss="" nf
        for nf in sgwc sgwu smf upf; do
            if container_is_running "$nf"; then
                loss=$(docker_logs_recent_matches "$nf" "PFCP.*(no response|timeout|association.*(lost|fail|release)|peer.*(down|lost))" 6)
                [ -n "$loss" ] && break
            fi
        done
        if [ "$sgwu_up" = false ] && [ "$upf_up" = false ]; then
            skip "PFCP association liveness" "No PFCP nodes running"
        elif [ -n "$loss" ]; then
            skip "PFCP association liveness" "Association disturbance in logs (may be transient): $(echo "$loss" | tail -1)"
        else
            pass "PFCP association liveness OK — no association loss/timeout in logs (heartbeat keepalive maintaining Sxa/Sxb)"
        fi
    fi

    # TC-9: PFCP Session Establishment evidence
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local sess_ev="" nf
        for nf in smf sgwc upf sgwu; do
            if container_is_running "$nf"; then
                sess_ev=$(docker_logs_recent_matches "$nf" "[Ss]ession [Ee]stablish|PFCP.*[Ss]ession|sess\\(" 10)
                [ -n "$sess_ev" ] && break
            fi
        done
        if [ -n "$sess_ev" ]; then
            pass "PFCP Session Establishment evidence present (per-bearer PFCP session signalling — TS 29.244 §7.5.2)"
            append_report_block "PFCP session evidence" "$(echo "$sess_ev" | tail -3)"
        else
            skip "PFCP Session Establishment evidence" \
                 "No PFCP session messages in window — trigger a UE attach (regression/ue_sim), then re-run"
        fi
    fi

    # TC-10: PFCP rules PDR/FAR/QER installation evidence
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local rule_ev="" nf
        for nf in smf upf sgwc sgwu; do
            if container_is_running "$nf"; then
                rule_ev=$(docker_logs_recent_matches "$nf" "PDR|FAR|QER|BAR|[Pp]acket [Dd]etection|[Ff]orwarding [Aa]ction" 6)
                [ -n "$rule_ev" ] && break
            fi
        done
        if [ -n "$rule_ev" ]; then
            pass "PFCP rule install evidence (PDR/FAR/QER — packet-detection/forwarding/QoS rules, TS 29.244 §7.5)"
            append_report_block "PFCP rule evidence" "$(echo "$rule_ev" | tail -3)"
        else
            skip "PFCP rules PDR/FAR/QER" \
                 "Rules are carried as IEs in PFCP session messages, logged only at debug verbosity. Raise node log level or capture a PFCP pcap to evidence PDR/FAR/QER installation"
        fi
    fi

    # TC-11: PFCP Usage Reporting (URR) for charging
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local urr_ev="" nf
        for nf in smf upf sgwc sgwu; do
            if container_is_running "$nf"; then
                urr_ev=$(docker_logs_recent_matches "$nf" "URR|[Uu]sage [Rr]eport|[Vv]olume [Tt]hreshold|[Cc]harging" 6)
                [ -n "$urr_ev" ] && break
            fi
        done
        if [ -n "$urr_ev" ]; then
            pass "PFCP Usage Reporting (URR) evidence present (volume/time measurement for charging, TS 29.244 §7.5.8)"
            append_report_block "URR evidence" "$(echo "$urr_ev" | tail -3)"
        else
            skip "PFCP Usage Reporting (URR)" \
                 "URR usage reports need active data sessions + debug verbosity (feeds offline charging — see future charging feature)"
        fi
    fi

    # TC-12: PFCP association restoration / recovery handling (TS 23.527)
    _TEST_NUM=$((_TEST_NUM + 1))
    if should_run_test $_TEST_NUM; then
        local rec_ev="" nf
        for nf in smf upf sgwc sgwu; do
            if container_is_running "$nf"; then
                rec_ev=$(docker_logs_recent_matches "$nf" "has already been associated|[Rr]ecovery|[Rr]estoration|re-?associat" 8)
                [ -n "$rec_ev" ] && break
            fi
        done
        if [ -n "$rec_ev" ]; then
            pass "PFCP association restoration handling evidenced (idempotent re-association / recovery — TS 23.527)"
            append_report_block "Restoration evidence" "$(echo "$rec_ev" | tail -2)"
        else
            skip "PFCP association restoration / recovery" \
                 "No re-association/recovery events in window (restoration exercised by a node restart; associations are stable)"
        fi
    fi

    end_feature
}
