#!/bin/bash
# Feature 31: VoNR dedicated-bearer cycle (core only, simulated gNB + UE)
#
# Reproduces what a SECOND VoNR call does to the core - add a voice QoS flow,
# release it, add one again on the same IMS PDU session - with a simulated
# gNB/UE that answers every request itself. No real radio is involved, so the
# result shows the behaviour of the core alone.
#
# OPT-IN: run with  --feature bearer_cycle_5g  (not part of any bundle; TC-6
# deliberately sends the non-standard release reply seen from the field gNB
# and, on a core without the SMF fix, makes the SMF drop the TEST session).
#
# Needs: amf, smf, upf, pcf, mongo running. Does not need UERANSIM, IMS or a
# gNB. Uses one dedicated load subscriber (IMSI 001010000000900 by default).
#
# Tests:
#   TC-1: Simulator codecs verified against messages captured from a real gNB
#   TC-2: UE registers and establishes its IMS PDU session
#   TC-3: First voice authorization (N5) makes the core ADD a QoS flow
#   TC-4: Removing it makes the core RELEASE the flow (standard gNB reply)
#   TC-5: Second voice authorization makes the core ADD a QoS flow again
#   TC-6: Release answered the way the field gNB does (released QFI listed as
#         added/modified)
#   TC-7: Core still serves the session after that non-standard reply
#   TC-8: SMF log is consistent with the result
#
# TC-2..TC-5 passing = the core handles add / release / re-add correctly when
# the RAN answers per TS 38.413. See test/VONR_SECOND_CALL_BEARER_KB.md.

set +e

run_bearer_cycle_5g_tests() {
    start_feature "VoNR Bearer Cycle (5G core only)"

    local bc_base="${BEARER_CYCLE_BASE:-900}"
    local bc_json="" bc_started="" bc_ran=false
    local need_live=false n
    for n in 2 3 4 5 6 7 8; do
        should_run_test "$n" && need_live=true
    done

    # TC-1: offline codec check (no core needed)
    if should_run_test 1; then
        _TEST_NUM=1
        local st_out
        st_out=$(cd /opt/test && python3 -m ue_sim.bearer_cycle_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "Simulator codecs verified: $(printf '%s' "$st_out" | tail -1)"
        else
            fail "Bearer-cycle simulator self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    if $need_live; then
        local missing="" c
        for c in amf smf upf pcf mongo; do
            container_is_running "$c" || missing="$missing $c"
        done
        if [ -n "$missing" ]; then
            for n in 2 3 4 5 6 7 8; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    skip "Bearer cycle step" "required container(s) not running:${missing}"
                fi
            done
            end_feature
            return
        fi
        # Dedicated test subscriber (idempotent; other subscribers untouched).
        printf 'var LOAD_BASE=%s;var LOAD_COUNT=1;\n' "$bc_base" \
            | cat - /opt/test/ueransim/provision_5g_range.js \
            | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
        # The PCF authorizes N5 media only against a PCC rule of the matching
        # QoS index on the subscriber's IMS session ("No PCC Rule in DB"
        # otherwise). Give the test subscriber the voice (5QI 1) and video
        # (5QI 2) rules a VoNR subscriber has. Rules without flows are not
        # installed at session setup; they only parameterize N5 requests.
        local bc_imsi bc_pcc
        bc_imsi=$(printf '00101%010d' "$bc_base")
        bc_pcc=$(docker exec -i mongo mongo open5gs --quiet 2>&1 <<BCJS
var rule = function (idx, prio) { return {
  qos: { index: NumberInt(idx),
         arp: { priority_level: NumberInt(prio), pre_emption_capability: NumberInt(2), pre_emption_vulnerability: NumberInt(2) },
         mbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } },
         gbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } } },
  flow: [] }; };
// Positional update: leaves every other field (and its int32 type) untouched.
var res = db.subscribers.updateOne({ imsi: "${bc_imsi}" },
  { \$set: { "slice.\$[].session.\$[s].pcc_rule": [rule(1, 2), rule(2, 4)] } },
  { arrayFilters: [{ "s.name": "ims" }] });
