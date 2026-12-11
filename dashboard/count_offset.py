"""Server-side cycle-count offset.

Firmware older than 2.2.0 can't set its cycle count to an arbitrary value
(only reset it to 0). For those boards the dashboard keeps an offset that is
added to the count (and target) in every telemetry packet before it is shown
or stored. Once the board runs 2.2.0+, "Set count" writes the real value to
the ESP32 and the offset is cleared.

The offset is persisted as a `count_offset` event in mst_events, so it
survives server restarts.
"""

from db import MstStore

SET_COUNT_MIN_FW = (2, 2, 0)


def _fw_tuple(fw):
    try:
        return tuple(int(x) for x in str(fw).split(".")[:3])
    except (TypeError, ValueError):
        return (0, 0, 0)


class CountOffset:
    def __init__(self, store: MstStore):
        self.store = store
        self.offset = 0
        self.raw_cycles = None   # count as the ESP32 reports it
        self.fw = None
        if store.enabled:
            try:
                ev = store.latest_event("count_offset")
                if ev and ev.get("detail"):
                    self.offset = int(ev["detail"].get("offset", 0))
                print(f"[COUNT] offset = {self.offset}")
            except Exception as e:
                print(f"[COUNT] could not load offset: {e}")

    @property
    def device_can_set_count(self) -> bool:
        return _fw_tuple(self.fw) >= SET_COUNT_MIN_FW

    def adjust(self, d: dict) -> dict:
        """Apply the offset to a regular telemetry packet (returns a copy if changed)."""
        self.raw_cycles = d.get("cycles", self.raw_cycles)
        self.fw = d.get("fw", self.fw)
        if not self.offset or d.get("cycles") is None:
            return d
        d = dict(d)
        d["cycles"] = d["cycles"] + self.offset
        if d.get("target"):
            d["target"] = d["target"] + self.offset
        d["count_offset"] = self.offset
        return d

    def device_target(self, target_total: int) -> int:
        """Convert a total-count target typed on the dashboard to the board's own count."""
        if not target_total:
            return 0
        return target_total - self.offset

    def set(self, offset: int):
        delta = offset - self.offset
        self.offset = offset
        self.store.record_event("count_offset", {"offset": offset, "device_count": self.raw_cycles})
        if delta:
            self.store.shift_open_run_start(delta)
