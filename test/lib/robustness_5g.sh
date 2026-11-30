#!/bin/bash
# Shared helpers for the 5G robustness / negative features (36-40).

# Report simulator steps as test cases.
# rb_run_steps <json> <first_tc> <last_tc> <first_step>
#   TC first_tc maps to step first_step, and so on.
rb_run_steps() {
    local js="$1" first="$2" last="$3" step0="$4" n step status name detail failed
    failed=$(printf '%s' "$js" | jq -r '[.steps[] | select(.status=="fail")][0].detail // "see result JSON"' 2>/dev/null)
    for n in $(seq "$first" "$last"); do
        should_run_test "$n" || continue
        _TEST_NUM=$n
        step=$(( step0 + n - first ))
        status=$(printf '%s' "$js" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].status // "missing"' 2>/dev/null)
        name=$(printf '%s' "$js" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].name // "step not reached"' 2>/dev/null)
        detail=$(printf '%s' "$js" | jq -r --argjson s "$step" '[.steps[] | select(.step==$s)][0].detail // ""' 2>/dev/null)
        case "$status" in
            pass) pass "${name}: ${detail}" ;;
            fail) fail "${name}" "${detail}" ;;
            skip) skip "${name}" "${detail}" ;;
            *)    skip "${name}" "not reached - an earlier step failed: ${failed}" ;;
        esac
    done
}

# Fail every TC in a range (simulator produced no JSON). rb_fail_range <reason> <tcs...>
rb_fail_range() {
    local reason="$1" n; shift
    for n in "$@"; do
        should_run_test "$n" || continue
        _TEST_NUM=$n
        fail "Simulator produced no result" "$reason"
    done
}

# Snapshot "name=restarts" for running containers. rb_snapshot <containers...>
rb_snapshot() {
    local c out=""
    for c in "$@"; do
        container_is_running "$c" && out="$out $c=$(container_restart_count "$c")"
    done
    echo "$out"
}

# TC: every container in the snapshot still running with the same restart count.
# rb_health_tc <tc> "<snapshot>"
rb_health_tc() {
    local tc="$1" snap="$2" e c n bad="" ok=""
    should_run_test "$tc" || return 0
    _TEST_NUM=$tc
    for e in $snap; do
        c=${e%%=*}; n=${e#*=}
        if ! container_is_running "$c"; then
            bad="$bad $c(down)"
        elif [ "$(container_restart_count "$c")" != "$n" ]; then
            bad="$bad $c(restarts $n->$(container_restart_count "$c"))"
        else
            ok="$ok $c"
        fi
    done
    if [ -z "$bad" ]; then
        pass "No crash or restart afterwards:${ok}"
    else
        fail "Network function crashed or restarted during the test" "${bad# }"
    fi
}

# Provision one load subscriber (internet + ims). With "pcc", add the voice/video
# PCC rules N5 needs on the ims session. rb_provision <msin> [pcc]
rb_provision() {
    local base="$1" imsi
    imsi=$(printf '00101%010d' "$base")
    printf 'var LOAD_BASE=%s;var LOAD_COUNT=1;\n' "$base" \
        | cat - /opt/test/ueransim/provision_5g_range.js \
        | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
    [ "$2" = "pcc" ] || { echo "imsi-${imsi} provisioned"; return; }
    docker exec -i mongo mongo open5gs --quiet 2>&1 <<RBJS | tail -1
var rule = function (idx, prio) { return {
  qos: { index: NumberInt(idx),
         arp: { priority_level: NumberInt(prio), pre_emption_capability: NumberInt(2), pre_emption_vulnerability: NumberInt(2) },
         mbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } },
         gbr: { downlink: { value: NumberInt(128), unit: NumberInt(1) }, uplink: { value: NumberInt(128), unit: NumberInt(1) } } },
  flow: [] }; };
var res = db.subscribers.updateOne({ imsi: "${imsi}" },
  { \$set: { "slice.\$[].session.\$[s].pcc_rule": [rule(1, 2), rule(2, 4)] } },
  { arrayFilters: [{ "s.name": "ims" }] });
print("imsi-${imsi}: pcc_rules_set matched=" + res.matchedCount + " modified=" + res.modifiedCount);
RBJS
}

# Run a ue_sim module, return its last JSON line. rb_sim <module> <args...>
rb_sim() {
    local mod="$1"; shift
    (cd /opt/test && python3 -m "ue_sim.${mod}" "$@" --json 2>/dev/null | tail -1)
}
