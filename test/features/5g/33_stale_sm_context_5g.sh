#!/bin/bash
# Feature 33: NEGATIVE - AMF holds a PDU session the SMF has lost
#
# Field case 2026-11-19 (Core_side_Nov19_ViNR_03.pcap): the SMF had removed a
# phone's IMS PDU session on its own side while the AMF kept it. When the
# phone asked for IMS again with the same PSI, the AMF tried to release the
# old SM context (duplicate PSI), got 404 from the SMF and answered with NGAP
# ErrorIndication (protocol / semantic-error). The phone got no answer and
# stayed without IMS until it deregistered.
#
# Expected (TS 24.501 5.4.5.2.3): the AMF releases the old session and
# processes the new request. Needs the AMF fix in src/amf/nsmf-handler.c
# (log: "Duplicated PDU session release failed ... released locally,
# creating new SM context").
#
# OPT-IN: run with  --feature stale_sm_context_5g  (not part of any bundle).
#   !!! It RESTARTS THE SMF CONTAINER: every UE on this core loses its PDU
#   !!! sessions. Do not run it on a core that serves real phones.
#
# Needs: amf, smf, upf, pcf, nrf, mongo running and the Docker socket.
# Does not need UERANSIM, IMS or a gNB. Uses one dedicated load subscriber
# (IMSI 001010000000901 by default, STALE_SM_BASE to change).
#
# Tests:
#   TC-1: Simulator self-test (decodes the field ErrorIndication)
#   TC-2: UE registers and establishes its IMS PDU session (PSI 2)
#   TC-3: SMF restart: SMF loses the SM context, AMF keeps it
#   TC-4: Re-requested PSI gets a new PDU session, no ErrorIndication  [the fix]
#   TC-5: The new session is served by the SMF (voice QoS flow added)
#   TC-6: AMF/SMF logs are consistent with the result

set +e

run_stale_sm_context_5g_tests() {
    start_feature "Stale SM context after SMF loss (5G, negative)"

    local ss_base="${STALE_SM_BASE:-901}"
    local ss_json="" ss_started="" need_live=false n
    for n in 2 3 4 5 6; do
        should_run_test "$n" && need_live=true
    done

    # TC-1: offline check (no core needed)
    if should_run_test 1; then
        _TEST_NUM=1
        local st_out
        st_out=$(cd /opt/test && python3 -m ue_sim.stale_sm_context_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "Simulator verified: $(printf '%s' "$st_out" | tail -1)"
        else
            fail "Stale-SM-context simulator self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    if $need_live; then
        local missing="" c
        for c in amf smf upf pcf nrf mongo; do
            container_is_running "$c" || missing="$missing $c"
        done
        if [ -n "$missing" ]; then
            for n in 2 3 4 5 6; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    skip "Stale SM context step" "required container(s) not running:${missing}"
                fi
            done
            end_feature
            return
        fi
        # Dedicated test subscriber (idempotent; other subscribers untouched).
        printf 'var LOAD_BASE=%s;var LOAD_COUNT=1;\n' "$ss_base" \
            | cat - /opt/test/ueransim/provision_5g_range.js \
            | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
        # TC-5 asks the PCF for a voice flow; it needs the voice PCC rule on the
        # subscriber's IMS session (same rule a VoNR subscriber has).
        local ss_imsi ss_pcc
        ss_imsi=$(printf '00101%010d' "$ss_base")
        ss_pcc=$(docker exec -i mongo mongo open5gs --quiet 2>&1 <<SSJS
var rule = { qos: { index: NumberInt(1),
  arp: { priority_level: NumberInt(2), pre_emption_capability: NumberInt(2), pre_emption_vulnerability: NumberInt(2) },
  mbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } },
  gbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } } },
  flow: [] };
var res = db.subscribers.updateOne({ imsi: "${ss_imsi}" },
  { \$set: { "slice.\$[].session.\$[s].pcc_rule": [rule] } },
  { arrayFilters: [{ "s.name": "ims" }] });
