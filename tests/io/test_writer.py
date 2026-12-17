import gc
import warnings
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

import av.error
import numpy
import pytest
from av.codec import CodecContext
from av.codec.codec import UnknownCodecError
from av.video.codeccontext import VideoCodecContext

from mosaic_media.io import writer as writer_module
from mosaic_media.io.reader import VideoReader
from mosaic_media.io.writer import (
    DEFAULT_AV1_CRF,
    DEFAULT_AV1_PRESET,
    FFmpegVideoWriter,
    nvenc_encoder_usable,
)
from mosaic_media.probe.errors import MediaProbeError
from mosaic_media.probe.probe import probe_media


def test_writer_encodes_av1(tmp_path: Path) -> None:
    # AV1 through libsvtav1, never H.264 through libx264: libx264 is
    # GPL-2.0-or-later and PyAV links FFmpeg in-process, so naming it here links
    # GPL code into every consumer of this package.
    output = tmp_path / "encoded.mp4"
    frame = numpy.zeros((48, 64, 3), dtype=numpy.uint8)
    with FFmpegVideoWriter(output, 64, 48, fps=30.0) as writer:
        for _ in range(12):
            writer.write(frame)
    facts = probe_media(output)
    assert facts.codec_name == "av1"
    assert facts.pixel_format == "yuv420p"


def _encode_noise(
    output: Path,
    *,
    av1_crf: int = DEFAULT_AV1_CRF,
    av1_preset: int = DEFAULT_AV1_PRESET,
) -> bytes:
    """Encode the same noise frames on every call and return the file's bytes."""
    generator = numpy.random.default_rng(0)
    frame = generator.integers(0, 256, (48, 64, 3), dtype=numpy.uint8)
    with FFmpegVideoWriter(
        output, 64, 48, av1_crf=av1_crf, av1_preset=av1_preset
    ) as writer:
        for _ in range(12):
            writer.write(frame)
    return output.read_bytes()


def test_writer_quality_setting_reaches_the_encoder(tmp_path: Path) -> None:
    # Noise is what the rate setting cannot hide: a coarser rate has to show as a
    # much smaller file, and an ignored one leaves the two files equal.
    fine = _encode_noise(tmp_path / "fine.mp4", av1_crf=10)
    coarse = _encode_noise(tmp_path / "coarse.mp4", av1_crf=60)
    assert len(coarse) < len(fine) / 2


def test_writer_preset_reaches_the_encoder(tmp_path: Path) -> None:
    # The encoder is deterministic here, so only the preset can tell these apart.
    slow = _encode_noise(tmp_path / "slow.mp4", av1_preset=4)
    fast = _encode_noise(tmp_path / "fast.mp4", av1_preset=12)
    assert slow != fast


def test_writer_roundtrip_counts_and_dimensions(
    tmp_path: Path, corpus_gop12: Path
) -> None:
    with VideoReader(corpus_gop12) as reader:
        frames = [frame for _index, frame in reader]
    height, width = frames[0].shape[0], frames[0].shape[1]
    output = tmp_path / "out.mp4"
    with FFmpegVideoWriter(output, width, height, fps=30.0) as writer:
        for frame in frames:
            writer.write(frame)
        written = writer.frames_written
    assert written == len(frames)
    assert output.exists()
    with VideoReader(output) as reader:
        reread = [frame for _index, frame in reader]
    assert len(reread) == len(frames)
    assert reread[0].shape == frames[0].shape


def test_writer_roundtrip_content_is_close(tmp_path: Path, corpus_gop12: Path) -> None:
    with VideoReader(corpus_gop12) as reader:
        frames = [frame for _index, frame in reader]
    height, width = frames[0].shape[0], frames[0].shape[1]
    output = tmp_path / "out.mp4"
    with FFmpegVideoWriter(output, width, height, fps=30.0) as writer:
        for frame in frames:
            writer.write(frame)
    with VideoReader(output) as reader:
        reread = [frame for _index, frame in reader]
    # The encode is lossy, so compare content approximately.
    differences = [
        float(numpy.abs(a.astype(numpy.int16) - b.astype(numpy.int16)).mean())
        for a, b in zip(frames, reread)
    ]
    assert max(differences) < 15.0


def test_writer_properties(tmp_path: Path) -> None:
    output = tmp_path / "props.mp4"
    writer = FFmpegVideoWriter(output, 320, 240, fps=25.0)
    try:
        assert writer.output_path == output.expanduser().resolve()
        assert writer.width == 320
        assert writer.height == 240
        assert writer.fps == 25.0
        assert writer.frames_written == 0
    finally:
        writer.close()


def test_write_rejects_wrong_shape(tmp_path: Path) -> None:
    output = tmp_path / "shape.mp4"
    with FFmpegVideoWriter(output, 320, 240, fps=30.0) as writer:
        wrong = numpy.zeros((240, 321, 3), dtype=numpy.uint8)
        with pytest.raises(MediaProbeError):
            writer.write(wrong)
        assert writer.frames_written == 0


