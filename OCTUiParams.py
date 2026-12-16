import copyreg
import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from vortex import Range

from LineScanPattern import line_scan_timing
from ScanParams import AimingScanParams, GalvoTuningScanParams, LineScanParams, RasterScanParams, ScanParams
from VtxEngineParams import (
    VORTEX_DEFAULT_ACCELERATION_LIMIT,
    VORTEX_DEFAULT_SCAN_SAMPLES_PER_SECOND,
    VORTEX_DEFAULT_VELOCITY_LIMIT,
    AcquisitionType,
    VtxEngineParams,
)

local_logger = logging.getLogger("OCTUiParams")

# default location and name for config file
default_config_base = "octui.conf"
default_config_path = Path.home() / ".octui/" / default_config_base


# This stuff is needed for when we call asdict() on a dataclass
# It contains things that cannot be "pickled", and these functions tell the pickler
# process how to do it. Seems counter-intuitive to need to do this.
def pickle_range(r: Range):
    return Range, (r.min, r.max)


copyreg.pickle(Range, pickle_range)


@dataclass
class UiParams:
    # vtx: VtxEngineParams = DEFAULT_VTX_ENGINE_PARAMS
    vtx: VtxEngineParams = field(default_factory=VtxEngineParams)
    scn: ScanParams = field(default_factory=lambda: ScanParams())
    settings: dict[str, Any] = field(default_factory=lambda: {})
    # root folder for saved volume data; "" means not set (SaveVolumeGroupBox uses its default).
    # Config files written before this field existed don't have it and load with the default.
    data_root: str = ""


def pickle_uiparams(u: UiParams):
    local_logger.debug("pickling a UiParams instance")
    return UiParams, (u.vtx, u.scn, u.settings, u.data_root)


copyreg.pickle(UiParams, pickle_uiparams)


class _octui_encoder(json.JSONEncoder):
    def default(self, o):
        try:
            if isinstance(o, UiParams):
                value = asdict(o)
            elif isinstance(o, VtxEngineParams):
                value = asdict(o)
            elif isinstance(o, ScanParams):
                value = asdict(o)
            elif isinstance(o, AcquisitionType):
                value = o.value
            elif isinstance(o, Range):
                value = {"min": o.min, "max": o.max}
            else:
                raise TypeError("Unknown type: {0:s}\n".format(type(o)))
        except TypeError:
            pass
        else:
            return value
        # Let the base class default method raise the TypeError
        return super().default(o)


def _add_legacy_galvo_limits(vtx: dict) -> None:
    """Give a config file from before the galvo limit settings the limits its scans were run with.

    Scans used to be planned for vortex's default 100k samples/s and default limits, but played at
    ssrc_triggers_per_second. Running r = rate / 100k times faster scales velocity by r and
    acceleration by r^2, so these limits, with the scan told the true rate, give the same waveforms.
    """
    if "galvo_velocity_limit" in vtx and "galvo_acceleration_limit" in vtx:
        return
    r = (
        vtx.get("ssrc_triggers_per_second", VORTEX_DEFAULT_SCAN_SAMPLES_PER_SECOND)
        / VORTEX_DEFAULT_SCAN_SAMPLES_PER_SECOND
    )
    vtx.setdefault("galvo_velocity_limit", VORTEX_DEFAULT_VELOCITY_LIMIT * r)
    vtx.setdefault("galvo_acceleration_limit", VORTEX_DEFAULT_ACCELERATION_LIMIT * r * r)
    local_logger.info(
        "No galvo limits in the config: using %g units/s and %g units/s^2, as the scans were effectively run with",
        vtx["galvo_velocity_limit"],
        vtx["galvo_acceleration_limit"],
    )


def _convert_legacy_line_triggers(scn: ScanParams, vtx: VtxEngineParams) -> None:
    """Convert a line scan's old trigger B-scan index to the time (ms) at which that B-scan starts."""
    for name, p in scn.scans.items():
        index = getattr(p, "_legacy_strobe_bscan_index", None)
        if not isinstance(p, LineScanParams) or index is None:
            continue
        del p._legacy_strobe_bscan_index  # type: ignore[attr-defined]
        timing = line_scan_timing(p, vtx)
        if 0 <= index < len(timing.segment_starts):
            p.strobe_time_ms = timing.time_ms_at(timing.segment_starts[index])
        local_logger.info(
            "Line scan '%s': trigger at B-scan %d converted to %g ms after the start of the volume",
            name,
            index,
            p.strobe_time_ms,
        )


