"""Read local Jetson counters at most once per second."""

from pathlib import Path
import time


def read(path):
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


class DeviceTelemetry:
    def __init__(self):
        self.started = time.monotonic()
        self.sampled = float("-inf")
        self.cpu_counter = None
        self.current = {}

    def _cpu(self):
        try:
            first_line = read("/proc/stat").splitlines()[0].split()
            ticks = [int(value) for value in first_line[1:9]]
            counter = (sum(ticks), ticks[3] + ticks[4])
        except (ValueError, IndexError):
            return None
        last, self.cpu_counter = self.cpu_counter, counter
        if last and counter[0] > last[0]:
            return round(100.0 * (1 - (counter[1] - last[1]) / (counter[0] - last[0])), 1)
        return None

    def snapshot(self, now):
        if now - self.sampled >= 1:
            memory = {}
            for line in read("/proc/meminfo").splitlines():
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    try:
                        memory[key] = int(value.split()[0]) * 1024
                    except (ValueError, IndexError):
                        pass
            gpu = None
            for path in ("/sys/devices/gpu.0/load", "/sys/class/devfreq/57000000.gpu/device/load"):
                try:
                    load = int(read(path))
                except ValueError:
                    continue
                if 0 <= load <= 1000:
                    gpu = load / 10.0
                    break
            temperatures = []
            for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
                if read(zone / "type").lower().startswith(("cpu", "gpu", "soc")):
                    try:
                        value = int(read(zone / "temp")) / 1000.0
                    except ValueError:
                        continue
                    if 0 < value < 150:
                        temperatures.append(value)
            total, available = memory.get("MemTotal"), memory.get("MemAvailable")
            self.current = {"cpu_pct": self._cpu(), "gpu_pct": gpu, "memory_total_bytes": total,
                            "memory_used_bytes": total - available if total and available is not None else None,
                            "temperature_c": max(temperatures) if temperatures else None}
            self.sampled = now
        return dict(self.current, uptime_sec=max(0, int(now - self.started)))
