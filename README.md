# nettally

[![tests](https://github.com/Doublefire-Chen/nettally/actions/workflows/test.yml/badge.svg)](https://github.com/Doublefire-Chen/nettally/actions/workflows/test.yml)

**Which program ate my monthly bandwidth?**

Every Linux bandwidth tool answers *what is happening right now*. `nethogs`,
`iftop`, `bandwhich`, `nload` — all of them are live views. None of them can
tell you what last month's 500 GB overage actually consisted of.

nettally answers that one question: **per service, inbound and outbound, over a
billing period.**

```
  nettally  2026-08-01 → 2026-09-01

  INTERFACE (ground truth)
  eth0                                ▼   440.8 GB   ▲     1.5 TB

  BY UNIT
  qbittorrent-nox.service             ▼   362.6 GB   ▲     1.3 TB   ███████████░  88.3%
  tailscaled.service                  ▼    18.2 GB   ▲    69.3 GB   █░░░░░░░░░░░   4.6%
  qbittorrent (container)             ▼    29.1 GB   ▲    39.7 GB   ░░░░░░░░░░░░   3.6%
  caddy.service                       ▼     1.2 GB   ▲     9.9 GB   ░░░░░░░░░░░░   0.6%
  unattended-upgrades.service         ▼   657.0 MB   ▲    28.9 MB   ░░░░░░░░░░░░   0.0%

  BY BRIDGE (raw; overlap with container units removed below)
  docker0                             ▼    36.8 GB   ▲    49.6 GB   █░░░░░░░░░░░   4.5%

  RECONCILIATION
  units                               ▼   410.6 GB   ▲     1.5 TB   ████████████  97.1%
  bridge residual                     ▼     7.7 GB   ▲     9.5 GB   ░░░░░░░░░░░░   0.9%
  attributed                          ▼   418.4 GB   ▲     1.5 TB   ████████████  98.0%
  unattributed                        ▼    22.4 GB   ▲    16.9 GB   ░░░░░░░░░░░░   2.0%

  BUDGET  1.9 TB of 2.0 TB used (97%) · projected 2.7 TB by 2026-09-01  ⚠ over budget
```

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/Doublefire-Chen/nettally/main/install.sh | sudo sh
```

Or from a checkout:

```sh
git clone https://github.com/Doublefire-Chen/nettally && cd nettally
sudo make install
```

Requirements: **systemd 235+**, **cgroup v2**, **python3 3.9+**. That is Debian 12+,
Ubuntu 22.04+, Fedora 31+, RHEL 9+, Arch — anything modern. There are no
packages to install, no pip, no venv, no compiler, and no daemon. One Python
file and a systemd timer.

Verified on Debian 13.6, systemd 257, kernel 6.12, on a 1 vCPU / 948 MB VPS:
one sample costs **0.165 s and 16 MB peak RSS**, and nothing is resident between
samples. Measured against a known 25,234,146-byte download, systemd's counter
read 25,376,364 bytes — **0.56% high**, which is the TCP/IP header overhead that
IP-layer accounting is supposed to include.

Container attribution is verified too: a Docker container that pulled 38 MB was
credited to its own `docker-*.scope`, labelled with the container name, and
de-duplicated against the `docker0` bridge counter that saw the same packets.

After installing, run `nettally doctor`. It tells you what is not counting yet
and why.

Counting starts at install. **Nothing before that moment can be recovered** —
the kernel does not keep this history, so no tool can produce it after the fact.
If your provider has already billed traffic for the current period, declare it
with `nettally backfill` so the budget is not understated.

## Use

```sh
nettally report                  # the current billing period
nettally report --month 2026-07  # a specific month
nettally report --days 7         # rolling window up to now (no budget line)
nettally report --json           # for scripts
nettally top                     # live per-unit rates, 5s window
nettally doctor                  # verify everything is actually counting
nettally backfill 1GB            # declare traffic billed before install
```

Installing mid-period means `used` starts below what the provider has already
billed. If you know the shortfall, declare it:

```sh
nettally backfill 1GB                    # direction unknown, counts toward budget
nettally backfill --rx 600MB --tx 400MB  # if you know the split
nettally backfill 1GB --replace          # correct an earlier declaration
nettally backfill --clear                # remove it
```

It is stored as its own series, printed in a separate **BEFORE NETTALLY
(declared, not measured)** block, and never mixed into the measured interface
totals or the attribution maths. The budget counts it once and does not
extrapolate it, since it already happened.

## Why it needs to exist

The measurement is the easy part — the kernel already counts everything. The
work is in three things nobody had packaged together:

**1. Counter resets.** systemd's `IPIngressBytes` returns to zero every time a
unit restarts. Read it naively once a month and you get whatever accumulated
since the last restart, which for a crash-looping service is nearly nothing.
nettally samples every 60s and accumulates deltas, treating any decrease as a
restart and crediting the full new value.

**2. Reconciliation.** Per-service numbers that do not add up to the interface
total are worse than no numbers, because they read as complete. nettally always
shows the NIC counters as ground truth and prints an explicit **`unattributed`**
row for the difference. When traffic has no owner — a container, a tunnel,
kernel forwarding — you see it as a number instead of silently under-reporting.

**3. Overlap.** A container in bridge mode is counted twice: once by its
`docker-*.scope` cgroup, once by the bridge counter. nettally credits the bridge
only with what the container scopes missed, and if attribution still exceeds the
interface total it says so rather than clamping the number to look tidy.

## How it counts

| Source | Covers | Mechanism |
|---|---|---|
| systemd `IPAccounting` | services and scopes | cgroup BPF, in-tree, both directions, all protocols |
| nftables counters | containers, VMs, routed traffic | `forward` hook, one counter pair per bridge |
| `/sys/class/net` | the billed total | NIC counters, ground truth |

`nettally setup` enables `DefaultIPAccounting=yes` through a drop-in, so it does
not edit distro files. Anything started after that counts automatically.

**Units already running when you install it need one restart each.** systemd
attaches the accounting BPF when it realises a unit's cgroup, and there is no
way to add it to a live cgroup afterwards — `systemctl set-property --runtime
<unit> IPAccounting=yes` looks like it should work but actually *detaches*
accounting on systemd 257, leaving the unit silently uncounted. `setup` prints
the exact restart command for the units that need it, and deliberately excludes
login and session units, since restarting those would disconnect you. Until a
unit is restarted its traffic still shows up, in the `unattributed` row.

Storage is SQLite with hourly buckets: about 5,000 rows and 200 kB per month.
Nothing is resident between samples; the sampler runs from a timer, does its
work in well under a second, and exits.

## Accuracy

Honest numbers matter more than pretty ones, so:

- **~2% low on TCP.** Accounting sees GSO-aggregated packets before the NIC
  splits them, so per-segment headers go uncounted
  ([systemd#34775](https://github.com/systemd/systemd/issues/34775)). nftables
  counters undercount identically — it is a kernel-level limit, not a bug in any
  one tool.
- **A few percent unattributed is normal.** Unit counters are IP-layer; NIC
  counters include Ethernet framing. A large unattributed share is the real
  signal, and it means something genuinely has no owner.
- **Loopback inflates units.** Two local services talking to each other are
  counted by systemd but never cross the NIC. A reverse proxy in front of a
  backend on 127.0.0.1 is the usual case: every byte served is counted on both
  units. nettally reports this as over-attribution rather than hiding it, and
  `doctor` flags it without failing, since the interface totals and the budget
  are unaffected. While it is happening, the unattributed share reads 0% whatever
  the truth, so it cannot be judged.
- **A restart between samples loses a little.** If a unit restarts and
  re-accumulates past its previous value within one 60s window, the difference
  is missed. Bounded by the sample interval.
- **Non-systemd processes are not attributed** unless they cross a counted
  bridge. Anything started outside a unit lands in `unattributed`.
- **A unit that starts *and exits* between two samples is missed entirely.** Its
  cgroup is released, systemd reports `[no data]`, and the traffic lands in
  `unattributed`. A unit still alive at the next sample is credited in full,
  including everything it moved before that sample — so a container that bursts
  38 MB in three seconds is captured, but a one-shot that finishes inside the
  sample interval is not.
- **Login and session scopes** are counted only from the next login onward.

## Configuration

`/etc/nettally/config.ini`:

```ini
[nettally]
interfaces = 			; blank = autodetect from the default route
budget = 2TB			; enables the projection line on billing-period reports
cycle_day = 12			; billing period resets on the 12th
retention_months = 13
exclude = user@*.service	; unit globs to ignore
```

## Uninstall

```sh
sudo nettally uninstall          # keeps the history
sudo nettally uninstall --purge  # deletes it too
```

## Roadmap

- per-container counters instead of per-bridge, using veth pairs
- recover exact pre-restart values from the journal's unit-stop messages
- Prometheus textfile output
- alerting hook when the projection crosses budget

## Development

```sh
make test   # 48 tests, stdlib unittest, no server needed
make demo   # simulate a month including restarts, print a report
make lint
```

GPL-3.0-or-later. See [LICENSE](LICENSE).
