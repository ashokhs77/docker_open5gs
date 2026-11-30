#!/bin/bash
# Feature 32: UPF ignores non-IP / malformed G-PDUs from the RAN (core only)
#
# A field gNB forwarded RAN-internal control PDUs from the UE to the core as
# G-PDUs on N3 (16-byte non-IP payloads, right after a voice QoS flow was
# added). If the UPF answers them with a GTP-U Error Indication, the gNB
# deletes the tunnel and the phone loses its downlink (call fails with 408).
# This feature replays those exact frames on a live tunnel of a simulated UE.
#
# OPT-IN: run with  --feature gpdu_junk_5g
#
# Needs: amf, smf, upf, pcf, mongo running; N3 of the UPF reachable from the
# test container (UPF_IP). Uses load subscriber IMSI 001010000000901.
#
# Tests:
#   TC-1: Simulator frames verified against the field gNB capture
#   TC-2: UE registers, IMS PDU session and voice QoS flow set up
#   TC-3: Control - UPF answers a G-PDU on an UNKNOWN tunnel with Error
#         Indication (TS 29.281), so the probe can see Error Indications
#   TC-4: No Error Indication for the junk on the LIVE tunnel
#   TC-5: Core takes no NGAP action on the UE because of the junk
#   TC-6: Session still works (voice flow released and added again)
#   TC-7: UPF log shows the junk was discarded by the malformed-G-PDU check
#         (base/patches 0002 / open5gs commit with upf_gpdu_payload_is_ip)
#
# See test/VONR_SECOND_CALL_BEARER_KB.md.

set +e

run_gpdu_junk_5g_tests() {
    start_feature "UPF ignores malformed G-PDUs (5G core only)"

    local gj_base="${GPDU_JUNK_BASE:-901}"
    local gj_json="" gj_started="" need_live=false n

    for n in 2 3 4 5 6 7; do
        should_run_test "$n" && need_live=true
    done

    if should_run_test 1; then
        _TEST_NUM=1
        local st_out
        st_out=$(cd /opt/test && python3 -m ue_sim.gpdu_junk_5g --self-test 2>&1 | grep -v CryptoMobile)
        if printf '%s' "$st_out" | grep -q "self-test PASSED"; then
            pass "Simulator frames verified: $(printf '%s' "$st_out" | tail -1)"
        else
            fail "G-PDU junk simulator self-test failed" "$(printf '%s' "$st_out" | tail -5)"
        fi
    fi

    if $need_live; then
        local missing="" c
        for c in amf smf upf pcf mongo; do
            container_is_running "$c" || missing="$missing $c"
        done
        if [ -n "$missing" ]; then
            for n in 2 3 4 5 6 7; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    skip "G-PDU junk step" "required container(s) not running:${missing}"
                fi
            done
            end_feature
            return
        fi
        # Dedicated test subscriber with the voice/video PCC rules N5 needs
        # (same provisioning as feature 31).
        printf 'var LOAD_BASE=%s;var LOAD_COUNT=1;\n' "$gj_base" \
            | cat - /opt/test/ueransim/provision_5g_range.js \
            | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
        local gj_imsi gj_pcc
        gj_imsi=$(printf '00101%010d' "$gj_base")
        gj_pcc=$(docker exec -i mongo mongo open5gs --quiet 2>&1 <<GJJS
var rule = function (idx, prio) { return {
  qos: { index: NumberInt(idx),
         arp: { priority_level: NumberInt(prio), pre_emption_capability: NumberInt(2), pre_emption_vulnerability: NumberInt(2) },
         mbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } },
         gbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } } },
  flow: [] }; };
var res = db.subscribers.updateOne({ imsi: "${gj_imsi}" },
  { \$set: { "slice.\$[].session.\$[s].pcc_rule": [rule(1, 2), rule(2, 4)] } },
  { arrayFilters: [{ "s.name": "ims" }] });
