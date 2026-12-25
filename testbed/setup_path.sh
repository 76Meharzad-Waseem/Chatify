#!/bin/bash
# Builds the 3-hop path of question A2 on one Linux machine (run as root):
#
#   hq --100 Mbps, 5 km-- ra --10 Mbps, 800 km-- rb --100 Mbps, 2 km-- branch
#
#   ./setup_path.sh up [QUEUE_PACKETS] [LOSS_PERCENT] [PRIORITY 0|1]
#   ./setup_path.sh down
#
# Then start programs on either side, for example:
#   ip netns exec hq     python3 server.py
#   ip netns exec branch python3 client.py --cli --host 10.0.1.1 --name Sara
set -e
cd "$(dirname "$0")"
down() {
    pkill -f './link_emulator' 2>/dev/null || true
    for n in hq ra rb branch; do ip netns del $n 2>/dev/null || true; done
}
down
[ "$1" = down ] && exit 0
QUEUE=${2:-100}; LOSS=${3:-0}; PRIO=${4:-0}
[ -x link_emulator ] || gcc -O2 -o link_emulator link_emulator.c -lpthread
for n in hq ra rb branch; do ip netns add $n; ip -n $n link set lo up; done
./link_emulator hq l1a ra l1b 100 25 1000 0 0 &
./link_emulator ra l2a rb l2b 10 4000 "$QUEUE" "$LOSS" "$PRIO" &
./link_emulator rb l3a branch l3b 100 10 1000 0 0 &
sleep 0.5
addr() { ip -n $1 addr add $3 peer $4 dev $2; ip -n $1 link set $2 mtu 1500 up; }
addr hq l1a 10.0.1.1 10.0.1.2;  addr ra l1b 10.0.1.2 10.0.1.1
addr ra l2a 10.0.2.1 10.0.2.2;  addr rb l2b 10.0.2.2 10.0.2.1
addr rb l3a 10.0.3.1 10.0.3.2;  addr branch l3b 10.0.3.2 10.0.3.1
ip -n hq route add default via 10.0.1.2
ip -n branch route add default via 10.0.3.1
ip -n ra route add 10.0.3.0/24 via 10.0.2.2
ip -n rb route add 10.0.1.0/24 via 10.0.2.1
for n in ra rb; do ip netns exec $n sh -c 'echo 1 > /proc/sys/net/ipv4/ip_forward'; done
for n in hq branch; do
    # TCP Reno with 40-byte headers and MSS 1460, as the question assumes
    ip netns exec $n sh -c 'echo reno > /proc/sys/net/ipv4/tcp_congestion_control
                            echo 0 > /proc/sys/net/ipv4/tcp_timestamps'
done
echo "Path is up: hq 10.0.1.1 <-> branch 10.0.3.2"
