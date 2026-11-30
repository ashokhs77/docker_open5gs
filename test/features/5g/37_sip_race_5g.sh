#!/bin/bash
# Feature 37: SIP race conditions through the P-CSCF (P-CSCF -> FreeSWITCH path)
#
# Field-style timing races a UE produces over a lossy radio. Each is judged by
# the SIPp result AND by leak checks: P-CSCF active dialogs (kamcmd
# dlg.stats_active) and FreeSWITCH channels must return to the baseline.
#
# Tests:
#   TC-1: INVITE retransmission burst (3 identical INVITEs): one leg, no 5xx
#   TC-2: CANCEL right after INVITE: no stuck dialog / channel
#   TC-3: CANCEL after 200 OK: CANCEL answered (200/481), dialog ends cleanly
#   TC-4: Overlapping re-INVITEs (glare): dialog survives, ends cleanly   [RFC 3261 14.1/14.2]
#   TC-5: ACK withheld 8 s (late 2xx retransmissions, Rev54 [LATE_2XX]): call completes
#   TC-6: P-CSCF / FreeSWITCH healthy, no dialog or channel leak overall
#
# Settings: SIP_RACE_ROOM (default 1<NIB>5), SIP_RACE_HOLD (seconds, default 3)

set +e

# P-CSCF uses ims_dialog: its counter is the "active_dialogs" statistic.
_race_dlg() {
    docker exec pcscf kamcmd stats.get_statistics all 2>/dev/null \
        | grep -iE 'active_?dialogs' | head -1 | grep -oE '[0-9]+' | tail -1
}
_race_chan() {
    docker exec freeswitch /usr/local/freeswitch/bin/fs_cli -x "show channels count" 2>/dev/null         | grep -oE '[0-9]+ total' | grep -oE '[0-9]+' | head -1
}
# Evidence for a failed scenario: SIPp's own log tail and the SIP message flow.
_race_diag() {
    local scn="${1%.xml}"
    append_report_block "SIPp ${scn} (tail)" "$(tail -12 /tmp/${scn}_sipp.log 2>/dev/null)"
    append_report_block "SIP flow ${scn}" "$(grep -E '^(SIP/2.0 [0-9]+|(INVITE|ACK|BYE|CANCEL) sip)' /tmp/${scn}_msg.log 2>/dev/null | tail -20)"
    # Server side of the same call: what the P-CSCF and FreeSWITCH did with it.
    local ci
    ci=$(grep -m1 -iE '^Call-ID:' /tmp/${scn}_msg.log 2>/dev/null | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r')
    if [ -n "$ci" ]; then
        append_report_block "P-CSCF log for ${ci}" "$(docker logs --since 3m pcscf 2>&1 | grep -F "$ci" | tail -25)"
        append_report_block "FreeSWITCH log for ${ci}" "$(docker logs --since 3m freeswitch 2>&1 | grep -F "$ci" | tail -15)"
    fi
}
# Wait until dialogs/channels are back to baseline. Echoes "dlg=<n> chan=<n>"; rc 0 if clean.
_race_settle() {
    local d0="$1" c0="$2" w=0 d c
    while [ $w -lt 15 ]; do
        d=$(_race_dlg); c=$(_race_chan)
        if { [ -z "$d0" ] || [ "${d:-0}" -le "$d0" ]; } && { [ -z "$c0" ] || [ "${c:-0}" -le "$c0" ]; }; then
            echo "dlg=${d:-?} chan=${c:-?}"; return 0
        fi
        sleep 1; w=$((w + 1))
    done
    echo "dlg=${d:-?} (baseline ${d0:-?}) chan=${c:-?} (baseline ${c0:-?})"; return 1
}
# Run one race scenario. _race_sipp <scenario> <port> <extra sipp args...>; sets RACE_RC, RACE_MSG
_race_sipp() {
    local scn="$1" port="$2"; shift 2
    local tmp="/tmp/${scn%.xml}_5g.xml"
    sed "s/IMS_DOMAIN/${IMS_DOMAIN:-ims.mnc001.mcc001.3gppnetwork.org}/g" "/opt/test/scenarios/$scn" > "$tmp"
    RACE_MSG="/tmp/${scn%.xml}_msg.log"; rm -f "$RACE_MSG"
    sipp "${PCSCF_IP}:${PCSCF_PORT:-5060}" -sf "$tmp" -s "$_RACE_ROOM" -i "$LOCAL_IP" -p "$port" \
        -m 1 -l 1 -d $(( ${SIP_RACE_HOLD:-3} * 1000 )) -timeout 45 -timeout_error \
        -trace_msg -message_file "$RACE_MSG" "$@" >/tmp/${scn%.xml}_sipp.log 2>&1
    RACE_RC=$?
}

run_sip_race_5g_tests() {
    start_feature "SIP race conditions (5G IMS)"
    local nib="${NIB:-1}" snap d0 c0 st c n
    _RACE_ROOM="${SIP_RACE_ROOM:-1$(printf '%02d' "$nib")5}"
    for c in pcscf freeswitch; do
        if ! container_is_running "$c"; then
            for n in $(seq 1 6); do should_run_test "$n" && { _TEST_NUM=$n; skip "SIP race" "container $c not running"; }; done
            end_feature; return
        fi
    done
    snap=$(rb_snapshot pcscf freeswitch scscf)
    d0=$(_race_dlg); c0=$(_race_chan)
    append_report_block "Baseline" "room ${_RACE_ROOM}; P-CSCF active dialogs ${d0:-unknown}; FreeSWITCH channels ${c0:-unknown}"

    if should_run_test 1; then
        _TEST_NUM=1
        local tmid peak=0 x
        sed "s/IMS_DOMAIN/${IMS_DOMAIN:-ims.mnc001.mcc001.3gppnetwork.org}/g" /opt/test/scenarios/race_invite_retrans.xml > /tmp/race_invite_retrans_5g.xml
        ( sipp "${PCSCF_IP}:${PCSCF_PORT:-5060}" -sf /tmp/race_invite_retrans_5g.xml -s "$_RACE_ROOM" -i "$LOCAL_IP" -p 7901 \
            -m 1 -l 1 -d 4000 -timeout 45 -timeout_error -trace_msg -message_file /tmp/race_invite_retrans_msg.log \
            >/tmp/race_invite_retrans_sipp.log 2>&1; echo $? > /tmp/race_invite_retrans.rc ) &
        tmid=$!
        for x in 1 2 3 4; do sleep 1; c=$(_race_chan); [ "${c:-0}" -gt "$peak" ] && peak=$c; done
        wait $tmid
        RACE_RC=$(cat /tmp/race_invite_retrans.rc 2>/dev/null)
        local n5xx; n5xx=$(grep -cE '^SIP/2.0 5[0-9][0-9]' /tmp/race_invite_retrans_msg.log 2>/dev/null)
        st=$(_race_settle "$d0" "$c0")
        local legs=$(( peak - ${c0:-0} ))
        if [ "$RACE_RC" = "0" ] && [ "${n5xx:-0}" -eq 0 ] && { [ -z "$c0" ] || [ "$legs" -le 1 ]; }; then
            pass "INVITE retransmission burst absorbed: call answered, no 5xx, ${legs} FreeSWITCH leg(s) (${st})"
        else
            fail "INVITE retransmission burst not absorbed" \
                 "sipp rc=${RACE_RC}, 5xx responses=${n5xx:-0}, FreeSWITCH legs=${legs} (expected 1); ${st}"
            _race_diag race_invite_retrans.xml
        fi
    fi

    if should_run_test 2; then
        _TEST_NUM=2
        _race_sipp race_cancel_early.xml 7902 -default_behaviors none
        local won="answered first"
        grep -qE '^SIP/2.0 487' "$RACE_MSG" 2>/dev/null && won="CANCEL won (487)"
        if st=$(_race_settle "$d0" "$c0"); then
            pass "CANCEL right after INVITE: ${won}; no stuck dialog or channel (${st})"
        else
            fail "CANCEL right after INVITE leaked state" "${won}; ${st}; sipp rc=${RACE_RC}"
            _race_diag race_cancel_early.xml
        fi
    fi

    if should_run_test 3; then
        _TEST_NUM=3
        _race_sipp race_cancel_after_200.xml 7903
        local cans; cans=$(grep -B12 -E '^CSeq: 1 CANCEL' "$RACE_MSG" 2>/dev/null | grep -oE '^SIP/2.0 (200|481)' | head -1)
        if st=$(_race_settle "$d0" "$c0") && [ "$RACE_RC" = "0" ]; then
            pass "CANCEL after 200 OK answered (${cans:-200/481}); dialog ACKed and BYEd cleanly (${st})"
        else
            fail "CANCEL after 200 OK broke the dialog" "sipp rc=${RACE_RC}; ${st}"
            _race_diag race_cancel_after_200.xml
        fi
    fi

    if should_run_test 4; then
        _TEST_NUM=4
        _race_sipp race_reinvite_glare.xml 7904 -default_behaviors none
        local g491 g500
        g491=$(grep -cE '^SIP/2.0 491' "$RACE_MSG" 2>/dev/null); g500=$(grep -cE '^SIP/2.0 500' "$RACE_MSG" 2>/dev/null)
        if st=$(_race_settle "$d0" "$c0") && [ "$RACE_RC" = "0" ]; then
            pass "Overlapping re-INVITEs: dialog survived and ended with BYE 200 (second re-INVITE got 491 x${g491:-0} / 500 x${g500:-0}; ${st})"
        else
            fail "Overlapping re-INVITEs broke the call" "sipp rc=${RACE_RC} (BYE not answered?); 491 x${g491:-0}, 500 x${g500:-0}; ${st}"
            _race_diag race_reinvite_glare.xml
        fi
    fi

    if should_run_test 5; then
        _TEST_NUM=5
        local t5; t5=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        _race_sipp race_late_ack.xml 7905 -default_behaviors none
        local late; late=$(docker logs --since "$t5" pcscf 2>&1 | grep -c '\[LATE_2XX\]')
        if st=$(_race_settle "$d0" "$c0") && [ "$RACE_RC" = "0" ]; then
            pass "ACK withheld 8 s: call completed and ended cleanly; P-CSCF dropped ${late} stale 2xx retransmission(s) [LATE_2XX] (${st})"
        else
            fail "Late ACK broke the call" "sipp rc=${RACE_RC}; [LATE_2XX] drops ${late}; ${st}"
            _race_diag race_late_ack.xml
        fi
    fi

    if should_run_test 6; then
        local final
        if final=$(_race_settle "$d0" "$c0"); then
            rb_health_tc 6 "$snap"
        else
            _TEST_NUM=6
            fail "Dialog or channel leak after the race battery" "$final"
        fi
    fi
    end_feature
}