class _octui_decoder(json.JSONDecoder):
    def __init__(self):
        json.JSONDecoder.__init__(self, object_hook=_octui_decoder.from_dict)

    @staticmethod
    def from_dict(d):
        # print('from_dict: ', d.keys())
        if d.keys() == {"min", "max"}:
            return Range(d["min"], d["max"])
        elif {"acquisition_type", "galvo_delay", "galvo_slow_voltage_range", "save_profiler_data"}.issubset(d.keys()):
            # This should be the VtxEngineParams object itself.
            d["acquisition_type"] = AcquisitionType(d["acquisition_type"])
        elif {"vtx", "scn"}.issubset(d.keys()):
            _add_legacy_galvo_limits(d["vtx"])
            d["vtx"] = VtxEngineParams(**d["vtx"])
            d["scn"] = ScanParams(**d["scn"])
            _convert_legacy_line_triggers(d["scn"], d["vtx"])
            # if no settings, create a new one.
            if "settings" not in d:
                d["settings"] = {}
        elif {
            "ascans_per_bscan",
            "bscans_per_volume",
            "bidirectional_segments",
            "segment_extent",
            "volume_extent",
            "angle",
        }.issubset(d.keys()):
            return RasterScanParams(
                ascans_per_bscan=d["ascans_per_bscan"],
                bscans_per_volume=d["bscans_per_volume"],
                bidirectional_segments=d["bidirectional_segments"],
                segment_extent=d["segment_extent"],
                volume_extent=d["volume_extent"],
                angle=d["angle"],
            )
        elif {"ascans_per_bscan", "bscans_per_volume", "bidirectional_segments", "aim_extent", "angle"}.issubset(
            d.keys()
        ):
            return AimingScanParams(
                ascans_per_bscan=d["ascans_per_bscan"],
                bscans_per_volume=d["bscans_per_volume"],
                bidirectional_segments=d["bidirectional_segments"],
                aim_extent=d["aim_extent"],
                angle=d["angle"],
            )
        elif {"ascans_per_bscan", "bidirectional_segments", "line_extent", "lines_per_volume", "angle"}.issubset(
            d.keys()
        ):
            lp = LineScanParams(
                ascans_per_bscan=d["ascans_per_bscan"],
                bidirectional_segments=d["bidirectional_segments"],
                line_extent=d["line_extent"],
                lines_per_volume=d["lines_per_volume"],
                angle=d["angle"],
                strobe_enabled=d["strobe_enabled"],
                strobe_output_line=d["strobe_output_line"],
                strobe_time_ms=d.get("strobe_time_ms", 0.0),
            )
            if "strobe_time_ms" not in d and "strobe_bscan_index" in d:
                # older files give the trigger as a B-scan index. It is converted to a time once the
                # engine's trigger rate is known (_convert_legacy_line_triggers).
                lp._legacy_strobe_bscan_index = d["strobe_bscan_index"]  # type: ignore[attr-defined]
            return lp
        elif {"ascans_per_bscan", "tuning_extent", "lines_per_volume"}.issubset(d.keys()):
            return GalvoTuningScanParams(
                ascans_per_bscan=d["ascans_per_bscan"],
                tuning_extent=d["tuning_extent"],
                lines_per_volume=d["lines_per_volume"],
            )
        return d


