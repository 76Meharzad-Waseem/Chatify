"""Recomputes every numerical answer of Parts A, B and C.

Each result is found by the textbook method and, where possible, checked by a
second independent method. Run:  python analysis/calculations.py
"""

import ipaddress
import itertools
import math

INF = 16                                   # RIP's "unreachable"


# ------------------------------------------------------------------ A2 delay
def file_transfer(size=50_000_000, mss=1460, header=40,
                  rates=(100e6, 10e6, 100e6),
                  distances=(5e3, 800e3, 2e3), speed=2e8):
    count = math.ceil(size / mss)
    last = size - (count - 1) * mss
    full = (mss + header) * 8
    tail = (last + header) * 8
    trans = [full / r for r in rates]
    prop = [d / speed for d in distances]
    wire_bits = (count - 1) * full + tail
    # First packet crosses R1, then R2 is busy without a gap, then the last
    # packet crosses R3; propagation is added once per link.
    total = trans[0] + wire_bits / rates[1] + tail / rates[2] + sum(prop)
    # Independent check: push every packet through the three links.
    free = [0.0, 0.0, 0.0]
    done = 0.0
    for i in range(count):
        bits = tail if i == count - 1 else full
        t = 0.0
        for k in range(3):
            free[k] = max(t, free[k]) + bits / rates[k]
            t = free[k] + prop[k]
        done = t
    assert abs(done - total) < 1e-6, (done, total)
    return dict(count=count, last=last, trans=trans, prop=prop,
                one_packet=sum(trans) + sum(prop), wire_bits=wire_bits,
                total=total, goodput=size * 8 / total)


def intensity(users, rate=10e6, bits=12000, per_user=55):
    a = users * per_user
    rho = a * bits / rate
    service = bits / rate
    if rho >= 1:
        return a, rho, None, None
    return a, rho, rho / (2 * (1 - rho)) * service, rho / (1 - rho) * service