def test_write_rejects_wrong_dtype(tmp_path: Path) -> None:
    output = tmp_path / "dtype.mp4"
    with FFmpegVideoWriter(output, 320, 240, fps=30.0) as writer:
        wrong = numpy.zeros((240, 320, 3), dtype=numpy.float32)
        with pytest.raises(MediaProbeError):
            writer.write(wrong)
        assert writer.frames_written == 0


def test_hardware_encode_falls_back_when_device_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With permission granted but the device unusable, the writer must fall back
    # to the software encoder rather than select an NVENC encoder that fails at
    # startup.
    monkeypatch.setattr("mosaic_media.io.writer.nvenc_encoder_usable", lambda: False)
    output = tmp_path / "fallback.mp4"
    with FFmpegVideoWriter(output, 320, 240, fps=30.0, hwaccel=True) as writer:
        assert writer.encoder_name == "libsvtav1"


def _av1_nvenc_opens_at(size: int) -> bool:
    """Whether this process's FFmpeg opens an av1_nvenc context at size x size,
    asked without going through the writer's probe."""
    try:
        context = CodecContext.create("av1_nvenc", "w")
        assert isinstance(context, VideoCodecContext)
        context.width = size
        context.height = size
        context.pix_fmt = "yuv420p"
        context.time_base = Fraction(1, 30)
        context.open()
    except (av.error.FFmpegError, UnknownCodecError):
        return False
    return True


def test_nvenc_probe_opens_the_encoder_at_a_size_nvenc_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NVENC's minimum encode size is largest for AV1 and a 16x16 context is
    # refused on every GPU, so a probe that small answers False on a machine
    # that encodes AV1. Pinned without a device: the probe must ask for the
    # size the hwaccel probe uses.
    opened: list[tuple[int, int]] = []

    class RecordingContext:
        width: int = 0
        height: int = 0
        pix_fmt: str = ""
        time_base: Fraction = Fraction(0)

        def open(self) -> None:
            opened.append((self.width, self.height))

    monkeypatch.setattr(
        CodecContext, "create", lambda *_args, **_kwargs: RecordingContext()
    )
    monkeypatch.setattr(writer_module, "_nvenc_usable_cache", None)
    monkeypatch.setattr(writer_module, "VideoCodecContext", RecordingContext)
    assert nvenc_encoder_usable()
    assert opened == [(256, 256)]


def test_nvenc_probe_is_false_where_the_wheel_has_no_such_encoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A wheel built without NVENC (macOS) does not know the encoder name at all,
    # and says so with a ValueError rather than an FFmpegError.
    def unknown(*_args: object, **_kwargs: object) -> CodecContext:
        raise UnknownCodecError("av1_nvenc")

    monkeypatch.setattr(CodecContext, "create", unknown)
    monkeypatch.setattr(writer_module, "_nvenc_usable_cache", None)
    assert not nvenc_encoder_usable()


def test_nvenc_probe_answers_what_the_device_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real probe against the real encoder, so the answer is not stubbed. On a
    # machine with an AV1-capable device it must be True and on one without it
    # must be False; the 256x256 open here is the independent ground truth.
    monkeypatch.setattr(writer_module, "_nvenc_usable_cache", None)
    assert nvenc_encoder_usable() == _av1_nvenc_opens_at(256)


def test_hardware_writer_uses_av1_nvenc_where_a_device_encodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _av1_nvenc_opens_at(256):
        pytest.skip("no AV1-capable NVENC device in this process")
    monkeypatch.setattr(writer_module, "_nvenc_usable_cache", None)
    output = tmp_path / "nvenc.mp4"
    frame = numpy.zeros((256, 256, 3), dtype=numpy.uint8)
    with FFmpegVideoWriter(output, 256, 256, fps=30.0, hwaccel=True) as writer:
        assert writer.encoder_name == "av1_nvenc"
        for _ in range(12):
            writer.write(frame)
    assert probe_media(output).codec_name == "av1"
    with VideoReader(output) as reader:
        assert len([frame for _index, frame in reader]) == 12


def _flat_frame() -> numpy.ndarray:
    frame = numpy.empty((256, 256, 3), dtype=numpy.uint8)
    frame[...] = (60, 120, 200)
    return frame


def _textured_frame() -> numpy.ndarray:
    # Smooth, non-gray gradients with a little noise: the channels sit at
    # different levels and no region is flat, so the chroma planes carry content.
    rows, columns = numpy.mgrid[0:256, 0:256].astype(numpy.float64)
    blue = 40 + 120 * columns / 256
    green = 90 + 100 * rows / 256
    red = 150 + 60 * numpy.sin(columns / 9) * numpy.cos(rows / 7)
    noise = numpy.random.default_rng(0).normal(0, 2, (256, 256, 3))
    frame = numpy.stack([blue, green, red], axis=-1) + noise
    return numpy.clip(frame, 0, 255).astype(numpy.uint8)


