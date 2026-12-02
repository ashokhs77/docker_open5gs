#!/bin/bash
# Feature 41: Audio -> video upgrade QoS signalling (5G core only)
#
# Replays what a VoNR call upgraded to video makes the core send, and checks
# every PDU Session Modification against the spec (ue_sim/video_upgrade_5g.py).
# The test plays the P-CSCF on N5 (create / PATCH merge-patch / delete, same
# bodies) and the gNB + UE on N2/N1 (simulated), so it checks the core alone
# and does not depend on N5_MEDIA_QOS in the P-CSCF.
#
# Field faults it catches (Nov 2026, real gNB): the existing audio QoS rule and
# flow re-sent as "Create new" on the upgrade (0 filters / stale filters kept),
# the unchanged audio QFI re-sent to the RAN, and packet filter IDs repeated
# across QoS rules of one PDU session (incl. the default rule's ID 1).
# See test/VONR_SECOND_CALL_BEARER_KB.md.
#
# Checks: TS 24.501 9.11.4.12 / 9.11.4.13 (QoS flow descriptions / rules),
#         TS 23.502 4.3.3.2 and TS 38.413 9.3.4.3 (what goes to the RAN).
#
# Needs: amf smf upf pcf mongo. Uses one dedicated load subscriber
# (IMSI 001010000000980 by default, VIDEO_UPGRADE_BASE to change).
#
# Tests:
#   TC-1:  Simulator self-test (rule/filter parsing, spec checks)
#   TC-2:  UE registered, IMS PDU session
#   TC-3:  Audio call: voice QoS flow created with packet filters
#   TC-4:  Upgrade to video (audio unchanged): only the video flow is new
#   TC-5:  Call end: voice and video QoS flows released
#   TC-6:  Second audio call: filter IDs unique, never the default rule's
#   TC-7:  Upgrade with audio on new ports: audio rule REPLACED, RAN gets video only
#   TC-8:  Call end after the upgrade: both QoS flows released
#   TC-9:  Repeated audio -> video -> end cycles stay spec-valid
#   TC-10: UE deletes voice and video rules in one request (5GSM cause #83):
#          both flows released with the UE's PTI, PDU session kept
#   TC-11: Rejected UE request (delete the default rule): REJECT, session still works
#   TC-12: SMF log has no QoS errors
#   TC-13: No NF crash or restart
#
# TC-10/11 replay the 30 Nov 2026 field fault: a UE that missed an end-of-call
# delete asked to delete rules 2 and 3 when the next call re-created them; the
# SMF rejected it (#96) and cleared the PDU session internally (404 afterwards,
# IMS lost).

set +e

run_video_upgrade_5g_tests() {
    start_feature "Video upgrade QoS signalling (5G core only)"
    local base="${VIDEO_UPGRADE_BASE:-980}" missing="" c js snap n st_out

    if should_run_test 1; then
        _TEST_NUM=1
        st_out=$(cd /opt/test && python3 -m ue_sim.video_upgrade_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "$(printf '%s' "$st_out" | tail -1)"
        else
            fail "Video upgrade simulator self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    for c in amf smf upf pcf mongo; do
        container_is_running "$c" || missing="$missing $c"
    done
    if [ -n "$missing" ]; then
        for n in $(seq 2 13); do should_run_test "$n" && { _TEST_NUM=$n; skip "Video upgrade" "container(s) not running:${missing}"; }; done
        end_feature; return
    fi
    local live=false
    for n in $(seq 2 13); do should_run_test "$n" && live=true; done
    $live || { end_feature; return; }

    snap=$(rb_snapshot amf smf upf pcf)
    # 5QI 1 (voice) and 5QI 2 (video) PCC rules on the IMS DNN, as for a VoNR subscriber.
    append_report_block "Test subscriber" "$(rb_provision "$base" pcc)"
    js=$(rb_sim video_upgrade_5g --amf-ip "$AMF_IP" --pcf-ip "${PCF_IP:-172.22.1.27}" --base "$base")
    append_report_block "Video upgrade result (JSON)" "$js"
    if ! printf '%s' "$js" | jq -e '.steps' >/dev/null 2>&1; then
        rb_fail_range "Run by hand: python3 -m ue_sim.video_upgrade_5g --amf-ip $AMF_IP --pcf-ip ${PCF_IP:-172.22.1.27} -v" \
            2 3 4 5 6 7 8 9 10 11 12
    else
        # TC-2..TC-12 = simulator steps 1..11
        rb_run_steps "$js" 2 12 1
    fi
    rb_health_tc 13 "$snap"
    end_feature
}
