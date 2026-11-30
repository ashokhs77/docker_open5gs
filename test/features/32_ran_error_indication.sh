#!/bin/bash
# Feature 32: NEGATIVE - S1AP ErrorIndication sent by the eNB to the MME
#
# A simulated eNB sends the MME every kind of ErrorIndication an eNB can send
# (TS 36.413 8.7.5 / 9.1.10.2) and the test probes what the MME did with the
# UE context. See ue_sim/ran_error_indication_4g.py for the full rationale.
#
# open5gs MME behaviour (2.7.7 and 2.8.0): ErrorIndication is NOT handled
# (src/mme/s1ap-sm.c "/* TODO */"), so every variant is expected to leave the
# UE context as it was. Compare with the 5G AMF, which performs a local
# release for a UE-associated ErrorIndication (feature ran_error_indication_5g).
#
# Runs in --bundle all, or alone with --feature ran_error_indication. Safe on a shared core: it
# uses its own simulated eNBs and one default test subscriber
# (Config.default_subscribers()[RAN_EI_4G_SUB], default index 2) and restarts
# nothing.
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
#   TC-10: Unknown MME-UE-S1AP-ID                             -> UE kept   [strict]
#   TC-11: eNB-UE-S1AP-ID only                                             [report]
#   TC-12: UE's MME-UE-S1AP-ID with a wrong eNB-UE-S1AP-ID                 [report]
#   TC-13: UE's IDs sent from ANOTHER eNB                     -> UE kept   [strict]
#   TC-14: MME healthy afterwards (no restart, new S1 Setup accepted, log evidence)

set +e

_RAN_EI_4G_KEYS=(non_ue radio_lost transport nas protocol abstract_syntax misc
                 no_cause unknown_mme_id enb_id_only wrong_enb_id other_enb)

run_ran_error_indication_tests() {
    start_feature "eNB ErrorIndication handling (4G, negative)"

    local json="" started="" need_live=false n
    for n in $(seq 2 14); do should_run_test "$n" && need_live=true; done

    if should_run_test 1; then
        _TEST_NUM=1
        local st_out
        st_out=$(cd /opt/test && python3 -m ue_sim.ran_error_indication_4g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "Codec verified: $(printf '%s' "$st_out" | tail -1)"
        else
            fail "ErrorIndication codec self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    if $need_live; then
        local missing="" c
        for c in mme; do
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
        started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        json=$(cd /opt/test && MME_IP="${MME_IP:-172.22.1.9}" LOCAL_IP="${LOCAL_IP:-172.22.1.200}" \
                 MCC="${MCC:-001}" MNC="${MNC:-01}" \
                 python3 -m ue_sim.ran_error_indication_4g --subscriber "${RAN_EI_4G_SUB:-2}" \
                 --json 2>/dev/null | tail -1)
        append_report_block "eNB ErrorIndication battery (JSON)" "$json"
        if ! printf '%s' "$json" | jq -e '.scenarios' >/dev/null 2>&1; then
            for n in $(seq 2 14); do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    fail "ErrorIndication battery produced no result" \
                         "Run by hand: python3 -m ue_sim.ran_error_indication_4g -v"
                fi
            done
            end_feature
            return
        fi
    fi

    local i key status title detail
    for i in "${!_RAN_EI_4G_KEYS[@]}"; do
        n=$((i + 2))
        should_run_test "$n" || continue
        _TEST_NUM=$n
        key="${_RAN_EI_4G_KEYS[$i]}"
        status=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].status // "missing"')
        title=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].title // $k')
        detail=$(printf '%s' "$json" | jq -r --arg k "$key" '[.scenarios[] | select(.key==$k)][0].detail // ""')
        case "$status" in
            pass) pass "${title}: ${detail}" ;;
            fail) fail "${title}" "${detail}" ;;
            *)    skip "${title}" "scenario not run: $(printf '%s' "$json" | jq -r '.error // "see result JSON"')" ;;
        esac
    done

    if should_run_test 14; then
        _TEST_NUM=14
        local running restarted s1s kept
        running=$(printf '%s' "$json" | jq -r '.health.mme_running // "unknown"')
        restarted=$(printf '%s' "$json" | jq -r '.health.mme_restarted // false')
        s1s=$(printf '%s' "$json" | jq -r '.health.s1_setup_after // false')
        kept=$(printf '%s' "$json" | jq -r '[.scenarios[] | select(.handling=="kept")] | length')
        append_report_block "MME log lines since ${started}" \
            "$(docker logs --since "$started" mme 2>&1 | sed -E 's/\x1b\[[0-9;]*m//g' \
               | grep -iE "ErrorIndication|Error Indication|No eNB UE Context|No MME UE Context" | tail -40)"
        if [ "$running" = "true" ] && [ "$restarted" = "false" ] && [ "$s1s" = "true" ]; then
            pass "MME stayed up through the battery (no restart, new S1 Setup accepted); UE context kept in ${kept} of ${#_RAN_EI_4G_KEYS[@]} scenario(s)"
        else
            fail "MME not healthy after the ErrorIndication battery" "running=${running} restarted=${restarted} s1_setup_after=${s1s}"
        fi
    fi

    end_feature
}