@pytest.mark.parametrize("make_frame", [_flat_frame, _textured_frame])
@pytest.mark.parametrize("hardware", [False, True])
def test_written_frames_read_back_without_a_color_bias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_frame: Callable[[], numpy.ndarray],
    hardware: bool,
) -> None:
    # swscale's default bgr24 -> yuv420p flags round with a bias that darkens
    # every frame, most in blue (a flat (60, 120, 200) frame read back 3 levels
    # low in blue). The reference is the source frame at a near-lossless rate,
    # so what remains is the conversion plus the 8-bit yuv420p floor of about
    # one level.
    if hardware:
        if not _av1_nvenc_opens_at(256):
            pytest.skip("no AV1-capable NVENC device in this process")
        monkeypatch.setattr(writer_module, "_nvenc_usable_cache", None)
    source = make_frame()
    output = tmp_path / "bias.mp4"
    with FFmpegVideoWriter(
        output, 256, 256, fps=30.0, hwaccel=hardware, av1_crf=1
    ) as writer:
        assert writer.encoder_name == ("av1_nvenc" if hardware else "libsvtav1")
        for _ in range(4):
            writer.write(source)
    with VideoReader(output) as reader:
        reread = [frame for _index, frame in reader]
    assert len(reread) == 4
    signed_error = numpy.mean(
        [frame.astype(numpy.float64) - source for frame in reread], axis=(0, 1, 2)
    )
    assert numpy.abs(signed_error).max() <= 1.5, signed_error


@pytest.mark.parametrize("fps", [0.0, -30.0, float("nan"), float("inf"), 1e-9])
def test_writer_refuses_a_frame_rate_that_is_not_positive_and_finite(
    tmp_path: Path, fps: float
) -> None:
    # A zero or negative rate wrote a file with meaningless timestamps (zero) or
    # failed after the output file was created (negative); refusing happens
    # before anything is created.
    output = tmp_path / "rate.mp4"
    with pytest.raises(MediaProbeError, match="frame rate"):
        _ = FFmpegVideoWriter(output, 64, 48, fps=fps)
    assert not output.exists()


def test_writer_surfaces_ffmpeg_startup_failure(tmp_path: Path) -> None:
    # An output extension av cannot map to a muxer makes av.open raise at
    # construction ("Unable to find a suitable output format"), before any frame
    # is encoded. That must surface as a MediaProbeError, never a silently
    # incremented frame count.
    output = tmp_path / "out.unknownext"
    frame = numpy.zeros((240, 320, 3), dtype=numpy.uint8)
    with pytest.raises(MediaProbeError):
        writer = FFmpegVideoWriter(output, 320, 240, fps=30.0)
        try:
            for _ in range(5):
                writer.write(frame)
        finally:
            writer.close()


def test_deprecated_x264_preset_still_encodes_and_warns(tmp_path: Path) -> None:
    # The shape a mosaic visualization caller uses: hwaccel plus a named x264
    # preset. The name is not an SVT-AV1 value, so it must be translated rather
    # than forwarded -- and the failure it would otherwise cause surfaces at the
    # first write(), not at construction, which is past every caller's guard.
    output = tmp_path / "legacy_preset.mp4"
    frame = numpy.zeros((48, 64, 3), dtype=numpy.uint8)
    with pytest.warns(DeprecationWarning):
        writer = FFmpegVideoWriter(output, 64, 48, fps=30.0, preset="fast")
    with writer:
        for _ in range(12):
            writer.write(frame)
    assert probe_media(output).codec_name == "av1"


def test_deprecated_x264_crf_maps_onto_the_av1_scale(tmp_path: Path) -> None:
    # The shape a mosaic pose-inference caller uses: crf only, no preset. 23 is
    # a middling x264 rate and a near-lossless AV1 one, so forwarding the number
    # unchanged would silently inflate every output.
    output = tmp_path / "legacy_crf.mp4"
    with pytest.warns(DeprecationWarning):
        writer = FFmpegVideoWriter(output, 64, 48, fps=30.0, crf=23)
    with writer:
        assert writer.av1_crf == DEFAULT_AV1_CRF
        assert writer.av1_preset == DEFAULT_AV1_PRESET


def test_x264_and_av1_quality_arguments_conflict(tmp_path: Path) -> None:
    # -W error turns __del__'s cleanup into a failure rather than an ignored
    # exception: a constructor that raises before _closed exists leaves
    # close() reaching for an attribute that was never set, which surfaces only
    # as an unraisable warning and is easy to walk past.
    output = tmp_path / "conflict.mp4"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(MediaProbeError):
            _ = FFmpegVideoWriter(output, 64, 48, fps=30.0, crf=23, av1_crf=40)
        _ = gc.collect()