# ------------------------------------------------------------------- A3 Reno
def reno(rounds=12, ssthresh=8, dup_at=6, timeout_at=10, inflate=3):
    rows, cwnd, state = [], 1, "Slow start"
    for r in range(1, rounds + 1):
        if state == "Slow start" and cwnd >= ssthresh:
            state = "Congestion avoidance"
        row = [r, cwnd, ssthresh, state, ""]
        if r == dup_at:
            ssthresh = max(cwnd // 2, 2)
            row[4] = "3 duplicate ACKs"
            cwnd, state = ssthresh + inflate, "Congestion avoidance"
        elif r == timeout_at:
            ssthresh = max(cwnd // 2, 2)
            row[4] = "Timeout"
            cwnd, state = 1, "Slow start"
        elif state == "Slow start":
            cwnd = min(cwnd * 2, ssthresh)
        else:
            cwnd += 1
        rows.append(row + [ssthresh])
    return rows


# ------------------------------------------------------------------- B1 VLSM
NETWORKS = [("HQ Engineering VLAN", 500), ("HQ Operations VLAN", 240),
            ("Branch Office A", 120), ("HQ Admin VLAN", 60),
            ("Branch Office B", 55), ("HQ Server Farm VLAN", 30)]
LINKS = [("L1", 1, 2, 2), ("L2", 1, 4, 5), ("L3", 2, 3, 1), ("L4", 2, 4, 2),
         ("L5", 2, 5, 4), ("L6", 3, 6, 3), ("L7", 4, 5, 1), ("L8", 5, 6, 2)]


def vlsm():
    block = ipaddress.ip_network("172.24.0.0/20")
    cursor, rows = int(block.network_address), []
    needs = NETWORKS + [(f"{n} (R{a}-R{b})", 2) for n, a, b, _ in LINKS]
    for name, hosts in needs:
        prefix = 32 - math.ceil(math.log2(hosts + 2))
        net = ipaddress.ip_network((cursor, prefix))   # raises if misaligned
        assert net.subnet_of(block)
        rows.append((name, hosts, net))
        cursor += net.num_addresses
    for x, y in itertools.combinations([r[2] for r in rows], 2):
        assert not x.overlaps(y)
    used = sum(r[2].num_addresses for r in rows)
    return rows, used, block.num_addresses - used, ipaddress.ip_address(cursor)


# -------------------------------------------------------------------- B2 CRC
def crc_steps(bits, generator="10111"):
    """Long division. Returns (codeword, remainder, steps)."""
    width = len(generator)
    work, steps = list(bits), []
    for i in range(len(bits) - width + 1):
        window = "".join(work[i:i + width])
        use = generator if window[0] == "1" else "0" * width
        result = "".join(str(int(a) ^ int(b)) for a, b in zip(window, use))
        steps.append((i, window, use, result))
        work[i:i + width] = result
    return "".join(work[-(width - 1):]), steps


# ---------------------------------------------------------------- C2 Dijkstra
def graph():
    g = {r: {} for r in range(1, 7)}
    for _, a, b, cost in LINKS:
        g[a][b] = g[b][a] = cost
    return g


def dijkstra(source=1):
    g, done, dist, prev = graph(), [source], {}, {}
    for v in g:
        dist[v], prev[v] = g[source].get(v, math.inf), source
    dist[source] = 0
    rows = [(list(done), dict(dist), dict(prev))]
    while len(done) < len(g):
        w = min((v for v in g if v not in done), key=lambda v: (dist[v], v))
        done.append(w)
        for v, cost in g[w].items():
            if v not in done and dist[w] + cost < dist[v]:
                dist[v], prev[v] = dist[w] + cost, w
        rows.append((list(done), dict(dist), dict(prev)))
    # Independent check: Bellman-Ford over the same costs.
    check = {v: math.inf for v in g}
    check[source] = 0
    for _ in g:
        for u in g:
            for v, cost in g[u].items():
                check[v] = min(check[v], check[u] + cost)
    assert check == dist
    return rows


# --------------------------------------------------------------------- C3 RIP
def rip():
    """Synchronous exchanges with unit cost per hop.

    Tie rule: the higher-numbered neighbour is used. Returns the tables after
    every round, plus every equal-cost next hop in the converged state.
    """
    g = graph()
    table = {r: {d: (0, r) if d == r else (1, d) if d in g[r] else (INF, None)
                 for d in g} for r in g}
    history = [table]
    while True:
        new = {r: {} for r in g}
        for r in g:
            for d in g:
                if d == r:
                    new[r][d] = (0, r)
                    continue
                best = min((min(INF, 1 + table[n][d][0]), -n) for n in g[r])
                new[r][d] = (best[0], -best[1] if best[0] < INF else None)
        if new == table:
            break
        table = new
        history.append(table)
    ties = {(r, d): [n for n in sorted(g[r])
                     if table[n][d][0] + 1 == table[r][d][0]]
            for r in g for d in g if r != d}
    return history, ties


def main():
    a = file_transfer()
    print("A2  packets", a["count"], "| last payload", a["last"], "bytes")
    print("    d_trans ms", [round(x * 1e3, 4) for x in a["trans"]],
          "| d_prop ms", [round(x * 1e3, 4) for x in a["prop"]])
    print(f"    one packet end to end {a['one_packet'] * 1e3:.3f} ms | "
          f"wire bits {a['wire_bits']:,}")
    print(f"    file transfer {a['total']:.4f} s | goodput "
          f"{a['goodput'] / 1e6:.3f} Mbps")
    for users in (5, 8, 10, 12, 13, 14, 15, 16):
        rate, rho, md1, mm1 = intensity(users)
        wait = "unbounded" if md1 is None else \
            f"M/D/1 {md1 * 1e3:.2f} ms, M/M/1 {mm1 * 1e3:.2f} ms"
        print(f"    {users:>2} users: {rate} pkt/s, La/R = {rho:.3f}, {wait}")
    for label, extra in (("cwnd = ssthresh + 3", 3), ("cwnd = ssthresh", 0)):
        print("A3 ", label)
        for row in reno(inflate=extra):
            print("    RTT {:>2}  cwnd {:>2}  ssthresh {:>2}  {:<21}{:<17} "
                  "-> ssthresh {}".format(*row))
    rows, used, spare, nxt = vlsm()
    print("B1")
    for name, hosts, net in rows:
        print(f"    {name:<22}{hosts:>4} hosts  {str(net):<18}{net.netmask}  "
              f"{net[1]} - {net[-2]}  bc {net[-1]}")
    print(f"    used {used}, unused {spare}, next free {nxt}")
    data = "11010110"
    crc, steps = crc_steps(data + "0000")
    print("B2  CRC", crc, "codeword", data + crc,
          "| receiver remainder", crc_steps(data + crc)[0])
    for i, window, use, result in steps:
        print(f"    bit {i + 1}: {window} xor {use} = {result}")
    missed = [(i, j) for i, j in itertools.combinations(range(12), 2)
              if crc_steps("".join("1" if k in (i, j) else "0"
                                   for k in range(12)))[0] == "0000"]
    print("    undetected 2-bit errors (positions from the left, from 1):",
          [(i + 1, j + 1) for i, j in missed])
    print("C2")
    for done, dist, prev in dijkstra():
        print("   ", "N' =", "".join(f"R{v} " for v in done),
              {f"R{v}": (dist[v], f"R{prev[v]}") for v in range(2, 7)})
    history, ties = rip()
    print("C3  converged after", len(history) - 1, "exchanges")
    for step, table in enumerate(history):
        for r in (1, 4, 5):
            print(f"    round {step} R{r}:", {f"R{d}": (
                table[r][d][0], f"via R{table[r][d][1]}")
                if table[r][d][1] else "inf" for d in range(1, 7)})
    print("    ties:", {f"R{r}->R{d}": n for (r, d), n in ties.items()
                        if len(n) > 1 and r in (1, 4, 5)})


if __name__ == "__main__":
    main()
