#!/bin/bash
# Feature 34: NEGATIVE - NGAP ErrorIndication sent by the gNB to the AMF
#
# A simulated gNB sends the AMF every kind of ErrorIndication a gNB can send
# (TS 38.413 8.7.4 / 9.2.7.1) and the test probes what the AMF did with the
# UE context. See ue_sim/ran_error_indication_5g.py for the full rationale.
#
# open5gs AMF behaviour: a UE-associated ErrorIndication -> LOCAL release
# (PDU sessions deactivated at the SMF, NG context dropped, UE to CM-IDLE,
# no UEContextReleaseCommand). Without UE IDs it is only logged.
#
# OPT-IN: run with  --feature ran_error_indication_5g. Safe on a shared core:
# it uses its own simulated gNBs and test subscribers (IMSI 001010000000910..
# 921 by default, RAN_EI_5G_BASE to change) and restarts nothing.
#
# Tests:
#   TC-1:  Self-test: all ErrorIndication variants encode/decode
#   TC-2:  Non-UE-associated (no UE IDs)                      -> UE kept   [strict]
#   TC-3:  Valid UE IDs, radioNetwork/radio-connection-with-ue-lost        [report]
#   TC-4:  Valid UE IDs, transport/transport-resource-unavailable          [report]
#   TC-5:  Valid UE IDs, nas/normal-release                                [report]
#   TC-6:  Valid UE IDs, protocol/semantic-error                           [report]
#   TC-7:  Valid UE IDs, protocol/abstract-syntax-error-falsely-constructed [report]
#   TC-8:  Valid UE IDs, misc/unspecified                                  [report]
#   TC-9:  Valid UE IDs, Cause IE omitted                                  [report]
#   TC-10: Unknown AMF-UE-NGAP-ID                             -> UE kept   [strict]
#   TC-11: RAN-UE-NGAP-ID only                                             [report]
#   TC-12: UE's AMF-UE-NGAP-ID with a wrong RAN-UE-NGAP-ID                 [report]
#   TC-13: UE's IDs sent from ANOTHER gNB                     -> UE kept   [strict]
#   TC-14: AMF healthy afterwards (no restart, new NG Setup accepted, log evidence)
#
# [report] tests pass when the AMF stays consistent (UE kept and served, or
# released and able to register again); the detail says which it did.

set +e

_RAN_EI_5G_KEYS=(non_ue radio_lost transport nas protocol abstract_syntax misc
                 no_cause unknown_amf_id ran_id_only wrong_ran_id other_gnb)

run_ran_error_indication_5g_tests() {
    start_feature "gNB ErrorIndication handling (5G, negative)"

    local base="${RAN_EI_5G_BASE:-910}" json="" started="" need_live=false n
    for n in $(seq 2 14); do should_run_test "$n" && need_live=true; done

    if should_run_test 1; then
        _TEST_NUM=1
        local st_out
        st_out=$(cd /opt/test && python3 -m ue_sim.ran_error_indication_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "Codec verified: $(printf '%s' "$st_out" | tail -1)"
        else
            fail "ErrorIndication codec self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    if $need_live; then
        local missing="" c
        for c in amf smf upf mongo; do
            container_is_running "$c" || missing="$missing $c"
        done
        if [ -n "$missing" ]; then
            for n in $(seq 2 14); do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    skip "ErrorIndication scenario" "required container(s) not running:${missing}"
                fi
            done
            end_feature
            return
        fi
        printf 'var LOAD_BASE=%s;var LOAD_COUNT=%s;\n' "$base" "${#_RAN_EI_5G_KEYS[@]}" \
            | cat - /opt/test/ueransim/provision_5g_range.js \
            | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
        started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        json=$(cd /opt/test && python3 -m ue_sim.ran_error_indication_5g \
                 --amf-ip "$AMF_IP" --base "$base" --json 2>/dev/null | tail -1)
        append_report_block "gNB ErrorIndication battery (JSON)" "$json"
        if ! printf '%s' "$json" | jq -e '.scenarios' >/dev/null 2>&1; then
            for n in $(seq 2 14); do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    fail "ErrorIndication battery produced no result" \
                         "Run by hand: python3 -m ue_sim.ran_error_indication_5g --amf-ip $AMF_IP -v"
                fi
            done
            end_feature
            return
        fi
    fi

    # TC-2..TC-13: one scenario each
    local i key status title detail
    for i in "${!_RAN_EI_5G_KEYS[@]}"; do
        n=$((i + 2))
        should_run_test "$n" || continue
        _TEST_NUM=$n
        key="${_RAN_EI_5G_KEYS[$i]}"
        status=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].status // "missing"')
        title=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].title // $k')
        detail=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].detail // ""')
        case "$status" in
            pass) pass "${title}: ${detail}" ;;
            fail) fail "${title}" "${detail}" ;;
            *)    skip "${title}" "scenario not run: $(printf '%s' "$json" | jq -r '.error // "see result JSON"')" ;;
        esac
    done

    # TC-14: AMF health + log evidence
    if should_run_test 14; then
        _TEST_NUM=14
        local running restarted ngs released logs
        running=$(printf '%s' "$json" | jq -r '.health.amf_running // "unknown"')
        restarted=$(printf '%s' "$json" | jq -r '.health.amf_restarted // false')
        ngs=$(printf '%s' "$json" | jq -r '.health.ng_setup_after // false')
        logs=$(docker logs --since "$started" amf 2>&1 | sed -E 's/\x1b\[[0-9;]*m//g' \
               | grep -cE "Performing local release")
        released=$(printf '%s' "$json" | jq -r '[.scenarios[] | select(.handling=="released")] | length')
        append_report_block "AMF ErrorIndication log lines since ${started}" \
            "$(docker logs --since "$started" amf 2>&1 | sed -E 's/\x1b\[[0-9;]*m//g' \
               | grep -E "ErrorIndication|Performing local release|No RAN UE Context|Cause\[Group" | tail -40)"
        if [ "$running" = "true" ] && [ "$restarted" = "false" ] && [ "$ngs" = "true" ]; then
            pass "AMF stayed up through the battery (no restart, new NG Setup accepted); ${released} scenario(s) released the UE, AMF logged ${logs} local release(s)"
        else
            fail "AMF not healthy after the ErrorIndication battery" "running=${running} restarted=${restarted} ng_setup_after=${ngs}"
        fi
    fi

    end_feature
}
