"""Seeded synthetic log-bundle generator with ground truth.

Each bundle simulates ~10 minutes of a mobile robot (ROS 2 stack + host
services) and injects exactly one fault. A bundle contains 3-4 files in
different formats (syslog, ISO-8601 app log, ROS 2 log, optional metrics),
background noise, red-herring warnings before the fault (some look like
other fault types), and CONSEQUENCE lines after the first symptom (some of
which look like the root cause of a different fault type).

ground_truth.json: {fault_type, root_line_ids, first_fault_id,
consequence_line_ids, seed}
"""
from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass

from .ingest import load_texts

HOST = "robot01"


@dataclass
class L:
    file: str  # syslog | app.log | ros.log
    level: str
    comp: str
    variants: tuple[str, ...]


def _l(file: str, level: str, comp: str, *variants: str) -> L:
    return L(file, level, comp, variants)


# root: lines that state the cause (all in root_line_ids, emitted in order)
# symptom: first ERROR the operator would notice (None if a root line is itself the first ERROR)
# consequences: downstream effects, emitted after the first symptom
FAULTS: dict[str, dict] = {
    "disk_full": {
        "root": [
            _l("app.log", "WARN", "storage", "filesystem /data is 99% full ({free} MB free)", "low disk space on /data: 99% used, {free} MB left"),
            _l("app.log", "ERROR", "recorder", "write failed: [Errno 28] No space left on device: '/data/bags/run_{n}.mcap'",
               "cannot write /data/bags/run_{n}.mcap: No space left on device (ENOSPC)"),
        ],
        "symptom": None,
        "consequences": [
            _l("ros.log", "ERROR", "rosbag2_recorder", "failed to write message on /scan, dropping"),
            _l("app.log", "WARN", "db", "sqlite: database or disk is full, retrying commit"),
            _l("ros.log", "WARN", "controller_server", "Control loop missed its desired rate of 20.0Hz"),
        ],
        "metric": ("disk_used_pct", 82.0, 100.0),
    },
    "oom_kill": {
        "root": [
            _l("syslog", "", "kernel", "Out of memory: Killed process {pid} (planner_server) total-vm:{vm}kB, anon-rss:{rss}kB",
               "oom-kill: Killed process {pid} (planner_server), anon-rss:{rss}kB, oom_score_adj:0"),
        ],
        "symptom": _l("ros.log", "ERROR", "lifecycle_manager", "Server planner_server not responding, bond broken",
                      "Have not received a heartbeat from planner_server, bond broken"),
        "consequences": [
            _l("syslog", "", "systemd", "robot-nav.service: Main process exited, code=killed, status=9/KILL"),
            _l("ros.log", "WARN", "bt_navigator", "Action server compute_path_to_pose not available, retrying"),
            _l("ros.log", "WARN", "controller_server", "No valid path received for 3.0 s"),
        ],
        "metric": ("mem_used_pct", 61.0, 99.0),
    },
    "clock_skew": {
        "root": [
            _l("syslog", "", "chronyd", "System clock wrong by {skew} seconds, stepping clock",
               "Forward time jump detected: clock wrong by {skew} seconds"),
        ],
        "symptom": _l("ros.log", "ERROR", "tf2_buffer", "Lookup would require extrapolation into the future, requested time is {skew} s ahead of latest data",
                      "TF_OLD_DATA ignoring data from the past for frame base_link, error: extrapolation into the future"),
        "consequences": [
            _l("ros.log", "WARN", "amcl", "Message Filter dropping message: frame 'laser' timestamp earlier than transform cache"),
            _l("app.log", "ERROR", "auth", "token rejected: not yet valid (nbf is in the future)"),
            _l("ros.log", "WARN", "collision_monitor", "no scan received on /scan for 2.0 s"),
        ],
        "metric": None,
    },
    "dds_partition": {
        "root": [
            _l("syslog", "", "kernel", "wlan0: Link is Down, deauthenticated from access point (reason 4: inactivity)",
               "e1000e 0000:00:1f.6 eth1: Link is Down"),
        ],
        "symptom": _l("ros.log", "ERROR", "rmw_fastrtps", "participant lost: discovery timeout for remote participant {guid}",
                      "remote participant {guid} lost (lease duration expired)"),
        "consequences": [
            _l("ros.log", "WARN", "collision_monitor", "no scan received on /scan for 2.0 s"),
            _l("ros.log", "WARN", "teleop_mux", "no messages on /cmd_vel for 1.5 s"),
            _l("app.log", "ERROR", "fleet_client", "heartbeat to fleet manager failed (connection error)"),
        ],
        "metric": None,
    },
    "config_typo": {
        "root": [
            _l("app.log", "WARN", "config", "unknown key 'max_vel_xx' in nav2_params.yaml line {n} (did you mean 'max_vel_x'?)",
               "ignoring unrecognised parameter 'max_vel_xx' at nav2_params.yaml:{n}"),
        ],
        "symptom": _l("ros.log", "ERROR", "controller_server", "failed to configure controller FollowPath: max_vel_x must be > 0 (got 0.0)",
                      "FollowPath configure failed: max_vel_x is 0.0, expected a positive value"),
        "consequences": [
            _l("ros.log", "ERROR", "lifecycle_manager", "Failed to bring up all requested nodes. Aborting bringup."),
            _l("ros.log", "WARN", "bt_navigator", "goal rejected: controller not active"),
        ],
        "metric": None,
    },
    "lidar_dropout": {
        "root": [
            _l("ros.log", "WARN", "lidar_driver", "packet timeout from 192.168.1.201, no data for {ms} ms",
               "lidar stopped publishing: no packets from 192.168.1.201 for {ms} ms"),
        ],
        "symptom": _l("ros.log", "ERROR", "collision_monitor", "no scan received on /scan for 2.0 s, stopping robot",
                      "sensor /scan timed out (2.0 s), emergency slowdown"),
        "consequences": [
            _l("ros.log", "WARN", "amcl", "laser scan too old, skipping filter update"),
            _l("ros.log", "WARN", "local_costmap", "sensor origin /scan is not current, costmap not updated"),
        ],
        "metric": None,
    },
    "thermal_throttle": {
        "root": [
            _l("syslog", "", "kernel", "CPU{cpu}: Core temperature above threshold, cpu clock throttled (total events = {n})",
               "thermal thermal_zone0: critical temperature {temp} C reached, cpu clock throttled"),
        ],
        "symptom": _l("ros.log", "ERROR", "controller_server", "control loop overrun {ms} ms > 50 ms deadline, aborting path following",
                      "controller deadline exceeded: loop took {ms} ms (budget 50 ms), aborting"),
        "consequences": [
            _l("ros.log", "WARN", "watchdog", "heartbeat late by {ms} ms"),
            _l("ros.log", "WARN", "planner_server", "Planner took 3.9 s, longer than expected"),
        ],
        "metric": ("cpu_temp_c", 62.0, 97.0),
    },
    "dns_failure": {
        "root": [
            _l("syslog", "", "systemd-resolved", "DNS server 10.0.0.2 not responding, all servers unreachable",
               "Using degraded feature set UDP instead of UDP+EDNS0 for DNS server 10.0.0.2, no response"),
        ],
        "symptom": _l("app.log", "ERROR", "fleet_client", "getaddrinfo failed for fleet.example.internal: Temporary failure in name resolution",
                      "cannot resolve fleet.example.internal: Name or service not known"),
        "consequences": [
            _l("app.log", "WARN", "uploader", "upload queue backlog {n} items"),
            _l("app.log", "ERROR", "mqtt_bridge", "connect to broker failed, reconnecting in 8 s"),
        ],
        "metric": None,
    },
    "tls_expiry": {
        "root": [
            _l("app.log", "ERROR", "mqtt_bridge", "SSL handshake failed: certificate verify failed: certificate has expired (notAfter=Nov 30 23:59:59 2026 GMT)",
               "TLS error: peer certificate expired on 2026-11-30, handshake aborted"),
        ],
        "symptom": None,
        "consequences": [
            _l("app.log", "WARN", "mqtt_bridge", "reconnecting in 8 s (attempt {n})"),
            _l("ros.log", "WARN", "telemetry", "telemetry buffer 85% full"),
            _l("app.log", "ERROR", "fleet_client", "heartbeat to fleet manager failed (connection error)"),
        ],
        "metric": None,
    },
    "motor_overcurrent": {
        "root": [
            _l("ros.log", "ERROR", "motor_driver", "left_wheel: overcurrent fault {amps} A > 30.0 A limit, driver disabled",
               "drive fault on left_wheel: overcurrent ({amps} A), output stage disabled"),
        ],
        "symptom": None,
        "consequences": [
            _l("ros.log", "ERROR", "safety", "E-STOP engaged: drive fault"),
            _l("ros.log", "WARN", "bms", "pack voltage sag to 22.1 V"),
            _l("ros.log", "WARN", "controller_server", "odometry stale for 1.0 s"),
        ],
        "metric": ("motor_current_a", 6.0, 38.0),
    },
    "deadlock_timeout": {
        "root": [
            _l("app.log", "WARN", "scheduler", "worker pool exhausted: 8/8 threads blocked waiting on lock 'map_mutex' for 5.0 s",
               "possible deadlock: threads 3 and 7 waiting on 'map_mutex' held by each other"),
        ],
        "symptom": _l("app.log", "ERROR", "api", "request /v1/plan timed out after 30 s", "POST /v1/plan timed out after 30 s"),
        "consequences": [
            _l("ros.log", "WARN", "watchdog", "planner heartbeat missed"),
            _l("syslog", "", "systemd", "robot-api.service: Watchdog timeout (limit 30s)!"),
        ],
        "metric": None,
    },
    "battery_brownout": {
        "root": [
            _l("ros.log", "WARN", "bms", "pack voltage {volt} V below cutoff 21.0 V", "battery under cutoff: {volt} V < 21.0 V"),
        ],
        "symptom": _l("syslog", "", "kernel", "Under-voltage detected! (0x00050005)", "hwmon: under-voltage detected on 12V rail"),
        "consequences": [
            _l("ros.log", "ERROR", "motor_driver", "driver reset detected, re-initialising"),
            _l("ros.log", "WARN", "lidar_driver", "packet timeout from 192.168.1.201, no data for 600 ms"),
        ],
        "metric": ("battery_v", 24.8, 19.6),
    },
}
FAULT_TYPES = sorted(FAULTS)

