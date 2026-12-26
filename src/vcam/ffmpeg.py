"""Build the ffmpeg command that publishes a camera into MediaMTX."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from . import encoders
from .models import (
    RTSP_PASSTHROUGH_CODECS,
    CameraSpec,
    SimulationMode,
    StreamMode,
    VideoCodec,
    VideoSettings,
)
from .picture import DEFAULT_HEIGHT, SWITCH_OPTIONS, PictureEffect, effect_filters
from .probe import MediaInfo
from .sources import live_input_options

#: What `degraded` falls back to when the camera sets no bitrate/GOP of its own:
#: a bandwidth-starved feed with visible blocking and rare keyframes.
DEGRADED_BITRATE = "150k"
DEGRADED_GOP = 300
#: Noise is worst-case for an encoder — uncapped it pushes tens of Mbit/s per
#: camera. Cap it at a plausible camera bitrate unless the camera sets its own.
NOISE_BITS = 4_000_000
NOISE_BITRATE = f"{NOISE_BITS // 1_000_000}M"
#: Frame rate a `frozen` camera holds its picture at.
FREEZE_FPS = 1
#: Frame rate taken when neither the camera nor the probe says one.
DEFAULT_FPS = 25.0
#: Time between keyframes of a stream encoded for its picture effects, unless it sets its own.
EFFECTS_KEYFRAME_SECONDS = 2


def resolve_mode(camera: CameraSpec, info: MediaInfo | None) -> StreamMode:
    """Turn ``auto`` into a concrete mode using the probed source codec.

    Falls back to ``copy`` when the source could not be probed: passthrough is the
    cheapest option and any incompatibility surfaces immediately as a publisher error.
    """
    if camera.mode is not StreamMode.AUTO:
        return camera.mode
    if camera.is_device:
        return StreamMode.TRANSCODE  # a device delivers raw frames
    if camera.is_live:
        return StreamMode.COPY
    if info is None or info.codec is None:
        return StreamMode.COPY
    if info.codec.lower() in RTSP_PASSTHROUGH_CODECS:
        return StreamMode.COPY
    return StreamMode.TRANSCODE


def _stutter_filters(camera: CameraSpec, info: MediaInfo | None) -> list[str]:
    """Freeze the picture for `duration` out of every `interval + duration`.

    `select` drops the frames of the freeze window and `fps` refills the gap by
    repeating the last frame, so the picture holds while the stream keeps
    flowing at a constant rate. Doing it inside one filter graph — rather than
    swapping publishers — matters: swapping tears the path's stream down and
    leaves already-attached readers stalled for good.
    """
    sim = camera.simulation
    period = sim.interval + sim.duration
    rate = camera.video.fps or (info.fps if info is not None and info.fps else None)
    rate = rate or DEFAULT_FPS
    # Single quotes keep the expression's commas from splitting the graph.
    return [
        f"select='lt(mod(t,{_format_number(period)}),{_format_number(sim.interval)})'",
        f"fps={_format_number(rate)}",
    ]


def simulation_filters(camera: CameraSpec, info: MediaInfo | None = None) -> list[str]:
    """ffmpeg filters contributed by the camera's simulation mode.

    Extra user filters are appended last so they apply on top of the fault.
    """
    sim = camera.simulation
    filters: list[str] = []

    if sim.mode is SimulationMode.NOISE:
        filters.append(f"noise=alls={sim.noise_level}:allf=t")
    elif sim.mode is SimulationMode.BLACKOUT:
        # lutyuv (not lut) so the filter is applied to luma/chroma whatever the
        # decoded pixel format is: with RGB input the y/u/v names are plain
        # aliases for c0/c1/c2 and would tint the picture instead of blanking it.
        filters.append("lutyuv=y=0:u=128:v=128")
    elif sim.mode is SimulationMode.FROZEN:
        filters.append(f"fps={FREEZE_FPS}")
    elif sim.mode is SimulationMode.STUTTER:
        filters.extend(_stutter_filters(camera, info))

    if sim.filters:
        filters.append(sim.filters)
    return filters


def simulation_forces_transcode(camera: CameraSpec, info: MediaInfo | None = None) -> bool:
    """Whether the simulation needs a decode/encode pass.

    Filters rewrite the pixels and ``degraded`` rewrites the bitstream; neither
    survives passthrough, so both override ``copy``.
    """
    if (
        camera.is_live and camera.simulation.mode is not SimulationMode.NORMAL
    ) or camera.simulation.mode is SimulationMode.DEGRADED:
        return True
    return bool(simulation_filters(camera, info))


def effective_mode(camera: CameraSpec, info: MediaInfo | None) -> StreamMode:
    """The mode the publisher really runs, simulation included.

    ``resolve_mode`` answers "what does this source need?"; this answers "what
    will ffmpeg actually do?", which is what the CLI and health file report.
    """
    mode = resolve_mode(camera, info)
    if mode is StreamMode.COPY and simulation_forces_transcode(camera, info):
        return StreamMode.TRANSCODE
    return mode


def encoded_for(
    camera: CameraSpec, info: MediaInfo | None, effects: Collection[PictureEffect]
) -> CameraSpec:
    """``camera`` as it is published when ``effects`` can be switched on: always encoded.

    A stream that passes its source through keeps the codec, the size and the
    rate of the source, and its bitrate when it is known. Keyframes come often,
    for the readers that connect again once the publisher has. It keeps the
    times and the orientation of its frames too, see :func:`_passes_through`.
    """
    if not effects:
        return camera
    noisy = PictureEffect.NOISE in effects
    height = info.height if info is not None else None
    video = camera.video
    if effective_mode(camera, info) is StreamMode.COPY:
        source = (info.codec or "").lower() if info is not None else ""
        bitrate = info.bitrate if info is not None else None
        if bitrate and noisy:
            bitrate = max(bitrate, NOISE_BITS)  # Any lower, and the encoder smooths the noise.
        unknown = None if noisy else encoders.default_bitrate(height or DEFAULT_HEIGHT)
        video = VideoSettings(
            codec=VideoCodec.H265 if source in ("hevc", "h265") else VideoCodec.H264,
            encoder=encoders.AUTO,
            bitrate=f"{bitrate // 1000}k" if bitrate else unknown,
        )
        camera = camera.model_copy(update={"video": video})
    update: dict[str, object] = {}
    if noisy and video.bitrate is None:
        update["bitrate"] = _effective_bitrate(camera) or NOISE_BITRATE
    if video.gop is None and _effective_gop(camera) is None:
        rate = video.fps or (info.fps if info is not None else None) or DEFAULT_FPS
        update["gop"] = max(1, round(rate * EFFECTS_KEYFRAME_SECONDS))
    video = video.model_copy(update=update)
    return camera.model_copy(update={"mode": StreamMode.TRANSCODE, "video": video})


def _passes_through(camera: CameraSpec, info: MediaInfo | None) -> bool:
    """Whether the stream has the frames of its source, as they are stored, outside a run."""
    return effective_mode(camera, info) is StreamMode.COPY


def _global_options(ffmpeg: str, log_level: str, *, switched: bool) -> list[str]:
    """What comes before the input; ``switched`` for one whose effects are turned on and off."""
    interaction = SWITCH_OPTIONS if switched else ["-nostdin"]
    return [ffmpeg, "-hide_banner", *interaction, "-loglevel", log_level]


def build_publish_command(
    camera: CameraSpec,
    target_url: str,
    *,
    info: MediaInfo | None = None,
    ffmpeg: str = "ffmpeg",
    log_level: str = "warning",
    input_args: Sequence[str] | None = None,
    effects: Collection[PictureEffect] = (),
) -> list[str]:
    """Return the full ffmpeg argv publishing *camera* to *target_url*.

    ``input_args`` replace the options that open the source; a device source
    needs them, as only its backend knows how to open it. ``effects`` are
    ready to be switched on by a :class:`~vcam.picture.PictureSwitch`.
    """
    as_stored = bool(effects) and _passes_through(camera, info)
    camera = encoded_for(camera, info, effects)
    mode = effective_mode(camera, info)

    cmd = _global_options(ffmpeg, log_level, switched=bool(effects))
    cmd += ["-noautorotate"] if as_stored else []
    cmd += _input_options(camera, input_args)
    cmd += _seek_options(camera)

    # --- video ----------------------------------------------------------------
    if mode is StreamMode.COPY:
        cmd += ["-c:v", "copy"]
    else:
        filters = [
            *_build_filters(camera, info),
            *effect_filters(effects, 0, _height(camera, info)),
        ]
        if filters:
            cmd += ["-vf", ",".join(filters)]
        cmd += _encoder_options(camera)

    cmd += _audio_options(camera)
    cmd += _output_options(camera, target_url, as_stored=as_stored)
    return cmd


def build_sensor_command(
    outputs: Sequence[tuple[CameraSpec, str]],
    *,
    info: MediaInfo | None = None,
    ffmpeg: str = "ffmpeg",
    log_level: str = "warning",
    input_args: Sequence[str] | None = None,
    effects: Mapping[int, Collection[PictureEffect]] | None = None,
) -> list[str]:
    """Return one ffmpeg argv publishing every stream of a sensor.

    ``outputs`` pairs each stream (cameras that agree on the sensor settings,
    see :data:`~vcam.models.SENSOR_FIELDS`) with its publish URL. The source
    is opened once: copy streams pass its packets through, and transcoded
    streams share one decode and the sensor's simulation filters, then split
    to their own scale, rate and encoder. ``effects`` gives the picture
    effects of a stream, by its number in ``outputs``. One stream falls back
    to :func:`build_publish_command`.
    """
    effects = {index: ready for index, ready in (effects or {}).items() if ready}
    if len(outputs) == 1:
        camera, url = outputs[0]
        return build_publish_command(
            camera,
            url,
            info=info,
            ffmpeg=ffmpeg,
            log_level=log_level,
            input_args=input_args,
            effects=effects.get(0, ()),
        )
    sensor = outputs[0][0]
    copied = {index for index, (camera, _) in enumerate(outputs) if _passes_through(camera, info)}
    as_stored = copied & effects.keys()
    outputs = [
        (encoded_for(camera, info, effects.get(index, ())), url)
        for index, (camera, url) in enumerate(outputs)
    ]
    cmd = _global_options(ffmpeg, log_level, switched=bool(effects))
    if as_stored and len(copied) == len(outputs):
        # The others share the decoded picture, which is turned for them.
        cmd += ["-noautorotate"]
    cmd += _input_options(sensor, input_args)

    encoded = [
        index
        for index, (camera, _) in enumerate(outputs)
        if effective_mode(camera, info) is not StreamMode.COPY
    ]
    if encoded:
        # The simulation belongs to the sensor: apply it once, before the split.
        # A stutter refills at the source rate; each stream then sets its own.
        shared = simulation_filters(sensor.model_copy(update={"video": VideoSettings()}), info)
        own = {
            index: [
                *_stream_filters(outputs[index][0]),
                *effect_filters(effects.get(index, ()), index, _height(outputs[index][0], info)),
            ]
            for index in encoded
        }
        if len(encoded) == 1:
            (index,) = encoded
            chains = ["[0:v]" + ",".join([*shared, *own[index]] or ["null"]) + f"[v{index}]"]
        else:
            labels = "".join(f"[s{index}]" for index in encoded)
            chains = ["[0:v]" + ",".join([*shared, f"split={len(encoded)}"]) + labels]
            chains += [
                f"[s{index}]" + ",".join(own[index] or ["null"]) + f"[v{index}]"
                for index in encoded
            ]
        cmd += ["-filter_complex", ";".join(chains)]

    for index, (camera, url) in enumerate(outputs):
        cmd += _seek_options(camera)
        if index in encoded:
            cmd += ["-map", f"[v{index}]", *_encoder_options(camera)]
        else:
            cmd += ["-map", "0:v:0", "-c:v", "copy"]
        if camera.audio:
            cmd += ["-map", "0:a:0?"]
        cmd += _audio_options(camera)
        cmd += _output_options(camera, url, as_stored=index in as_stored)
    return cmd


def _input_options(camera: CameraSpec, input_args: Sequence[str] | None = None) -> list[str]:
    """Options that open the source; they must precede ``-i``."""
    if input_args is not None:
        return list(input_args)
    if camera.is_device:
        raise ValueError("a device source is opened with the input options of its backend")
    cmd: list[str] = []
    if camera.is_live:
        cmd += live_input_options(camera.source, camera.source_timeout)
    elif camera.loop:
        cmd += ["-stream_loop", "-1"]
    if not camera.is_live and camera.realtime:
        cmd += ["-re"]
        if camera.start_offset:
            # The seek below is an *output* option, so ffmpeg has to read and
            # discard the skipped head. Burst through it instead of letting -re
            # pace it in real time, which would delay the stream by start_offset.
            cmd += ["-readrate_initial_burst", _format_seconds(camera.start_offset + 1)]
    if not camera.is_live:
        cmd += ["-fflags", "+genpts"]
    return [*cmd, "-i", str(camera.source)]


def _seek_options(camera: CameraSpec) -> list[str]:
    # Seeking on the output rather than the input. An input -ss combined with
    # -stream_loop restarts timestamps at the seek point on every loop, which
    # makes DTS run backwards and floods the log with "Non-monotonic DTS".
    # Seeking on the output skips the head exactly once, so later loops replay
    # the whole file and the feed simply stays phase-shifted from its peers.
    return ["-ss", _format_seconds(camera.start_offset)] if camera.start_offset else []


def _encoder_options(camera: CameraSpec) -> list[str]:
    encoder = encoders.resolve(camera.video, on_clock=camera.sync_group is not None)
    cmd = encoders.encoder_args(
        encoder,
        preset=camera.video.preset,
        bitrate=_effective_bitrate(camera),
        gop=_effective_gop(camera),
    )
    return [*cmd, "-pix_fmt", "yuv420p"]


def _audio_options(camera: CameraSpec) -> list[str]:
    return ["-c:a", "aac", "-b:a", "128k", "-ar", "44100"] if camera.audio else ["-an"]


def _output_options(camera: CameraSpec, target_url: str, *, as_stored: bool) -> list[str]:
    # avfoundation gives no frame rate, so ffmpeg guesses one far too high,
    # and the constant rate it uses for RTSP stamps every frame almost alike
    # (#149). A device's frames keep the times they were captured at, and those
    # of a stream that passes its source through outside a run keep theirs.
    timing = ["-fps_mode", "passthrough"] if camera.is_device or as_stored else []
    return [*timing, "-f", "rtsp", "-rtsp_transport", camera.transport.value, target_url]


def _stream_filters(camera: CameraSpec) -> list[str]:
    """One stream's own scale and rate, applied after the sensor's simulation."""
    filters: list[str] = []
    size = camera.video.scale_size()
    if size is not None:
        filters.append(f"scale={size[0]}:{size[1]}")
    # A frozen sensor holds one frame per second; a stream rate would undo it.
    if camera.video.fps is not None and camera.simulation.mode is not SimulationMode.FROZEN:
        filters.append(f"fps={_format_number(camera.video.fps)}")
    return filters


def _height(camera: CameraSpec, info: MediaInfo | None) -> int | None:
    size = camera.video.scale_size()
    return size[1] if size is not None else info.height if info is not None else None


def _build_filters(camera: CameraSpec, info: MediaInfo | None = None) -> list[str]:
    filters: list[str] = []
    size = camera.video.scale_size()
    if size is not None:
        filters.append(f"scale={size[0]}:{size[1]}")
    if camera.video.fps is not None:
        filters.append(f"fps={_format_number(camera.video.fps)}")
    return [*filters, *simulation_filters(camera, info)]


def _effective_bitrate(camera: CameraSpec) -> str | None:
    """Explicit bitrate wins; a simulation only fills in a sane default."""
    if camera.video.bitrate:
        return camera.video.bitrate
    if camera.simulation.mode is SimulationMode.DEGRADED:
        return DEGRADED_BITRATE
    if camera.simulation.mode is SimulationMode.NOISE:
        return NOISE_BITRATE
    return None


def _effective_gop(camera: CameraSpec) -> int | None:
    if camera.video.gop:
        return camera.video.gop
    if camera.simulation.mode is SimulationMode.FROZEN:
        # At 1 fps the encoder's default GOP would put minutes between
        # keyframes, so a reader would stare at nothing before its first
        # picture. A static frame costs almost nothing to send as a keyframe.
        return FREEZE_FPS
    if camera.simulation.mode is SimulationMode.DEGRADED:
        return DEGRADED_GOP
    return None


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _format_seconds(value: float) -> str:
    return _format_number(value)
