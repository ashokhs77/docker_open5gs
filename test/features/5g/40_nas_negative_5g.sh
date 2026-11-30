#!/bin/bash
# Feature 40: NEGATIVE - NAS / 5GSM error handling
#
# A registered simulated UE sends requests the core must reject or discard:
# unknown DNN, unsubscribed slice, reserved PSI, wrong NAS MAC, unprotected NAS
# after security, and a replayed message. A valid request in between proves the
# UE context survives. (ue_sim/core_robustness_5g.py --case nas)
#
# Tests:
#   TC-1: UE registered with an IMS PDU session
#   TC-2: Unknown DNN rejected with a cause                  [TS 24.501 6.4.1.4]
#   TC-3: Unsubscribed S-NSSAI rejected with a cause
#   TC-4: Reserved PSI 0 not accepted                        [TS 24.007 11.2.3.1b]
#   TC-5: Wrong NAS MAC discarded                            [TS 24.501 4.4.4.3, TS 33.501 6.4]
#   TC-6: Unprotected NAS after security discarded           [TS 24.501 4.4.4.3]
#   TC-7: Valid request afterwards accepted (context intact)
#   TC-8: Replayed NAS message (same COUNT) discarded         [TS 33.501 6.4.3.1]
#   TC-9: No NF crash or restart

set +e

run_nas_negative_5g_tests() {
    start_feature "NAS and 5GSM negatives (5G)"
    local base="${NAS_NEG_BASE:-970}" js snap n c missing=""
    for c in amf smf upf pcf mongo; do container_is_running "$c" || missing="$missing $c"; done
    if [ -n "$missing" ]; then
        for n in $(seq 1 9); do should_run_test "$n" && { _TEST_NUM=$n; skip "NAS negatives" "container(s) not running:${missing}"; }; done
        end_feature; return
    fi
    snap=$(rb_snapshot amf smf upf ausf udm)
    append_report_block "Test subscriber" "$(rb_provision "$base")"
    js=$(rb_sim core_robustness_5g --case nas --amf-ip "$AMF_IP" --base "$base")
    append_report_block "NAS negatives result (JSON)" "$js"
    if printf '%s' "$js" | jq -e '.steps' >/dev/null 2>&1; then
        rb_run_steps "$js" 1 8 1
    else
        rb_fail_range "Run by hand: python3 -m ue_sim.core_robustness_5g --case nas -v" 1 2 3 4 5 6 7 8
    fi
    rb_health_tc 9 "$snap"
    end_feature
}
