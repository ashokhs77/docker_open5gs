#!/bin/bash
# Feature 39: NEGATIVE - NG Reset and SCTP loss from the gNB
#
# A simulated gNB with three UEs sends a partial NG Reset, a reset-all, and
# finally drops its SCTP association with an ABORT. The AMF must acknowledge,
# release only what was reset, let the UEs register again and accept the gNB
# back. Covers what NGAP/N2 conformance TC-10 can only skip.
# (ue_sim/core_robustness_5g.py --case reset)
#
# Tests:
#   TC-1:  NGReset codec self-test
#   TC-2:  Three UEs registered with an IMS PDU session
#   TC-3:  Partial NG Reset (UE A) acknowledged             [TS 38.413 8.7.4]
#   TC-4:  UE B unaffected by the partial reset
#   TC-5:  UE A re-registers and gets IMS again
#   TC-6:  NG Reset (reset-all) acknowledged
#   TC-7:  UEs re-register and get IMS after reset-all
#   TC-8:  SCTP ABORT, then a new association: NG Setup accepted  [TS 38.413 8.7.1]
#   TC-9:  UE re-registers with IMS on the new association
#   TC-10: No NF crash or restart

set +e

run_ng_reset_5g_tests() {
    start_feature "NG Reset and SCTP loss (5G, negative)"
    local base="${NG_RESET_BASE:-975}" js snap n c missing="" i
    if should_run_test 1; then
        _TEST_NUM=1
        local st; st=$(cd /opt/test && python3 -m ue_sim.core_robustness_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st" | grep -q "self-test PASSED"; then pass "$(printf '%s' "$st" | tail -1)"
        else fail "core_robustness_5g self-test failed" "$(printf '%s' "$st" | tail -4)"; fi
    fi
    for c in amf smf upf pcf mongo; do container_is_running "$c" || missing="$missing $c"; done
    if [ -n "$missing" ]; then
        for n in $(seq 2 10); do should_run_test "$n" && { _TEST_NUM=$n; skip "NG Reset" "container(s) not running:${missing}"; }; done
        end_feature; return
    fi
    snap=$(rb_snapshot amf smf upf)
    for i in 0 1 2; do rb_provision $(( base + i )) >/dev/null; done
    js=$(rb_sim core_robustness_5g --case reset --amf-ip "$AMF_IP" --base "$base")
    append_report_block "NG Reset result (JSON)" "$js"
    if printf '%s' "$js" | jq -e '.steps' >/dev/null 2>&1; then
        rb_run_steps "$js" 2 9 1
    else
        rb_fail_range "Run by hand: python3 -m ue_sim.core_robustness_5g --case reset -v" 2 3 4 5 6 7 8 9
    fi
    rb_health_tc 10 "$snap"
    end_feature
}