NOISE = {
    "syslog": [
        ("systemd", "Started Session {n} of user robot."),
        ("CRON", "(root) CMD (run-parts /etc/cron.hourly)"),
        ("NetworkManager", "<info> device (wlan0): supplicant interface state: completed"),
        ("sshd", "Accepted publickey for robot from 10.0.0.{n} port {port}"),
        ("systemd-timesyncd", "Synchronized to time server 10.0.0.1:123."),
        ("kernel", "usb 1-1: new high-speed USB device number {n} using xhci_hcd"),
    ],
    "app.log": [
        ("api", "GET /v1/status 200 {ms}ms"),
        ("fleet_client", "heartbeat ok seq={n}"),
        ("scheduler", "job map_sync finished in {ms} ms"),
        ("uploader", "uploaded {n} records"),
        ("mqtt_bridge", "published telemetry batch size={n}"),
    ],
    "ros.log": [
        ("bt_navigator", "Begin navigating from current location to ({x}, {y})"),
        ("controller_server", "Passing new path to controller."),
        ("amcl", "pose estimate updated"),
        ("planner_server", "Computed path with {n} poses"),
        ("lidar_driver", "scan rate 10.0 Hz"),
        ("bt_navigator", "Goal succeeded"),
    ],
}

# benign warnings, several resemble other fault types (red herrings)
HERRINGS = [
    _l("ros.log", "WARN", "planner_server", "Planner took 1.{d} s, longer than expected"),
    _l("ros.log", "WARN", "amcl", "Covariance high, consider re-localizing"),
    _l("app.log", "WARN", "config", "parameter 'use_sim_time' is deprecated, use 'sim_time.enabled'"),
    _l("app.log", "WARN", "storage", "disk usage on /data at 7{d}%"),
    _l("ros.log", "WARN", "bms", "battery at 4{d}%, consider docking"),
    _l("app.log", "WARN", "fleet_client", "DNS lookup slow ({ms} ms), retry succeeded"),
    _l("ros.log", "WARN", "lidar_driver", "dropped 1 packet (sequence gap), recovered"),
    _l("ros.log", "WARN", "thermal", "CPU temperature 6{d} C"),
    _l("app.log", "WARN", "mqtt_bridge", "certificate expires in 2{d} days"),
    _l("ros.log", "WARN", "motor_driver", "right_wheel current spike 1{d} A (limit 30 A)"),
    _l("app.log", "WARN", "scheduler", "job cleanup took {d} s"),
]