print("pcc_rules_set matched=" + res.matchedCount + " modified=" + res.modifiedCount);
BCJS
)
        append_report_block "Test subscriber PCC rules" "imsi-${bc_imsi}: ${bc_pcc}"
        bc_started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        bc_json=$(cd /opt/test && python3 -m ue_sim.bearer_cycle_5g \
                    --amf-ip "$AMF_IP" --pcf-ip "${PCF_IP:-172.22.1.27}" \
                    --base "$bc_base" --json 2>/dev/null | tail -1)
        bc_ran=true
        append_report_block "Bearer cycle result (JSON)" "$bc_json"
        if ! printf '%s' "$bc_json" | jq -e '.steps' >/dev/null 2>&1; then
            for n in 2 3 4 5 6 7 8; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    fail "Bearer cycle produced no result" \
                         "Run by hand for details: python3 -m ue_sim.bearer_cycle_5g --amf-ip $AMF_IP --pcf-ip ${PCF_IP:-172.22.1.27} -v"
                fi
            done
            end_feature
            return
        fi
    fi

    # TC-2..TC-7 map to simulator steps 1..6.
    local step status detail name
    for n in 2 3 4 5 6 7; do
        if should_run_test "$n"; then
            _TEST_NUM=$n
            step=$((n - 1))
            status=$(printf '%s' "$bc_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].status // "missing"')
            name=$(printf '%s' "$bc_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].name // "step not reached"')
            detail=$(printf '%s' "$bc_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].detail // ""')
            case "$status" in
                pass) pass "${name}: ${detail}" ;;
                fail) fail "${name}" "${detail}" ;;
                *)    skip "${name}" "not reached - an earlier step failed: $(printf '%s' "$bc_json" | jq -r '[.steps[] | select(.status=="fail")][0].detail // "see result JSON"')" ;;
            esac
        fi
    done

    # TC-8: SMF log evidence for the test subscriber during the run.
    if should_run_test 8; then
        _TEST_NUM=8
        local imsi outcome qfis smf_lines dropped
        imsi=$(printf '%s' "$bc_json" | jq -r '.imsi // ""')
        outcome=$(printf '%s' "$bc_json" | jq -r '.nonstandard_release_reply // "not-reached"')
        qfis=$(printf '%s' "$bc_json" | jq -r '.qfi_sequence | map(tostring) | join(", ")')
        smf_lines=$(docker logs --since "$bc_started" smf 2>&1 \
            | grep -E "imsi-${imsi}|State machine exception|Cannot handle NGAP" \
            | grep -E "No QoS flow|State machine exception|Cannot handle NGAP|Removed Session|handled as" \
            | tail -8)
        append_report_block "SMF log for imsi-${imsi} since ${bc_started}" "${smf_lines:-<no matching lines>}"
        dropped=false
        printf '%s' "$smf_lines" | grep -qE "No QoS flow \(|State machine exception" && dropped=true
        case "$outcome" in
            tolerated)
                if $dropped; then
                    fail "SMF log contradicts the result" "session reported as kept, but the SMF logged: $(printf '%s' "$smf_lines" | head -2)"
                else
                    pass "SMF kept the session throughout (QFIs assigned in order: ${qfis}); no 'No QoS flow' / state-machine error for imsi-${imsi}"
                fi ;;
            session-dropped)
                if $dropped; then
                    pass "SMF log confirms the cause: the non-standard release reply made the SMF raise 'No QoS flow' and remove the session (QFIs before that: ${qfis}). This build lacks the ngap-handler.c tolerance fix"
                else
                    fail "Session lost without the expected SMF error" "no 'No QoS flow' line found for imsi-${imsi}; inspect: docker logs --since ${bc_started} smf"
                fi ;;
            *)
                skip "SMF log check" "cycle did not reach the non-standard reply step (QFIs so far: ${qfis:-none})" ;;
        esac
    fi

    end_feature
}
