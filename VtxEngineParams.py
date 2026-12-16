from dataclasses import dataclass, field
from enum import Enum

from vortex import Range


class AcquisitionType(Enum):
    ALAZAR_ACQUISITION = 1
    FILE_ACQUISITION = 2


@dataclass
class VtxEngineParams:
    # acquisition type
    acquisition_type: AcquisitionType = AcquisitionType.ALAZAR_ACQUISITION

    # Acquisition params
    ascans_per_block: int = 0
    samples_per_ascan: int = 0
    blocks_to_acquire: int = 0
    trigger_delay_samples: int = 0
    laser_port: str = "COM3"

    # left over from scan parameters
    galvo_delay: float = 0.0

    # other galvo stuff
    galvo_enabled: bool = True
    galvo_clock_source: str = "pfi12"
    galvo_slow_voltage_range: Range = field(default_factory=Range)
    galvo_fast_voltage_range: Range = field(default_factory=Range)
    galvo_slow_units_per_volt: float = 1.5
    galvo_fast_units_per_volt: float = 1.5
    galvo_slow_device_channel: str = "Dev1/ao0"
    galvo_fast_device_channel: str = "Dev1/ao1"
    # Dynamics limits (both axes, in scan units) that vortex plans flyback and corners with. The
    # defaults are vortex's own. Config files from before these settings existed are given the
    # limits their scans were effectively run with (see OCTUiParams).
    galvo_velocity_limit: float = 8000.0
    galvo_acceleration_limit: float = 5.0e6

    # strobe stuff
    strobe_enabled: bool = True
    strobe_clock_source: str = "pf12"
    strobe_device_channel: str = "Dev1/port0"

    # dispersion
    dispersion: tuple = (-1.8e-05, 0)

    # hardware configuration
    ssrc_triggers_per_second: int = 100000
    ssrc_clock_rising_edges_per_trigger: int = 1280

    internal_clock: bool = False
    clock_samples_per_second: int = int(500e6)
    external_clock_level_pct: int = 50
    clock_channel: str = "B"
    input_channel: str = "A"
    input_channel_range_millivolts: int = 1000
    trigger_range_millivolts: int = 5000
    trigger_level_fraction: float = 0.1

    # engine memory parameters
    blocks_to_allocate: int = 128
    preload_count: int = 32

    # processing control
    process_slots: int = 2

    # logging
    log_level: int = 1

    # only when FILE_ACQUISITION is used
    input_file: str = ""

    # other
    save_profiler_data: bool = False


DEFAULT_VTX_ENGINE_PARAMS = VtxEngineParams(
    acquisition_type=AcquisitionType.ALAZAR_ACQUISITION,
    ascans_per_block=1000,
    samples_per_ascan=1280,
    blocks_to_acquire=0,
    trigger_delay_samples=0,
    # galvo
    galvo_delay=0.0,
    galvo_enabled=True,
    galvo_clock_source="pfi12",
    galvo_slow_voltage_range=Range(-3, 3),
    galvo_fast_voltage_range=Range(-3, 3),
    galvo_slow_units_per_volt=1.5,
    galvo_fast_units_per_volt=1.5,
    galvo_slow_device_channel="Dev1/ao0",
    galvo_fast_device_channel="Dev1/ao1",
    galvo_velocity_limit=8000.0,
    galvo_acceleration_limit=5.0e6,
    # strobe
    strobe_enabled=True,
    strobe_clock_source="pfi12",
    strobe_device_channel="Dev1/port0",
    # dispersion
    dispersion=(-1.8e-05, 0),
    # These are probably rig-specific? Hasn't been an issue to use these.
    blocks_to_allocate=128,
    preload_count=32,
    # hardware configuration
    # swept_source=source.Axsun100k,
    ssrc_triggers_per_second=100000,
    ssrc_clock_rising_edges_per_trigger=1280,
    internal_clock=False,
    clock_samples_per_second=int(500e6),  # ATS 9350 - applies to internal clock only
    external_clock_level_pct=50,  # only relevant if internal_clock is False
    clock_channel="B",
    input_channel="A",
    input_channel_range_millivolts=1000,
    trigger_range_millivolts=5000,
    trigger_level_fraction=0.10,
    # engine memory parameters
    process_slots=2,  # I think this is for in-stream processing?
    # logging
    log_level=1,  # 1 is normal, 0 is debug-level
    # only when FILE_ACQUISITION is used
    input_file="",
    # other
    save_profiler_data=False,
)


# vortex's scan defaults: the rate a scan is planned for, unless told otherwise, and its limits.
VORTEX_DEFAULT_SCAN_SAMPLES_PER_SECOND = 100000
VORTEX_DEFAULT_VELOCITY_LIMIT = 8000.0
VORTEX_DEFAULT_ACCELERATION_LIMIT = 5.0e6


def galvo_position_limits(vtx: VtxEngineParams) -> tuple[Range, Range]:
    """Scan positions (scan units) each galvo can reach within its voltage range, as (axis 0, axis 1).

    Axis 0 of a scan drives the slow-axis output and axis 1 the fast-axis output (see
    VtxBaseEngine: GalvoTarget channels 0 and 1). The NI output clips voltages outside the range.
    """

    def reach(voltage_range: Range, units_per_volt: float) -> Range:
        a = voltage_range.min * units_per_volt
        b = voltage_range.max * units_per_volt
        return Range(min(a, b), max(a, b))

    return (
        reach(vtx.galvo_slow_voltage_range, vtx.galvo_slow_units_per_volt),
        reach(vtx.galvo_fast_voltage_range, vtx.galvo_fast_units_per_volt),
    )


def apply_scan_limits(cfg, vtx: VtxEngineParams) -> None:
    """Tell a vortex scan config (RasterScanConfig, RadialScanConfig, FreeformScanConfig, ...) the
    engine's sample rate and the galvo limits, before the scan is initialized.

    The engine outputs one scan sample per swept-source trigger, but a scan is built separately and
    is planned for its own samples_per_second (100k by default): it must be told the engine's rate,
    or its flyback and corners are planned for the wrong time scale.

    vortex plans the whole path (A-scans, flyback, corners, the return to the start and switches
    between scans) within each axis's velocity, acceleration and position limits. The position
    limits are the galvo voltage ranges times units/V, so nothing is clipped by the NI output. A
    scan that cannot fit raises RuntimeError: from initialize() for velocity, but for position only
    when its path is generated, so call check_scan() before giving a scan to the engine.
    """
    cfg.samples_per_second = vtx.ssrc_triggers_per_second
    positions = galvo_position_limits(vtx)
    limits = cfg.limits  # a copy: modify, then assign back
    for axis, limit in enumerate(limits):
        limit.velocity = vtx.galvo_velocity_limit
        limit.acceleration = vtx.galvo_acceleration_limit
        if axis < len(positions):
            limit.position = positions[axis]
    cfg.limits = limits


def check_scan(scan):
    """Generate the scan's path now, so a scan that does not fit its limits raises RuntimeError
    here rather than in the engine. Returns the scan."""
    scan.scan_buffer()
    return scan


@dataclass
class FileSaveConfig:
    type: str  # should be 'ascans' or 'spectra'
    save: bool = False
    filename: str = ""
    extension: str = ""