print("pcc_rules_set matched=" + res.matchedCount + " modified=" + res.modifiedCount);
GJJS
)
        append_report_block "Test subscriber PCC rules" "imsi-${gj_imsi}: ${gj_pcc}"
        gj_started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        gj_json=$(cd /opt/test && python3 -m ue_sim.gpdu_junk_5g \
                    --amf-ip "$AMF_IP" --pcf-ip "${PCF_IP:-172.22.1.27}" \
                    --upf-ip "${UPF_IP:-172.22.1.8}" --base "$gj_base" --json 2>/dev/null | tail -1)
        append_report_block "G-PDU junk result (JSON)" "$gj_json"
        if ! printf '%s' "$gj_json" | jq -e '.steps' >/dev/null 2>&1; then
            for n in 2 3 4 5 6 7; do
                if should_run_test "$n"; then
                    _TEST_NUM=$n
                    fail "G-PDU junk test produced no result" \
                         "Run by hand: python3 -m ue_sim.gpdu_junk_5g --amf-ip $AMF_IP --upf-ip ${UPF_IP:-172.22.1.8} -v"
                fi
            done
            end_feature
            return
        fi
    fi

    # TC-2..TC-6 map to simulator steps 1..5.
    local step status name detail
    for n in 2 3 4 5 6; do
        if should_run_test "$n"; then
            _TEST_NUM=$n
            step=$((n - 1))
            status=$(printf '%s' "$gj_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].status // "missing"')
            name=$(printf '%s' "$gj_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].name // "step not reached"')
            detail=$(printf '%s' "$gj_json" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].detail // ""')
            case "$status" in
                pass) pass "${name}: ${detail}" ;;
                fail) fail "${name}" "${detail}" ;;
                skip) skip "${name}" "${detail}" ;;
                *)    skip "${name}" "not reached - an earlier step failed: $(printf '%s' "$gj_json" | jq -r '[.steps[] | select(.status=="fail")][0].detail // "see result JSON"')" ;;
            esac
        fi
    done

    # TC-7: which UPF code path discarded the junk.
    if should_run_test 7; then
        _TEST_NUM=7
        local teid upf_lines n_mal n_off n_inv n_ei
        teid=$(printf '%s' "$gj_json" | jq -r '.session_teid // ""')
        if [ -z "$teid" ] || [ "$teid" = "null" ]; then
            skip "UPF log check" "no live tunnel was set up"
        else
            upf_lines=$(docker logs --since "$gj_started" upf 2>&1 \
                | grep -E "Non-IP/malformed G-PDU|Off-filter G-PDU|Invalid packet|Invalid IPv[46]|Send Error Indication" | tail -20)
            append_report_block "UPF log since ${gj_started}" "${upf_lines:-<no matching lines>}"
            n_mal=$(printf '%s' "$upf_lines" | grep -c "Non-IP/malformed G-PDU")
            n_off=$(printf '%s' "$upf_lines" | grep -c "Off-filter G-PDU")
            n_inv=$(printf '%s' "$upf_lines" | grep -cE "Invalid packet|Invalid IPv[46]")
            n_ei=$(printf '%s' "$upf_lines" | grep -ci "Send Error Indication \[TEID:${teid}\]")
            if [ "$n_ei" -gt 0 ]; then
                fail "UPF sent Error Indication for the live tunnel ${teid}" \
                     "This UPF lacks both the off-filter and the malformed-G-PDU drop; a real gNB tears the tunnel down on this"
            elif [ "$n_mal" -gt 0 ]; then
                pass "UPF discarded the junk at the malformed-G-PDU check (${n_mal} log lines, rate-limited) before PDR matching; no Error Indication for ${teid}"
            elif docker logs upf 2>&1 | grep -q "Non-IP/malformed G-PDU"; then
                # The UPF logs the first 10 drops, then every 1000th, counted since it
                # started: on a re-run without a UPF restart this run's drops are silent.
                pass "UPF has the malformed-G-PDU check (logged earlier in this UPF's life; the log is rate-limited to the first 10 drops) and sent no Error Indication for ${teid}"
            else
                fail "UPF build lacks the malformed-G-PDU check" \
                     "no 'Non-IP/malformed G-PDU' line; off-filter drops: ${n_off}, rule-match 'Invalid' lines: ${n_inv}. Junk was not answered, but truncated IP on the default flow can still be forwarded to N6. Apply 0002-upf-drop-non-ip-gpdu.patch"
            fi
        fi
    fi

    end_feature
}