class OCTUiParams:
    def __init__(self, config_file="", load=True):

        if len(config_file):
            maybepath = Path(config_file)
            if not maybepath.exists():
                local_logger.warning("Config file {0:s} not found.".format(config_file))
            self.__cfgpath = maybepath
        else:
            self.__cfgpath = default_config_path

        # if load is False, just create a dummy struct, otherwise, load the file.
        if not load:
            params = UiParams()
            self._vtx = params.vtx
            self._scn = params.scn
            self._settings = params.settings
            self._data_root = params.data_root
            local_logger.info("created dummy config file")
        else:
            self.load()
        self._isdirty = False

    @property
    def vtx(self):
        return self._vtx

    @vtx.setter
    def vtx(self, value):
        if not self._vtx == value:
            self._isdirty = True
            self._vtx = value

    # dispersion setter is explicit to ensure isdirty gets set.
    # This value has a widget independent of the VtxEngineParametersDialog
    # When it is updated we must directly access the contents of self._vtx,
    # which bypasses the isdirty business.

    @property
    def dispersion(self):
        return self._vtx.dispersion

    @dispersion.setter
    def dispersion(self, value):
        if not self._vtx.dispersion == value:
            self._isdirty = True
            self._vtx.dispersion = value

    @property
    def scn(self):
        return self._scn

    @scn.setter
    def scn(self, value):
        if not self._scn == value:
            self._isdirty = True
            self._scn = value

    @property
    def settings(self):
        return self._settings

    @settings.setter
    def settings(self, value):
        if not self._settings == value:
            self._isdirty = True
            self._settings = value

    @property
    def data_root(self) -> str:
        """Root folder for saved volume data, or "" if not set."""
        return self._data_root

    @data_root.setter
    def data_root(self, value: str):
        if not self._data_root == value:
            self._isdirty = True
            self._data_root = value

    @property
    def path(self):
        return self.__cfgpath

    @path.setter
    def path(self, p: Path):
        self.__cfgpath = p

    def load(self, config_file=""):
        if len(config_file):
            maybepath = Path(config_file)
            if not maybepath.exists():
                raise FileNotFoundError("Config file {0:s} not found.".format(config_file))
            else:
                use_this_path = maybepath
        else:
            if self.__cfgpath.exists():
                use_this_path = self.__cfgpath
            else:
                raise FileNotFoundError("Config file {0:s} not found.".format(str(self.__cfgpath)))

        local_logger.info("loading OCTUi config from {0:s}".format(str(use_this_path)))
        with use_this_path.open(mode="r") as f:
            dct = json.load(f, cls=_octui_decoder)

        params = UiParams(**dct)
        self._vtx = params.vtx
        self._scn = params.scn
        self._settings = params.settings
        self._data_root = params.data_root
        self.__cfgpath = use_this_path

    def isdirty(self):
        return self._isdirty

    def mark_dirty(self):
        """Mark the params as changed, e.g. when they no longer match the file at self.path."""
        self._isdirty = True

    def save(self, config_file=""):

        # Save to the given filename.
        # If the filename already exists, overwrite it.
        # If the filename doesn't exist, create it.
        # If the filename is empty, use the private __cfgpath member,
        # and apply the same rules to it.
        if len(config_file):
            use_this_path = Path(config_file)
        else:
            use_this_path = self.__cfgpath

        local_logger.info("saving OCTUi config to {0:s}".format(str(use_this_path)))

        # Check if directory exists.
        if not use_this_path.exists():
            local_logger.info("Creating directory {0:s}".format(str(use_this_path.parent)))
            use_this_path.parent.mkdir(exist_ok=True)

        with use_this_path.open(mode="w", encoding="utf-8") as f:
            params = UiParams(self._vtx, self._scn, self._settings, self._data_root)
            json.dump(params, f, indent=2, cls=_octui_encoder)

        # The params now match their own file. Saving elsewhere (save as, volume .conf) does not change that.
        if use_this_path == self.__cfgpath:
            self._isdirty = False


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)

    from argparse import ArgumentDefaultsHelpFormatter, ArgumentParser

    parser = ArgumentParser(
        description="Initialize/update OCTUi config file.", formatter_class=ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--create", action="store_true", help="create new config file")
    parser.add_argument("--update", action="store_true", help="create new config file")
    parser.add_argument(
        "--config", default="", help="path to config file [default = {0:s}]".format(str(default_config_path))
    )
    args = parser.parse_args()

    # check if a config file was passed with --config arg
    # If --create, this will be the new file created (dir must exist, and file must not)
    # If --update, this file must already exist, and it will be overwritten
    use_config_path = default_config_path
    if len(args.config) > 0:
        use_config_path = Path(args.config)
        if not use_config_path.parent.exists():
            local_logger.error("config file folder {0:s} does not exist".format(str(use_config_path.parent)))
            sys.exit()

    if args.create:
        local_logger.info("creating new config file")

        # check that use_config_path does not already exist
        if use_config_path.exists():
            local_logger.error(
                "config file {0:s} already exists - please move, remove, or rename".format(str(use_config_path))
            )
            sys.exit()

        # load config file from the dir where this file lives
        script_directory = Path(__file__).parent.resolve()
        octui_file = script_directory / "octui.conf"
        p = OCTUiParams(config_file=str(octui_file), load=True)

        # now change the path of the OCTUiParams object and save
        p.path = use_config_path
        p.save()
        local_logger.info("Done.")

    elif args.update:
        local_logger.info("Load existing config file...")
        if not use_config_path.exists():
            local_logger.error("Cannot update config file {0:s}, file not found.".format(str(use_config_path)))
        p = OCTUiParams(config_file=args.config, load=True)
        p.save()
        local_logger.info("Done.")
    else:
        local_logger.error("Must specify --create or --update")
