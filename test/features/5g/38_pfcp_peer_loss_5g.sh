#!/bin/bash
# Feature 38: NEGATIVE - PFCP peer loss (UPF / eUPF down)
#
# Pauses the UPF that serves the internet DNN (the eUPF when deployed, else the
# Open5GS UPF), so it stops answering PFCP. The SMF must detect the loss,
# reject new internet sessions cleanly instead of leaving the UE hanging or
# silently anchoring them on the other UPF, keep ims working (eUPF deployment)
# and recover after the peer is back. (ue_sim/core_robustness_5g.py --case pfcp)
#
#   !!! In a single-UPF deployment this interrupts the user plane of EVERY UE !!!
#
# Tests:
#   TC-1: UE registered with an internet PDU session
#   TC-2: SMF detects the PFCP peer loss (heartbeat)                 [TS 29.244 6.2.6]
#   TC-3: New internet session while the peer is down: clean reject  [TS 23.527 4.4]
#   TC-4: ims session on the other UPF still works (eUPF only)
#   TC-5: SMF re-associates after the peer is back
#   TC-6: New internet session accepted after recovery
#   TC-7: No NF crash or restart

set +e

run_pfcp_peer_loss_5g_tests() {
    start_feature "PFCP peer loss (5G, negative)"
    local base="${PFCP_LOSS_BASE:-980}" target="upf" peer="${UPF_IP:-172.22.1.8}" mode="" js snap n c missing=""
    if container_is_running eupf; then
        target="eupf"; mode="--eupf-mode"
        peer=$(docker inspect eupf --format '{{range $k,$v := .NetworkSettings.Networks}}{{if not (eq $k "docker_open5gs_n3lan")}}{{$v.IPAddress}}{{end}}{{end}}' 2>/dev/null)
    fi
    for c in amf smf "$target" mongo; do container_is_running "$c" || missing="$missing $c"; done
    if [ -n "$missing" ] || [ -z "$peer" ]; then
        for n in $(seq 1 7); do should_run_test "$n" && { _TEST_NUM=$n; skip "PFCP peer loss" "container(s) not running:${missing} ${peer:+}"; }; done
        end_feature; return
    fi
    snap=$(rb_snapshot amf smf upf eupf)
    append_report_block "Target" "pausing ${target} (PFCP ${peer}); $([ -n "$mode" ] && echo "eUPF deployment: internet on eUPF, ims on the Open5GS UPF" || echo "single-UPF deployment")"
    append_report_block "Test subscriber" "$(rb_provision "$base")"
    js=$(rb_sim core_robustness_5g --case pfcp --amf-ip "$AMF_IP" --base "$base" \
            --pfcp-target "$target" --pfcp-peer "$peer" $mode)
    # Never leave the target paused, whatever happened.
    docker unpause "$target" >/dev/null 2>&1
    append_report_block "PFCP peer loss result (JSON)" "$js"
    if printf '%s' "$js" | jq -e '.steps' >/dev/null 2>&1; then
        rb_run_steps "$js" 1 6 1
    else
        rb_fail_range "Run by hand: python3 -m ue_sim.core_robustness_5g --case pfcp -v" 1 2 3 4 5 6
    fi
    rb_health_tc 7 "$snap"
    end_feature
}
