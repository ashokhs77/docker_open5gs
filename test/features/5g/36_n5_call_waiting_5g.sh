#!/bin/bash
# Feature 36: N5 AppSession sharing with call waiting (Rev54 P-CSCF ref count)
#
# All calls of one UE share ONE N5 AppSession (keyed by UE IP). Before Rev54,
# ending one of two parallel calls deleted it and released the voice QoS flow
# the other call still used. Driven end to end through the real P-CSCF:
# simulated gNB/UE + IMS PDU session, a GTP-U/TUN user plane in the test
# container, IMS AKA registration and two parallel conference calls
# (ue_sim/n5_call_waiting_5g.py).
#
# Needs: amf smf upf pcf pcscf icscf scscf freeswitch pyhss mongo mysql.
#
# Tests:
#   TC-1: UE registered, IMS PDU session, user plane up
#   TC-2: IMS registration (SIP REGISTER + AKA) over the PDU session
#   TC-3: Call 1: P-CSCF N5 makes the core add a voice QoS flow
#   TC-4: Call 2 (call waiting): P-CSCF reuses the UE's AppSession
#   TC-5: End call 1: AppSession kept, voice QoS flow NOT released
#   TC-6: End call 2: AppSession terminated, voice QoS flow released
#   TC-7: Call 3: voice QoS flow and a media session in rtpengine
#   TC-8: UE loses its IMS PDU session (no BYE): PCF /terminate -> P-CSCF ends the
#         call (BYE to the far end) and deletes
#         the call's rtpengine session (ViNR_01, 2026-12-01: media kept streaming
#         to the dead UE address)
#   TC-9: No NF crash or restart

set +e

run_n5_call_waiting_5g_tests() {
    start_feature "N5 AppSession sharing with call waiting (5G)"
    local base="${N5CW_BASE:-960}" missing="" c js snap n
    for c in amf smf upf pcf pcscf scscf freeswitch pyhss mongo rtpengine; do
        container_is_running "$c" || missing="$missing $c"
    done
    if [ -n "$missing" ]; then
        for n in $(seq 1 9); do should_run_test "$n" && { _TEST_NUM=$n; skip "N5 call waiting" "container(s) not running:${missing}"; }; done
        end_feature; return
    fi
    # Which mode is the P-CSCF actually running? (N5_MEDIA_QOS=0 adds this define)
    local no_media_qos=0
    docker exec pcscf grep -q '^#!define N5_NO_MEDIA_QOS' /etc/kamailio_pcscf/pcscf.cfg 2>/dev/null && no_media_qos=1
    append_report_block "P-CSCF call media QoS" "$([ "$no_media_qos" = 1 ] && echo 'N5_MEDIA_QOS=0 (workaround): no voice QoS flow expected' || echo 'N5_MEDIA_QOS=1: voice QoS flow expected per call')"
    snap=$(rb_snapshot amf smf upf pcf pcscf scscf freeswitch)
    append_report_block "Test subscriber" "$(rb_provision "$base" pcc)"
    js=$(rb_sim n5_call_waiting_5g --amf-ip "$AMF_IP" --base "$base" --upf-ip "${UPF_IP:-172.22.1.8}" \
            --pcscf-ip "$PCSCF_IP" --pyhss-ip "${PYHSS_IP:-172.22.1.18}" --mysql-ip "${MYSQL_IP:-172.22.1.17}" \
            --ims-domain "${IMS_DOMAIN:-ims.mnc001.mcc001.3gppnetwork.org}")
    append_report_block "N5 call waiting result (JSON)" "$js"
    if ! printf '%s' "$js" | jq -e '.steps' >/dev/null 2>&1; then
        rb_fail_range "Run by hand: python3 -m ue_sim.n5_call_waiting_5g -v" 1 2 3 4 5 6 7 8
    elif [ "$no_media_qos" = 1 ]; then
        # N5_MEDIA_QOS=0 workaround: the call must come up with NO voice QoS flow.
        rb_run_steps "$js" 1 2 1
        if should_run_test 3; then
            _TEST_NUM=3
            local s3 d3
            s3=$(printf '%s' "$js" | jq -r '[.steps[] | select(.step==3)][0].status // "missing"')
            d3=$(printf '%s' "$js" | jq -r '[.steps[] | select(.step==3)][0].detail // ""')
            if [ "$s3" = fail ] && printf '%s' "$d3" | grep -q 'call up, but no QoS-flow add'; then
                pass "N5_MEDIA_QOS=0: call answered on the IMS default QoS flow, no voice QoS-flow add sent to the gNB (workaround active)"
            elif [ "$s3" = pass ]; then
                fail "N5_MEDIA_QOS=0 but the core still added a voice QoS flow" "$d3 - P-CSCF not recreated after the .env change?"
            else
                fail "N5_MEDIA_QOS=0: call did not come up" "${d3:-step 3 not reached}"
            fi
        fi
        for n in 4 5 6 7 8; do
            should_run_test "$n" && { _TEST_NUM=$n; skip "N5 AppSession sharing" "N5_MEDIA_QOS=0: P-CSCF requests no call media QoS, so there is no call AppSession to share or to clean up"; }
        done
    else
        rb_run_steps "$js" 1 8 1
    fi
    rb_health_tc 9 "$snap"
    end_feature
}
