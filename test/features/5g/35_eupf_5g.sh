#!/bin/bash
# Feature 35: eUPF data plane + throughput (sa-vonr-eupf-deploy.yaml)
#
# In the eUPF deployment the SMF anchors the internet DNN on the eUPF (eBPF/XDP)
# and keeps ims on the Open5GS UPF. Both advertise the eUPF's N3 address on the
# gNB LAN (docker network docker_open5gs_n3lan, ipvlan). The functional UERANSIM
# gNB sits on the docker bridge and cannot reach that address (an ipvlan parent
# cannot talk to its own children), so this feature brings up its OWN gNB with a
# second interface on the n3lan network. Container-to-container traffic between
# ipvlan children stays inside the host and still passes the eUPF's XDP hook.
#
# N6 side: the test container itself is the iperf3/ping server. It routes the
# test UE's address back via the eUPF bridge IP, and TX checksum offload is
# turned off on its interface for the run (eUPF wraps packets in XDP, so a
# partial checksum would reach the UE unfilled - same reason as eupf-host-setup).
#
# Throughput here is end-to-end through UERANSIM, whose userspace GTP-U is
# normally the bottleneck: the numbers are a floor for the eUPF, not its ceiling.
# TC-13 records CPU of eUPF vs the simulator to show which side is saturated.
#
# Part of --bundle all. Without an eUPF every TC is SKIPPED with the reason.
#
# Settings (.env or environment):
#   EUPF_TEST_GNB_N3_IP  REQUIRED for TC-6..TC-13: a FREE address in the eUPF N3
#                        subnet (EUPF_N3_SUBNET) for the test gNB. Checked with a
#                        ping before use; never pick an address used on the LAN.
#   EUPF_TEST_GNB_IP     test gNB bridge address (default <LOCAL_IP prefix>.225)
#   EUPF_TEST_BASE       test subscriber MSIN (default 940 -> IMSI 001010000000940)
#   EUPF_IPERF_DURATION  seconds per iperf3 run (default 10)
#   EUPF_UDP_RATE        offered downlink UDP rate (default 300M)
#   EUPF_MIN_UL_MBPS / EUPF_MIN_DL_MBPS  optional pass thresholds (default 0 = record only)
#   EUPF_MAX_UDP_LOSS    max UDP loss % for TC-12 (default 5)
#
# Tests:
#   TC-1:  eUPF container running, no restart loop
#   TC-2:  SMF has PFCP associations with both eUPF and Open5GS UPF
#   TC-3:  SMF DNN split: internet -> eUPF, ims -> Open5GS UPF
#   TC-4:  eBPF/XDP program attached on eUPF N3 and N6 interfaces
#   TC-5:  eUPF metrics / REST API reachable
#   TC-6:  Test gNB on the N3 LAN completes NG Setup
#   TC-7:  UE registers, internet PDU session established
#   TC-8:  UE -> N6 ping through the eUPF
#   TC-9:  Internet traffic carried by the eUPF, not the Open5GS UPF
#   TC-10: Uplink TCP throughput
#   TC-11: Downlink TCP throughput
#   TC-12: Downlink UDP at offered rate: throughput, loss, jitter
#   TC-13: CPU cost: eUPF vs simulator during downlink load
#   TC-14: eUPF healthy afterwards

set +e

_EUPF_GNB="nr-gnb-eupf"
_EUPF_UE="nr-ue-eupf"
_EUPF_PIDFILE="/tmp/eupf_iperf3.pid"
_EUPF_PORT=5320

# Latest PFCP state the SMF logged for peer $1: "associated", "de-associated" or "".
_eupf_pfcp_state() {
    docker logs smf 2>&1 | grep -E "PFCP (de-)?associated \[$1\]" | tail -1 \
        | grep -oE "PFCP (de-)?associated" | awk '{print $2}'
}

# Sum of all non-comment eUPF metric samples whose name mentions xdp/packet/rx/tx.
_eupf_metric_total() {
    curl -s -m 4 "http://$1:9091/metrics" 2>/dev/null \
        | awk '!/^#/ && tolower($1) ~ /xdp|packet|_rx|_tx/ { s += $NF } END { printf "%.0f", s + 0 }'
}