print("pcc_rules_set matched=" + res.matchedCount + " modified=" + res.modifiedCount);
SSJS
)
        append_report_block "Test subscriber PCC rules" "imsi-${ss_imsi}: ${ss_pcc}"
        ss_started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        ss_json=$(cd /opt/test && python3 -m ue_sim.stale_sm_context_5g \
                    --amf-ip "$AMF_IP" --pcf-ip "${PCF_IP:-172.22.1.27}" \
                    --base "$ss_base" --json 2>/dev/null | tail -1)
        append_report_block "Stale SM context result (JSON)" "$ss_json"
        if ! printf '%s' "$ss_json" | jq -e '.steps' >/dev/null 2>&1; then
            for n in 2 3 4 5 6; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    fail "Stale SM context run produced no result" \
                         "Run by hand for details: python3 -m ue_sim.stale_sm_context_5g --amf-ip $AMF_IP --pcf-ip ${PCF_IP:-172.22.1.27} -v"
                fi
            done
            end_feature
            return
        fi
    fi

    # TC-2..TC-5 map to simulator steps 1..4.
    local step status detail name
    for n in 2 3 4 5; do
        if should_run_test "$n"; then
            _TEST_NUM=$n
            step=$((n - 1))
            status=$(printf '%s' "$ss_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].status // "missing"')
            name=$(printf '%s' "$ss_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].name // "step not reached"')
            detail=$(printf '%s' "$ss_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].detail // ""')
            case "$status" in
                pass) pass "${name}: ${detail}" ;;
                fail) fail "${name}" "${detail}" ;;
                *)    skip "${name}" "not reached - an earlier step failed: $(printf '%s' "$ss_json" | jq -r '[.steps[] | select(.status=="fail")][0].detail // "see result JSON"')" ;;
            esac
        fi
    done

    # TC-6: AMF/SMF log evidence for the re-request.
    if should_run_test 6; then
        _TEST_NUM=6
        local outcome amf_lines smf_lines
        outcome=$(printf '%s' "$ss_json" | jq -r '.outcome // "not-reached"')
        amf_lines=$(docker logs --since "$ss_started" amf 2>&1 | sed -E 's/\x1b\[[0-9;]*m//g' \
            | grep -E "DUPLICATED_PDU_SESSION_ID|Duplicated PDU session release failed|Error Indication \[state:19\]" \
            | tail -6)
        smf_lines=$(docker logs --since "$ss_started" smf 2>&1 | sed -E 's/\x1b\[[0-9;]*m//g' \
            | grep -E "Not found \[.*/sm-contexts/" | tail -4)
        append_report_block "AMF log since ${ss_started}" "${amf_lines:-<no matching lines>}"
        append_report_block "SMF log since ${ss_started}" "${smf_lines:-<no matching lines>}"
        case "$outcome" in
            recovered)
                if printf '%s' "$amf_lines" | grep -q "released locally, creating new SM context"; then
                    pass "AMF log confirms the recovery: duplicate-PSI release failed at the SMF, AMF released the stale context locally and created a new one"
                elif printf '%s' "$amf_lines" | grep -q "Error Indication \[state:19\]"; then
                    fail "AMF log contradicts the result" "session reported as recovered, but the AMF logged: $(printf '%s' "$amf_lines" | grep 'state:19' | head -1)"
                else
                    pass "New session created; the AMF log shows no ErrorIndication for the duplicate PSI (recovery line not in the log window)"
                fi ;;
            error-indication)
                if printf '%s' "$amf_lines" | grep -q "Error Indication \[state:19\]"; then
                    pass "Logs confirm the defect: AMF 'Error Indication [state:19]' after the SMF answered 404 ($(printf '%s' "$smf_lines" | head -1 | grep -oE 'Not found \[[^]]*\]')). This build lacks the AMF duplicate-PSI fix"
                else
                    fail "ErrorIndication without the expected AMF log line" "no 'Error Indication [state:19]' in the AMF log; inspect: docker logs --since ${ss_started} amf"
                fi ;;
            *)
                skip "AMF/SMF log check" "run did not reach the re-request (outcome: ${outcome})" ;;
        esac
    fi

    end_feature
}
