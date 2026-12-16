"""The line scan's pattern, and conversion between time in the volume and engine samples.

The engine (and the strobe output) run at one sample per swept-source trigger, flyback included. A
time T after the start of a volume is therefore sample round(T * f), where f is the engine's
ssrc_triggers_per_second. The scan is told that rate (apply_scan_limits), so its sampling interval is
1 / f.

vortex adds flyback samples after every B-scan (how many depends on the galvo dynamics limits), so
the start of each B-scan is read from the generated scan's markers rather than computed from A-scan
counts.

An Event marker in segments[k].markers is placed at the start of segment k plus Event.sample, and
Event.sample may run past the segment's A-scans into its flyback. So any sample in the volume can
carry the trigger.
"""

from bisect import bisect_right
from dataclasses import dataclass
from math import radians

from vortex import Range
from vortex.marker import Flags, SegmentBoundary
from vortex.scan import FreeformScan, FreeformScanConfig, RasterScanConfig, Segment

from ScanParams import LineScanParams
from VtxEngineParams import VtxEngineParams, apply_scan_limits


def line_segments(params: LineScanParams, flags: int = 0) -> list[Segment]:
    """The B-scans (segments) of one line-scan volume."""
    cfg = RasterScanConfig()
    cfg.bscans_per_volume = params.lines_per_volume
    cfg.ascans_per_bscan = params.ascans_per_bscan
    cfg.bscan_extent = params.line_extent
    cfg.angle = radians(params.angle)
    cfg.volume_extent = Range(0, 0)
    cfg.bidirectional_segments = params.bidirectional_segments
    cfg.flags = Flags(flags)
    return cfg.to_segments()


def line_scan(segments: list[Segment], loop: bool, vtx: VtxEngineParams) -> FreeformScan:
    """The scan that plays the segments, planned for the engine's rate and galvo limits."""
    ffsc = FreeformScanConfig()
    ffsc.pattern = segments
    ffsc.loop = loop
    apply_scan_limits(ffsc, vtx)
    scan = FreeformScan()
    scan.initialize(ffsc)
    return scan


@dataclass
class LineScanTiming:
    """Sample positions in one line-scan volume (sample 0 is the start of the volume)."""

    segment_starts: list[int]  # sample at which each B-scan starts
    samples: int  # samples in the volume, flyback included
    dt: float  # seconds per sample: 1 / the engine's ssrc_triggers_per_second

    @property
    def duration_ms(self) -> float:
        return 1000.0 * self.samples * self.dt

    def sample_at(self, time_ms: float) -> int:
        """The sample nearest time_ms after the start of the volume."""
        return round(time_ms / 1000.0 / self.dt)

    def time_ms_at(self, sample: int) -> float:
        return 1000.0 * sample * self.dt

    def locate(self, sample: int) -> tuple[int, int] | None:
        """(segment index, offset from that segment's start) for a sample, or None if outside the volume."""
        if not 0 <= sample < self.samples:
            return None
        k = bisect_right(self.segment_starts, sample) - 1
        return k, sample - self.segment_starts[k]


def line_scan_timing(params: LineScanParams, vtx: VtxEngineParams) -> LineScanTiming:
    """Build the volume once (without any Event) and read where each B-scan starts."""
    scan = line_scan(line_segments(params), loop=False, vtx=vtx)
    starts = [m.sample for m in scan.scan_markers() if isinstance(m, SegmentBoundary)]
    return LineScanTiming(starts, len(scan.scan_buffer()), scan.config.sampling_interval)