# Open5GS UPF internet TUN rx+tx packet counter.
_eupf_upf_tun_packets() {
    local ifn="${UPF_INTERNET_APN_IF_NAME:-ogstun}"
    docker exec upf sh -c "echo \$(( \$(cat /sys/class/net/${ifn}/statistics/rx_packets) + \$(cat /sys/class/net/${ifn}/statistics/tx_packets) ))" 2>/dev/null || echo 0
}

# "<cpu%> <cpu%> ..." for the given containers (one docker stats sample).
_eupf_cpu() {
    docker stats --no-stream --format '{{.Name}}={{.CPUPerc}}' "$@" 2>/dev/null | tr '\n' ' '
}

_eupf_teardown() {
    [ -f "$_EUPF_PIDFILE" ] && kill "$(cat "$_EUPF_PIDFILE")" 2>/dev/null
    rm -f "$_EUPF_PIDFILE"
    [ -n "$_EUPF_UE_IP" ] && ip route del "${_EUPF_UE_IP}/32" 2>/dev/null
    if [ -n "$_EUPF_OFFLOAD_IF" ] && [ -n "$_EUPF_IMG" ]; then
        docker run --rm --network "container:$(hostname)" --cap-add NET_ADMIN \
            --entrypoint ethtool "$_EUPF_IMG" -K "$_EUPF_OFFLOAD_IF" tx on >/dev/null 2>&1
    fi
    docker rm -f "$_EUPF_UE" "$_EUPF_GNB" >/dev/null 2>&1
    _EUPF_UE_IP=""; _EUPF_OFFLOAD_IF=""
}

# Skip TCs $2.. with reason $1.
_eupf_skip_range() {
    local reason="$1" n; shift
    for n in "$@"; do
        if should_run_test "$n"; then
            _TEST_NUM=$n
            skip "eUPF step" "$reason"
        fi
    done
}

# iperf3 from the UE to the test container. $@ = extra iperf3 args. Echoes JSON.
_eupf_iperf() {
    docker exec "$_EUPF_UE" iperf3 -c "$_EUPF_SRV_IP" -p "$_EUPF_PORT" -B "$_EUPF_UE_IP" \
        -t "${EUPF_IPERF_DURATION:-10}" -J "$@" 2>/dev/null
}

