#!/usr/bin/python3
"""Receive rtl_433 Nexus-TH JSON packets on stdin, maintain logical sensor
bindings with neighbor-safe auto-rebind on battery swap, and write readings +
battery metadata to /dev/shm for rrdstorm.sh and Home Assistant.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import syslog
import time

SHM_DIR = os.environ.get("SDR_SHM_DIR", "/dev/shm")
STATE_FILE = os.environ.get("SDR_STATE_FILE", "/var/lib/rrd/storj/nexus_sensors.json")
META_FILE = os.path.join(SHM_DIR, "sdr-meta.json")

# Seconds of silence before a bound sensor is considered dead/battery-removed.
STALE_SEC = 180
# Require this many consistent packets from a new ID before auto-rebinding.
MIN_CANDIDATE_PACKETS = 3
# Faster threshold when the sensor's RES/test flag is set during battery insert.
MIN_TEST_PACKETS = 2
CANDIDATE_WINDOW_SEC = 300
CANDIDATE_MAX_TEMP_SPREAD_C = 3.0
# Forget inactive neighbor IDs after 30 days in case a future random ID collides.
NEIGHBOR_TTL_SEC = 30 * 86400
# Number of packets while all local slots on a channel are healthy to mark an ID as neighbor.
MIN_NEIGHBOR_PACKETS = 2

DEFAULT_SENSORS: dict[str, dict[str, int]] = {
    "int": {"channel": 1, "id": 100},
    "out": {"channel": 2, "id": 32},
    "out2": {"channel": 2, "id": 170},
    "kid": {"channel": 3, "id": 100},
}


def _atomic_write(path: str, content: str) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


class SensorTracker:
    def __init__(self, state_file: str = STATE_FILE, shm_dir: str = SHM_DIR, now: float | None = None) -> None:
        self.state_file = state_file
        self.shm_dir = shm_dir
        self.meta_file = os.path.join(shm_dir, "sdr-meta.json")
        t0 = time.time() if now is None else now

        self.sensors: dict[str, dict[str, int]] = {}
        self.neighbors: dict[str, float] = {}  # "ch:id" -> last_seen epoch
        self._load_state(t0)

        # Give all configured sensors a full STALE_SEC grace window on startup.
        self.started_at: float = t0
        self.last_seen: dict[str, float] = {slot: t0 for slot in self.sensors}
        self.meta: dict[str, object] = {"_started_at": int(t0)}
        self._unknown_seen: dict[str, list[tuple[float, float]]] = {}  # "ch:id" -> [(ts, temp)]
        self._ambiguous_warned: dict[str, float] = {}
        self._last_neighbor_save: float = t0
        try:
            _atomic_write(self.meta_file, json.dumps(self.meta, indent=2, sort_keys=True) + "\n")
        except Exception:
            pass

    def _load_state(self, now: float) -> None:
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.sensors = {
                    slot: {"channel": int(v["channel"]), "id": int(v["id"])}
                    for slot, v in data.get("sensors", {}).items()
                }
                self.neighbors = {
                    k: float(ts)
                    for k, ts in data.get("neighbors", {}).items()
                    if (now - float(ts)) < NEIGHBOR_TTL_SEC
                }
                if self.sensors:
                    return
            except Exception as exc:
                syslog.syslog(syslog.LOG_WARNING, f"Failed loading {self.state_file}: {exc}; using defaults")

        self.sensors = {k: dict(v) for k, v in DEFAULT_SENSORS.items()}
        self.neighbors = {}
        self._save_state(now)

    def _save_state(self, now: float) -> None:
        self.neighbors = {
            k: ts for k, ts in self.neighbors.items() if (now - ts) < NEIGHBOR_TTL_SEC
        }
        payload = {
            "sensors": self.sensors,
            "neighbors": {k: round(ts, 1) for k, ts in sorted(self.neighbors.items())},
        }
        try:
            parent = os.path.dirname(self.state_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            _atomic_write(self.state_file, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        except Exception as exc:
            syslog.syslog(syslog.LOG_WARNING, f"Failed saving {self.state_file}: {exc}")

    def _find_slot(self, channel: int, sensor_id: int) -> str | None:
        for slot, cfg in self.sensors.items():
            if cfg["channel"] == channel and cfg["id"] == sensor_id:
                return slot
        return None

    def _write_slot(self, slot: str, hum: str, temp_str: str, battery_ok: int, now: float) -> None:
        cfg = self.sensors[slot]
        self.last_seen[slot] = now
        slot_path = os.path.join(self.shm_dir, f"sdr-{slot}")
        _atomic_write(slot_path, f"{hum} {temp_str}\n")
        self.meta[slot] = {
            "channel": cfg["channel"],
            "id": cfg["id"],
            "battery_ok": bool(battery_ok),
            "temp": temp_str,
            "hum": hum,
            "last_seen": int(now),
        }
        _atomic_write(self.meta_file, json.dumps(self.meta, indent=2, sort_keys=True) + "\n")

    def handle_packet(self, r: dict, now: float | None = None) -> str | None:
        t = time.time() if now is None else now
        model = r.get("model")
        if model not in ("Nexus-TH", "Nexus-T"):
            raise ValueError(f"unsupported model: {model!r}")

        sensor_id = int(r["id"])
        channel = int(r["channel"])

        if "temperature_F" in r:
            temp_c = (float(r["temperature_F"]) - 32.0) * 5.0 / 9.0
        elif "temperature_C" in r:
            temp_c = float(r["temperature_C"])
        else:
            raise ValueError("missing temperature")

        if not (-45.0 <= temp_c <= 65.0):
            syslog.syslog(syslog.LOG_WARNING, f"Implausible temp {temp_c}C from {model} {sensor_id}-{channel}; ignoring")
            return None
        temp_str = f"{temp_c:.1f}"

        if "humidity" in r:
            hum_val = int(r["humidity"])
            if not (1 <= hum_val <= 100):
                syslog.syslog(syslog.LOG_WARNING, f"Implausible hum {hum_val}% from {model} {sensor_id}-{channel}; ignoring")
                return None
            hum_str = f"{hum_val:d}"
        else:
            hum_str = "U"

        battery_ok = int(r.get("battery_ok", 1))
        test_mode = int(r.get("test", 0))

        # Keep legacy per-ID file in /dev/shm for easy diagnostics
        raw_path = os.path.join(self.shm_dir, f"sdr-{model}-{sensor_id}-{channel}")
        _atomic_write(raw_path, f"{hum_str} {temp_str}\n")

        slot = self._find_slot(channel, sensor_id)
        if slot is not None:
            self._write_slot(slot, hum_str, temp_str, battery_ok, t)
            return slot

        # Unknown (channel, id): check slots on this channel
        key = f"{channel}:{sensor_id}"
        hist = [pt for pt in self._unknown_seen.get(key, []) if (t - pt[0]) <= CANDIDATE_WINDOW_SEC]
        hist.append((t, temp_c))
        self._unknown_seen[key] = hist

        ch_slots = [s for s, cfg in self.sensors.items() if cfg["channel"] == channel]
        if not ch_slots:
            return None

        stale = [s for s in ch_slots if (t - self.last_seen.get(s, 0.0)) > STALE_SEC]

        # If every configured sensor on this channel is healthy, this is a neighbor's sensor.
        if not stale:
            if len(hist) >= MIN_NEIGHBOR_PACKETS:
                is_new = key not in self.neighbors
                self.neighbors[key] = t
                if is_new:
                    syslog.syslog(syslog.LOG_INFO, f"Recorded neighbor Nexus sensor ch={channel} id={sensor_id}")
                    self._save_state(t)
                    self._last_neighbor_save = t
                elif (t - self._last_neighbor_save) > 3600:
                    self._save_state(t)
                    self._last_neighbor_save = t
            return None

        # Never bind to a known neighbor sensor
        if key in self.neighbors and (t - self.neighbors[key]) < NEIGHBOR_TTL_SEC:
            self.neighbors[key] = t
            return None

        if len(stale) > 1:
            if (t - self._ambiguous_warned.get(key, 0.0)) > 600:
                syslog.syslog(
                    syslog.LOG_WARNING,
                    f"Ambiguous new Nexus sensor ch={channel} id={sensor_id}; multiple stale slots: {stale}",
                )
                self._ambiguous_warned[key] = t
            return None

        # Exactly one stale slot on this channel and ID is not a known neighbor -> check consistency
        needed = MIN_TEST_PACKETS if test_mode else MIN_CANDIDATE_PACKETS
        if len(hist) < needed:
            return None

        temps = [pt[1] for pt in hist[-needed:]]
        if (max(temps) - min(temps)) > CANDIDATE_MAX_TEMP_SPREAD_C:
            return None

        target = stale[0]
        old_id = self.sensors[target]["id"]
        self.sensors[target]["id"] = sensor_id
        self._unknown_seen.pop(key, None)
        self._save_state(t)
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"Auto-rebound Nexus slot '{target}' (ch {channel}): id {old_id} -> {sensor_id}",
        )
        self._write_slot(target, hum_str, temp_str, battery_ok, t)
        return target


def main() -> int:
    parser = argparse.ArgumentParser(description="rtl_433 Nexus-TH bridge with auto-rebind")
    parser.add_argument("--bind", nargs=2, metavar=("SLOT", "ID"), help="Manually bind a slot (int/out/out2/kid) to a numeric ID and exit")
    parser.add_argument("--status", action="store_true", help="Print current sensor bindings and exit")
    args = parser.parse_args()

    syslog.openlog("rtl_433-sdr", syslog.LOG_PID, syslog.LOG_DAEMON)
    tracker = SensorTracker()

    if args.status:
        print(json.dumps({"sensors": tracker.sensors, "neighbors": tracker.neighbors}, indent=2, sort_keys=True))
        return 0

    if args.bind:
        slot, new_id_str = args.bind
        if slot not in tracker.sensors:
            print(f"Unknown slot {slot!r}; valid: {sorted(tracker.sensors)}", file=sys.stderr)
            return 1
        new_id = int(new_id_str)
        ch = tracker.sensors[slot]["channel"]
        tracker.sensors[slot]["id"] = new_id
        tracker.neighbors.pop(f"{ch}:{new_id}", None)
        tracker._save_state(time.time())
        print(f"Bound {slot} (ch {ch}) -> id {new_id} in {tracker.state_file}")
        return 0

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            tracker.handle_packet(r)
        except Exception:
            syslog.syslog(syslog.LOG_WARNING, f"Unhandled RF packet: {line}")
            continue
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