METRIC_DEFAULTS = {"cpu_pct": 35.0, "cpu_temp_c": 58.0, "mem_used_pct": 55.0, "disk_used_pct": 74.0,
                   "battery_v": 25.1, "motor_current_a": 5.0}


def _fill(rng: random.Random, template: str, fixed: dict) -> str:
    vals = {"n": rng.randint(2, 480), "port": rng.randint(30000, 60000), "ms": rng.randint(120, 950),
            "x": round(rng.uniform(-8, 8), 2), "y": round(rng.uniform(-8, 8), 2), "d": rng.randint(0, 9)}
    vals.update(fixed)
    return template.format(**vals)


def _render(file: str, t: float, level: str, comp: str, msg: str, pid: int) -> str:
    if file == "syslog":
        tm = time.gmtime(t)
        return f"{time.strftime('%b', tm)} {tm.tm_mday:2d} {time.strftime('%H:%M:%S', tm)} {HOST} {comp}[{pid}]: {msg}"
    if file == "ros.log":
        return f"[{level}] [{t:.6f}] [{comp}]: {msg}"
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"
    return f"{iso} {level} [{comp}] {msg}"


def generate_bundle(seed: int, fault_type: str | None = None) -> tuple[dict[str, str], dict]:
    """Return ({filename: text}, ground_truth). Deterministic for a given seed."""
    rng = random.Random(seed)
    ftype = fault_type or FAULT_TYPES[seed % len(FAULT_TYPES)]
    spec = FAULTS[ftype]
    t0 = float(1796083200 + rng.randint(0, 25) * 86400 + rng.randint(0, 20) * 3600)  # Dec 2026, UTC
    duration = 600.0
    fixed = {"pid": rng.randint(900, 32000), "vm": rng.randint(2_000_000, 6_000_000), "rss": rng.randint(1_500_000, 3_900_000),
             "skew": round(rng.uniform(3.5, 420.0), 3), "guid": ".".join(f"{rng.randint(0, 255):02x}" for _ in range(6)),
             "free": rng.randint(3, 60), "cpu": rng.randint(0, 7), "temp": rng.randint(96, 104), "amps": round(rng.uniform(31, 45), 1),
             "volt": round(rng.uniform(19.0, 20.8), 1)}
    pids = {}

    # rows: (t, file, level, comp, msg, tag)
    rows: list[tuple[float, str, str, str, str, str]] = []
    for file, pool in NOISE.items():
        for _ in range(rng.randint(25, 45)):
            comp, tpl = rng.choice(pool)
            rows.append((t0 + rng.uniform(0, duration), file, "INFO", comp, _fill(rng, tpl, fixed), "noise"))

    t_root = t0 + rng.uniform(300, 430)
    t = t_root
    for line in spec["root"]:
        rows.append((t, line.file, line.level, line.comp, _fill(rng, rng.choice(line.variants), fixed), "root"))
        t += rng.uniform(2.0, 9.0)
    t_sym = t + rng.uniform(0.0, 8.0) if spec["symptom"] else t
    if spec["symptom"]:
        s = spec["symptom"]
        rows.append((t_sym, s.file, s.level, s.comp, _fill(rng, rng.choice(s.variants), fixed), "symptom"))
    for c in spec["consequences"]:
        for _ in range(rng.randint(1, 3)):
            rows.append((t_sym + rng.uniform(2.0, 60.0), c.file, c.level, c.comp, _fill(rng, rng.choice(c.variants), fixed), "consequence"))

    herrings = rng.sample(HERRINGS, rng.randint(3, 6))
    for h in herrings:
        rows.append((t0 + rng.uniform(10, t_root - t0 - 15), h.file, h.level, h.comp, _fill(rng, rng.choice(h.variants), fixed), "herring"))

    files = ["syslog", "app.log", "ros.log"]
    use_metrics = spec["metric"] is not None or rng.random() < 0.5
    if use_metrics:
        files.append("metrics.log")
        mname, start, peak = spec["metric"] or (None, 0.0, 0.0)
        tm = t0 + rng.uniform(0, 10)
        while tm < t0 + duration:
            parts = []
            for key, base in METRIC_DEFAULTS.items():
                if key == mname:
                    frac = min(1.0, max(0.0, (tm - (t_root - 180)) / 180.0))
                    val = start + (peak - start) * frac + rng.uniform(-0.4, 0.4)
                else:
                    val = base + rng.uniform(-1.5, 1.5)
                parts.append(f"{key}={val:.1f}")
            rows.append((tm, "metrics.log", "INFO", "metrics", " ".join(parts), "metric"))
            tm += 10.0

    # render each file in time order, then map tags to line ids
    texts: dict[str, str] = {}
    tags: dict[str, str] = {}
    root_order: list[tuple[float, str]] = []
    for file in files:
        frows = sorted((r for r in rows if r[1] == file), key=lambda r: r[0])
        lines = []
        for i, (t, _, level, comp, msg, tag) in enumerate(frows, start=1):
            pid = pids.setdefault(comp, fixed["pid"] if tag == "root" and comp == "kernel" else rng.randint(300, 9000))
            lines.append(_render(file, t, level, comp, msg, pid if comp != "kernel" else 0).replace("kernel[0]", "kernel"))
            tags[f"{file}:{i}"] = tag
            if tag == "root":
                root_order.append((t, f"{file}:{i}"))
        texts[file] = "\n".join(lines) + "\n"

    bundle = load_texts(texts, f"bundle_{seed:04d}")
    first = next(e for e in bundle.events if e.level_num >= 40)
    if tags[first.id] not in ("root", "symptom"):
        raise AssertionError(f"seed {seed}: first fault {first.id} is tagged {tags[first.id]}")
    truth = {
        "seed": seed,
        "fault_type": ftype,
        "root_line_ids": [lid for _, lid in sorted(root_order)],
        "first_fault_id": first.id,
        "consequence_line_ids": sorted((k for k, v in tags.items() if v == "consequence"), key=_id_key),
        "herring_line_ids": sorted((k for k, v in tags.items() if v == "herring"), key=_id_key),
    }
    return texts, truth


def _id_key(lid: str) -> tuple[str, int]:
    f, _, n = lid.rpartition(":")
    return f, int(n)


def write_bundle(out_dir: str, seed: int, fault_type: str | None = None) -> str:
    texts, truth = generate_bundle(seed, fault_type)
    path = os.path.join(out_dir, f"bundle_{seed:04d}_{truth['fault_type']}")
    os.makedirs(path, exist_ok=True)
    for name, text in texts.items():
        with open(os.path.join(path, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    with open(os.path.join(path, "ground_truth.json"), "w", encoding="utf-8") as fh:
        json.dump(truth, fh, indent=2)
    return path


def generate_suite(out_dir: str, n: int, seed: int = 0) -> list[str]:
    """n bundles with seeds seed..seed+n-1 (fault types cycle through all types)."""
    return [write_bundle(out_dir, seed + i) for i in range(n)]