run_eupf_5g_tests() {
    start_feature "eUPF Data Plane (5G)"

    _EUPF_UE_IP=""; _EUPF_OFFLOAD_IF=""; _EUPF_IMG=""
    local eupf_br="" eupf_n3="" br_net="" n3_net="" n3_subnet="" restarts0 n

    if ! container_is_running eupf; then
        _eupf_skip_range "eUPF not deployed (no running 'eupf' container). Deploy with sa-vonr-eupf-deploy.yaml to test it" $(seq 1 14)
        end_feature
        return
    fi

    # Addresses straight from docker: bridge net + n3lan net of the eupf container.
    local line name ip
    while read -r name ip; do
        [ -z "$name" ] && continue
        case "$name" in
            *n3lan*) n3_net="$name"; eupf_n3="$ip" ;;
            *)       br_net="$name"; eupf_br="$ip" ;;
        esac
    done <<< "$(docker inspect eupf --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{$v.IPAddress}}{{"\n"}}{{end}}' 2>/dev/null)"
    [ -n "$n3_net" ] && n3_subnet=$(docker network inspect "$n3_net" --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' 2>/dev/null)
    _EUPF_IMG=$(docker inspect eupf --format '{{.Config.Image}}' 2>/dev/null)
    restarts0=$(container_restart_count eupf)
    append_report_block "eUPF topology" "bridge ${br_net}=${eupf_br}; N3 ${n3_net:-?}=${eupf_n3:-?} (subnet ${n3_subnet:-?}); image ${_EUPF_IMG}; Open5GS UPF ${UPF_IP}"

    # TC-1
    if should_run_test 1; then
        _TEST_NUM=1
        sleep 3
        if [ "$(container_restart_count eupf)" = "$restarts0" ] && container_is_running eupf; then
            pass "eUPF container running (restart count ${restarts0}, stable)"
        else
            fail "eUPF container restarting" "restart count moved from ${restarts0}; see docker logs eupf"
        fi
    fi

    # TC-2
    if should_run_test 2; then
        _TEST_NUM=2
        local st_e st_u
        st_e=$(_eupf_pfcp_state "$eupf_br"); st_u=$(_eupf_pfcp_state "$UPF_IP")
        if [ "$st_e" = "associated" ] && [ "$st_u" = "associated" ]; then
            pass "SMF PFCP associated with eUPF ${eupf_br} and Open5GS UPF ${UPF_IP}"
        else
            fail "SMF PFCP associations incomplete" "eUPF ${eupf_br}: ${st_e:-never}; UPF ${UPF_IP}: ${st_u:-never}"
        fi
    fi

    # TC-3
    if should_run_test 3; then
        _TEST_NUM=3
        local smf_cfg up_dnn eu_dnn
        smf_cfg=$(docker exec smf cat /open5gs/install/etc/open5gs/smf.yaml 2>/dev/null)
        up_dnn=$(printf '%s\n' "$smf_cfg" | grep -A1 -E "^\s*- address: ${UPF_IP}\s*$" | grep -oE "dnn:.*" | head -1)
        eu_dnn=$(printf '%s\n' "$smf_cfg" | grep -A1 -E "^\s*- address: ${eupf_br}\s*$" | grep -oE "dnn:.*" | head -1)
        append_report_block "SMF PFCP peers" "UPF ${UPF_IP}: ${up_dnn:-<none>}; eUPF ${eupf_br}: ${eu_dnn:-<none>}"
        if printf '%s' "$eu_dnn" | grep -q internet && printf '%s' "$up_dnn" | grep -q ims \
           && ! printf '%s' "$up_dnn" | grep -q internet; then
            pass "SMF DNN split: internet -> eUPF ${eupf_br}, ims -> Open5GS UPF ${UPF_IP}"
        else
            fail "SMF DNN split not as expected" "UPF: '${up_dnn}', eUPF: '${eu_dnn}' (smf_init.sh INTERNET_UPF_IP block)"
        fi
    fi

    # TC-4
    if should_run_test 4; then
        _TEST_NUM=4
        local xdp_lines xdp_n
        # "3: eth1@if7: <...> mtu 1500 xdpgeneric qdisc ... prog/xdp id 41 ..." -> "eth1 xdpgeneric"
        xdp_lines=$(docker exec eupf ip -o link show 2>/dev/null | grep -i xdp \
            | sed -E 's/^[0-9]+: ([^:@]+)[^ ]* .* (xdp[a-z]*) .*/\1 \2/')
        xdp_n=$(printf '%s' "$xdp_lines" | grep -c .)
        append_report_block "XDP attachments" "${xdp_lines:-<none>}"
        if [ "$xdp_n" -ge 2 ]; then
            pass "XDP program attached on ${xdp_n} eUPF interfaces (N3 + N6): $(printf '%s' "$xdp_lines" | tr '\n' ';')"
        else
            fail "XDP not attached on both eUPF interfaces" "found ${xdp_n}: ${xdp_lines:-none}"
        fi
    fi

    # TC-5
    if should_run_test 5; then
        _TEST_NUM=5
        local m_lines api_code
        m_lines=$(curl -s -m 4 "http://${eupf_br}:9091/metrics" 2>/dev/null | grep -vc '^#')
        api_code=$(curl -s -o /dev/null -w '%{http_code}' -m 4 "http://${eupf_br}:8181/api/v1/config" 2>/dev/null)
        if [ "${m_lines:-0}" -gt 0 ] || [ "$api_code" = "200" ]; then
            pass "eUPF management reachable: metrics ${m_lines:-0} samples on :9091, REST API /api/v1/config HTTP ${api_code}"
        else
            fail "eUPF metrics and API unreachable" "metrics samples ${m_lines:-0}, API HTTP ${api_code:-none} at ${eupf_br}"
        fi
    fi

    # ---- live data plane (TC-6..TC-14) ----
    local need_live=false
    for n in 6 7 8 9 10 11 12 13 14; do should_run_test "$n" && need_live=true; done
    if ! $need_live; then end_feature; return; fi

    local gnb_n3="${EUPF_TEST_GNB_N3_IP:-}"
    if [ -z "$gnb_n3" ] || [ -z "$n3_net" ]; then
        _eupf_skip_range "set EUPF_TEST_GNB_N3_IP to a FREE address in ${n3_subnet:-the eUPF N3 subnet} (test gNB N3 on the gNB LAN)" $(seq 6 13)
        _eupf_run_tc14 "$eupf_br" "$restarts0"
        end_feature
        return
    fi
    if ! python3 -c "import ipaddress,sys; sys.exit(0 if ipaddress.ip_address('$gnb_n3') in ipaddress.ip_network('$n3_subnet', strict=False) and '$gnb_n3' != '$eupf_n3' else 1)" 2>/dev/null; then
        _eupf_skip_range "EUPF_TEST_GNB_N3_IP=${gnb_n3} is not a usable address in ${n3_subnet}" $(seq 6 13)
        _eupf_run_tc14 "$eupf_br" "$restarts0"
        end_feature
        return
    fi
    if docker exec eupf ping -c 2 -W 1 "$gnb_n3" >/dev/null 2>&1; then
        _eupf_skip_range "EUPF_TEST_GNB_N3_IP=${gnb_n3} answers ping: already in use on the LAN, pick a free one" $(seq 6 13)
        _eupf_run_tc14 "$eupf_br" "$restarts0"
        end_feature
        return
    fi

    local gnb_br="${EUPF_TEST_GNB_IP:-${LOCAL_IP%.*}.225}"
    local base="${EUPF_TEST_BASE:-940}" imsi img self rdir hdir
    imsi=$(printf '00101%010d' "$base")
    img=$(docker inspect nr-ue --format '{{.Config.Image}}' 2>/dev/null)
    [ -z "$img" ] && img="${UE_LOAD_IMG:-gradiant/ueransim:3.2.6}"
    self=$(hostname)
    rdir=/opt/test/reports/eupf; mkdir -p "$rdir"
    hdir=$(docker inspect "$self" --format '{{range .Mounts}}{{if eq .Destination "/opt/test/reports"}}{{.Source}}{{end}}{{end}}' 2>/dev/null)
    hdir="${hdir%/}/eupf"
    _EUPF_SRV_IP="$LOCAL_IP"

    # Subscriber: internet + ims, AMBR raised to 10 Gbps so the QER does not cap the run.
    printf 'var LOAD_BASE=%s;var LOAD_COUNT=1;\n' "$base" \
        | cat - /opt/test/ueransim/provision_5g_range.js \
        | docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1
    docker exec -i mongo mongo open5gs --quiet >/dev/null 2>&1 <<EOJS
db.subscribers.updateOne({ imsi: "${imsi}" },
  { \$set: { "slice.\$[].session.\$[s].ambr": { uplink: { value: NumberInt(10), unit: NumberInt(3) }, downlink: { value: NumberInt(10), unit: NumberInt(3) } } } },
  { arrayFilters: [{ "s.name": "internet" }] });
EOJS

    cat > "$rdir/gnb_eupf.yaml" <<EOG
mcc: "${MCC:-001}"
mnc: "${MNC:-01}"
nci: "0x0000000E1"
idLength: 32
tac: ${TAC:-1}
linkIp: ${gnb_br}
ngapIp: ${gnb_br}
gtpIp: ${gnb_n3}
amfConfigs:
  - address: ${AMF_IP}
    port: 38412
slices:
  - sst: 1
    sd: 0x000001
ignoreStreamIds: true
EOG
    sed -e "s/172\.22\.1\.211/${gnb_br}/g" /opt/test/ueransim/ue_load_0.yaml > "$rdir/ue_eupf.yaml"

    _eupf_teardown
    docker create --name "$_EUPF_GNB" --network "$br_net" --ip "$gnb_br" \
        --entrypoint nr-gnb -v "${hdir}/gnb_eupf.yaml:/gnb.yaml:ro" "$img" -c /gnb.yaml >/dev/null 2>&1
    docker network connect --ip "$gnb_n3" "$n3_net" "$_EUPF_GNB" >/dev/null 2>&1
    docker start "$_EUPF_GNB" >/dev/null 2>&1
    local w=0 ng=false
    while [ $w -lt 30 ]; do
        docker logs "$_EUPF_GNB" 2>&1 | grep -q "NG Setup procedure is successful" && { ng=true; break; }
        sleep 2; w=$((w + 2))
    done

    # TC-6
    if should_run_test 6; then
        _TEST_NUM=6
        if $ng; then
            pass "Test gNB ${_EUPF_GNB}: NGAP ${gnb_br} -> AMF, N3 ${gnb_n3} on ${n3_net}; NG Setup successful in ${w}s"
        else
            fail "Test gNB NG Setup failed" "$(docker logs --tail 8 "$_EUPF_GNB" 2>&1 | tr '\n' ' ')"
        fi
    fi
    if ! $ng; then
        _eupf_skip_range "test gNB did not complete NG Setup" $(seq 7 13)
        _eupf_teardown; _eupf_run_tc14 "$eupf_br" "$restarts0"; end_feature; return
    fi

    docker run -d --name "$_EUPF_UE" --network "$br_net" --cap-add NET_ADMIN --device /dev/net/tun \
        --entrypoint nr-ue -v "${hdir}/ue_eupf.yaml:/ue.yaml:ro" "$img" -c /ue.yaml -i "$imsi" >/dev/null 2>&1
    w=0
    while [ $w -lt 40 ]; do
        _EUPF_UE_IP=$(docker exec "$_EUPF_UE" sh -c "ip -4 -o addr show uesimtun0 2>/dev/null | awk '{print \$4}' | cut -d/ -f1" 2>/dev/null)
        [ -n "$_EUPF_UE_IP" ] && break
        sleep 2; w=$((w + 2))
    done

    # TC-7
    if should_run_test 7; then
        _TEST_NUM=7
        if [ -n "$_EUPF_UE_IP" ]; then
            pass "UE imsi-${imsi} registered, internet PDU session up: uesimtun0=${_EUPF_UE_IP} (${w}s)"
        else
            fail "UE did not get an internet PDU session" "$(docker logs --tail 10 "$_EUPF_UE" 2>&1 | tr '\n' ' ')"
        fi
    fi
    if [ -z "$_EUPF_UE_IP" ]; then
        _eupf_skip_range "no internet PDU session on the test UE" $(seq 8 13)
        _eupf_teardown; _eupf_run_tc14 "$eupf_br" "$restarts0"; end_feature; return
    fi

    # N6 server side: route the UE back via the eUPF, full checksums on TX.
    ip route replace "${_EUPF_UE_IP}/32" via "$eupf_br" 2>/dev/null
    _EUPF_OFFLOAD_IF=$(ip -o -4 addr show | awk -v a="${_EUPF_SRV_IP}/" 'index($4, a) == 1 { print $2; exit }')
    if [ -n "$_EUPF_OFFLOAD_IF" ]; then
        docker run --rm --network "container:${self}" --cap-add NET_ADMIN \
            --entrypoint ethtool "$_EUPF_IMG" -K "$_EUPF_OFFLOAD_IF" tx off >/dev/null 2>&1 \
            || append_report_block "Note" "could not turn TX checksum offload off on ${_EUPF_OFFLOAD_IF}; downlink TCP may stall"
    fi

    # TC-8 + TC-9: ping through the eUPF while watching both user planes.
    local m0 m1 t0 t1 ping_out loss rtt
    m0=$(_eupf_metric_total "$eupf_br"); t0=$(_eupf_upf_tun_packets)
    ping_out=$(docker exec "$_EUPF_UE" ping -I uesimtun0 -c 20 -i 0.2 -W 2 "$_EUPF_SRV_IP" 2>&1)
    m1=$(_eupf_metric_total "$eupf_br"); t1=$(_eupf_upf_tun_packets)
    loss=$(printf '%s' "$ping_out" | grep -oE '[0-9.]+% packet loss' | grep -oE '^[0-9.]+')
    rtt=$(printf '%s' "$ping_out" | grep -oE '= [0-9.]+/[0-9.]+' | cut -d/ -f2)
    if should_run_test 8; then
        _TEST_NUM=8
        if [ -n "$loss" ] && awk -v l="$loss" 'BEGIN { exit !(l == 0) }'; then
            pass "UE ${_EUPF_UE_IP} -> N6 ${_EUPF_SRV_IP} via eUPF: 0% loss, avg RTT ${rtt} ms (20 pings)"
        else
            fail "Ping through the eUPF lost packets" "loss ${loss:-100}%: $(printf '%s' "$ping_out" | tail -2 | tr '\n' ' ')"
        fi
    fi
    if should_run_test 9; then
        _TEST_NUM=9
        local dt=$(( t1 - t0 )) dm=$(( m1 - m0 ))
        append_report_block "User-plane counters during 20 pings" "eUPF metric delta ${dm}; Open5GS UPF ${UPF_INTERNET_APN_IF_NAME:-ogstun} packet delta ${dt}"
        if [ "$dt" -ge 20 ]; then
            fail "Internet traffic went through the Open5GS UPF" "${UPF_INTERNET_APN_IF_NAME:-ogstun} counted ${dt} packets during the pings"
        elif [ "$dm" -gt 0 ]; then
            pass "Traffic carried by the eUPF: eUPF counters +${dm}, Open5GS UPF TUN +${dt}"
        else
            pass "Traffic not on the Open5GS UPF (TUN +${dt}); eUPF counters exposed no delta (metrics names differ) - path proven by TC-8 over the eUPF N3 address"
        fi
    fi

    # iperf3 server on the test container.
    rm -f "$_EUPF_PIDFILE"
    iperf3 -s -B "$_EUPF_SRV_IP" -p "$_EUPF_PORT" -D -I "$_EUPF_PIDFILE" >/dev/null 2>&1
    sleep 1
    local have_iperf=true
    docker exec "$_EUPF_UE" sh -c 'command -v iperf3' >/dev/null 2>&1 || have_iperf=false
    [ -f "$_EUPF_PIDFILE" ] || have_iperf=false
    if ! $have_iperf; then
        _eupf_skip_range "iperf3 missing in the UE image (${img}) or server failed to start" 10 11 12 13
        _eupf_teardown; _eupf_run_tc14 "$eupf_br" "$restarts0"; end_feature; return
    fi

    local js mbps err
    # TC-10: uplink TCP
    if should_run_test 10; then
        _TEST_NUM=10
        js=$(_eupf_iperf)
        mbps=$(printf '%s' "$js" | jq -r '(.end.sum_received.bits_per_second // 0) / 1e6 | floor' 2>/dev/null)
        err=$(printf '%s' "$js" | jq -r '.error // empty' 2>/dev/null)
        if [ "${mbps:-0}" -gt 0 ] && [ "$mbps" -ge "${EUPF_MIN_UL_MBPS:-0}" ]; then
            pass "Uplink TCP via eUPF: ${mbps} Mbit/s (${EUPF_IPERF_DURATION:-10}s, UE -> N6)"
        else
            fail "Uplink TCP via eUPF: ${mbps:-0} Mbit/s" "${err:-below EUPF_MIN_UL_MBPS=${EUPF_MIN_UL_MBPS:-0} or no result}"
        fi
    fi

    # TC-11 + TC-13: downlink TCP, CPU sampled mid-run.
    local cpu_mid=""
    if should_run_test 11 || should_run_test 13; then
        local tmpj=/tmp/eupf_dl.json
        ( _eupf_iperf -R > "$tmpj" ) &
        local bgp=$!
        sleep $(( ${EUPF_IPERF_DURATION:-10} / 2 ))
        cpu_mid=$(_eupf_cpu eupf "$_EUPF_GNB" "$_EUPF_UE" upf)
        wait $bgp
        js=$(cat "$tmpj" 2>/dev/null); rm -f "$tmpj"
        mbps=$(printf '%s' "$js" | jq -r '(.end.sum_received.bits_per_second // 0) / 1e6 | floor' 2>/dev/null)
        err=$(printf '%s' "$js" | jq -r '.error // empty' 2>/dev/null)
        if should_run_test 11; then
            _TEST_NUM=11
            if [ "${mbps:-0}" -gt 0 ] && [ "$mbps" -ge "${EUPF_MIN_DL_MBPS:-0}" ]; then
                pass "Downlink TCP via eUPF: ${mbps} Mbit/s (${EUPF_IPERF_DURATION:-10}s, N6 -> UE)"
            else
                fail "Downlink TCP via eUPF: ${mbps:-0} Mbit/s" "${err:-below EUPF_MIN_DL_MBPS=${EUPF_MIN_DL_MBPS:-0} or no result (TX checksum offload on the N6 sender?)}"
            fi
        fi
    fi

    # TC-12: downlink UDP at the offered rate.
    if should_run_test 12; then
        _TEST_NUM=12
        local rate="${EUPF_UDP_RATE:-300M}" lossu jit
        js=$(_eupf_iperf -R -u -b "$rate")
        mbps=$(printf '%s' "$js" | jq -r '(.end.sum.bits_per_second // 0) / 1e6 | floor' 2>/dev/null)
        lossu=$(printf '%s' "$js" | jq -r '.end.sum.lost_percent // empty' 2>/dev/null)
        jit=$(printf '%s' "$js" | jq -r '.end.sum.jitter_ms // empty' 2>/dev/null)
        err=$(printf '%s' "$js" | jq -r '.error // empty' 2>/dev/null)
        if [ -z "$lossu" ]; then
            fail "Downlink UDP via eUPF: no result" "${err:-iperf3 returned no JSON}"
        elif awk -v l="$lossu" -v m="${EUPF_MAX_UDP_LOSS:-5}" 'BEGIN { exit !(l <= m) }'; then
            pass "Downlink UDP via eUPF at ${rate}: ${mbps} Mbit/s, loss $(printf '%.2f' "$lossu")%, jitter $(printf '%.3f' "$jit") ms"
        else
            fail "Downlink UDP via eUPF at ${rate}: loss $(printf '%.2f' "$lossu")% > ${EUPF_MAX_UDP_LOSS:-5}%" \
                 "${mbps} Mbit/s, jitter ${jit} ms. Lower EUPF_UDP_RATE to find the loss-free rate; check TC-13 for which side saturates"
        fi
    fi

    # TC-13: CPU split during the downlink TCP run.
    if should_run_test 13; then
        _TEST_NUM=13
        if [ -n "$cpu_mid" ]; then
            append_report_block "CPU during downlink TCP (docker stats)" "$cpu_mid"
            pass "CPU during downlink load: ${cpu_mid}(eUPF forwards in XDP; the simulator gNB/UE userspace GTP-U is the expected bottleneck)"
        else
            skip "CPU sample" "docker stats returned nothing"
        fi
    fi

    _eupf_teardown
    _eupf_run_tc14 "$eupf_br" "$restarts0"
    end_feature
}

# TC-14: eUPF healthy after the run. $1=eUPF bridge IP $2=restart count at start
_eupf_run_tc14() {
    should_run_test 14 || return 0
    _TEST_NUM=14
    local st
    st=$(_eupf_pfcp_state "$1")
    if container_is_running eupf && [ "$(container_restart_count eupf)" = "$2" ] && [ "$st" = "associated" ]; then
        pass "eUPF healthy afterwards: running, no restart, SMF PFCP still associated"
    else
        fail "eUPF unhealthy afterwards" "running=$(container_is_running eupf && echo yes || echo no) restarts $2 -> $(container_restart_count eupf), PFCP ${st:-unknown}"
    fi
}
