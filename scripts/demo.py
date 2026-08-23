#!/usr/bin/env python3
"""Build a throwaway database holding one simulated month and print a report.

Useful for seeing the output without owning a server, and for exercising the
full sample -> accumulate -> report path including unit restarts.

    python3 scripts/demo.py
"""

import os
import random
import sys
import tempfile
import time
from datetime import datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = SourceFileLoader("nettally", os.path.join(ROOT, "nettally"))
nt = module_from_spec(spec_from_loader("nettally", loader))
loader.exec_module(nt)

random.seed(7)

# The current billing period, simulated up to this moment, so the projection
# and budget lines have something to work with.
START, END = nt.cycle_bounds(1)
NOW = int(time.time())

# name -> (source, mean rx per hour, mean tx per hour, chance of restart per hour)
SERIES = {
    "qbittorrent-nox.service": ("unit", 520e6, 1.80e9, 0.004),
    "tailscaled.service":      ("unit",  25e6, 98e6,   0.001),
    "caddy.service":           ("unit",   1.5e6, 13e6, 0.002),
    "unattended-upgrades.service": ("unit", 900e3, 40e3, 0.02),
    "docker-9f3c8e1d4b7a2c5f0e9d8c7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f2e1d0c9b.scope":
                               ("unit",  40e6, 55e6,   0.001),
}
CONTAINER = next(n for n in SERIES if n.startswith("docker-"))

cum = {n: [0, 0] for n in SERIES}
cum["eth0"] = [0, 0]
cum["docker0"] = [0, 0]
store = nt.Store(os.path.join(tempfile.mkdtemp(), "demo.db"))

for hour in range(START, min(END, NOW), nt.HOUR):
    eth_rx = eth_tx = 0
    samples = []
    for name, (source, mrx, mtx, restart) in SERIES.items():
        rx = int(random.lognormvariate(0, 0.8) * mrx)
        tx = int(random.lognormvariate(0, 0.8) * mtx)
        if random.random() < restart:          # unit restarted: counter zeroes
            cum[name] = [rx, tx]
        else:
            cum[name][0] += rx
            cum[name][1] += tx
        samples.append((source, name, cum[name][0], cum[name][1]))
        if name == CONTAINER:
            cont_rx, cont_tx = rx, tx
        eth_rx += rx
        eth_tx += tx

    # docker0 carries the accounted container above plus a second container
    # that has no IPAccounting of its own -- the bridge is the only witness to it.
    ghost_rx = int(random.lognormvariate(0, 0.6) * 12e6)
    ghost_tx = int(random.lognormvariate(0, 0.6) * 15e6)
    cum["docker0"][0] += cont_rx + ghost_rx
    cum["docker0"][1] += cont_tx + ghost_tx
    samples.append(("bridge", "docker0", cum["docker0"][0], cum["docker0"][1]))

    # what the NIC sees: everything above, plus L2 framing and traffic that
    # belongs to nobody (kernel forwarding, ICMP, ARP, scans hitting closed ports)
    overhead = int((eth_rx + eth_tx) * 0.018)
    stray_rx = int(random.lognormvariate(0, 0.5) * 9e6)
    cum["eth0"][0] += eth_rx + ghost_rx + stray_rx + overhead // 2
    cum["eth0"][1] += eth_tx + ghost_tx + overhead // 2
    samples.append(("iface", "eth0", cum["eth0"][0], cum["eth0"][1]))

    store.accumulate(samples, hour + 60)

store.set_labels({CONTAINER: "qbittorrent (container)"})
store.db.commit()

cfg = dict(nt.DEFAULT_CONFIG)
cfg.update(budget_bytes=nt.parse_size("2TB"), cycle_day=1, retention_months=13)
rep = nt.build_report(store, cfg, START, END)
nt.print_report(rep, iec="--iec" in sys.argv)

rows = store.db.execute("SELECT COUNT(*) FROM bucket").fetchone()[0]
size = os.path.getsize(store.db.execute("PRAGMA database_list").fetchall()[0][2])
print(f"  ({rows} hourly buckets, {nt.human(size)} of SQLite for a full month)\n")
