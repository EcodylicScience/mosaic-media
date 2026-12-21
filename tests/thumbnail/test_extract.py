import math
from pathlib import Path

import pytest

from mosaic_media.probe.errors import MediaProbeError
from mosaic_media.thumbnail import extract_first_frame, extract_frame
from tests.helpers.media_fixtures import build


@pytest.mark.parametrize("clip", ["cfr_mp4", "vp8_webm", "mjpeg_avi"])
def test_extract_writes_a_non_empty_jpeg(
    clip: str, clips: dict[str, Path], tmp_path: Path
) -> None:
    destination = tmp_path / "thumb.jpg"
    extract_first_frame(clips[clip], destination)
    assert destination.exists()
    assert destination.read_bytes()[:3] == b"\xff\xd8\xff"
    assert destination.stat().st_size > 0


def test_a_source_with_no_video_stream_raises(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(MediaProbeError):
        extract_first_frame(clips["no_video"], tmp_path / "thumb.jpg")


def test_a_missing_source_raises(tmp_path: Path) -> None:
    with pytest.raises(MediaProbeError):
        extract_first_frame(tmp_path / "absent.mp4", tmp_path / "thumb.jpg")


def test_a_missing_destination_directory_raises(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(MediaProbeError):
        extract_first_frame(clips["cfr_mp4"], tmp_path / "absent" / "thumb.jpg")


def test_an_existing_destination_is_overwritten(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    destination = tmp_path / "thumb.jpg"
    _ = destination.write_bytes(b"stale contents")
    extract_first_frame(clips["cfr_mp4"], destination)
    assert destination.read_bytes()[:3] == b"\xff\xd8\xff"


RED_THEN_BLUE_SOURCE = [
    "-f",
    "lavfi",
    "-i",
    "color=c=red:s=64x48:r=10:d=0.5",
    "-f",
    "lavfi",
    "-i",
    "color=c=blue:s=64x48:r=10:d=1.5",
]


@pytest.fixture(scope="module")
def red_then_blue_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build(
        tmp_path_factory.mktemp("red_then_blue") / "red_then_blue.webm",
        "-filter_complex",
        "[0][1]concat=n=2",
        "-c:v",
        "libvpx",
        "-pix_fmt",
        "yuv420p",
        source=RED_THEN_BLUE_SOURCE,
    )


def _read_ppm(path: Path) -> tuple[int, int, tuple[int, int, int]]:
    """Return the width, height and center pixel of a binary PPM."""
    data = path.read_bytes()
    magic, size, maximum, body = data.split(b"\n", 3)
    assert magic == b"P6"
    assert maximum == b"255"
    width, height = (int(part) for part in size.split())
    offset = ((height // 2) * width + width // 2) * 3
    return width, height, (body[offset], body[offset + 1], body[offset + 2])


def test_a_frame_inside_the_clip_has_the_color_of_its_time(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    early = tmp_path / "early.ppm"
    late = tmp_path / "late.ppm"
    extract_frame(red_then_blue_clip, early, at_seconds=0.2, width=64, timeout=60)
    extract_frame(red_then_blue_clip, late, at_seconds=0.7, width=64, timeout=60)
    _, _, (early_red, _, early_blue) = _read_ppm(early)
    _, _, (late_red, _, late_blue) = _read_ppm(late)
    assert early_red > 200
    assert early_blue < 60
    assert late_blue > 200
    assert late_red < 60


def test_the_width_scales_and_the_height_keeps_the_aspect_ratio(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "scaled.ppm"
    extract_frame(red_then_blue_clip, destination, at_seconds=0.0, width=32, timeout=60)
    width, height, _ = _read_ppm(destination)
    assert (width, height) == (32, 24)


def test_a_still_image_is_a_source_at_time_zero(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    still = tmp_path / "still.png"
    extract_first_frame(red_then_blue_clip, still)
    destination = tmp_path / "from_still.ppm"
    extract_frame(still, destination, at_seconds=0.0, width=32, timeout=60)
    width, height, (red, _, blue) = _read_ppm(destination)
    assert (width, height) == (32, 24)
    assert red > 200
    assert blue < 60


def test_a_timeout_raises_the_module_error(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    with pytest.raises(MediaProbeError, match="timed out"):
        extract_frame(
            red_then_blue_clip,
            tmp_path / "late.ppm",
            at_seconds=0.5,
            width=64,
            timeout=0.001,
        )


def test_a_time_past_the_end_of_the_clip_raises(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "past.ppm"
    with pytest.raises(MediaProbeError):
        extract_frame(
            red_then_blue_clip, destination, at_seconds=100.0, width=64, timeout=60
        )
    assert not destination.exists()


def test_a_time_past_the_end_removes_an_existing_destination(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "past.ppm"
    _ = destination.write_bytes(b"stale contents")
    with pytest.raises(MediaProbeError):
        extract_frame(
            red_then_blue_clip, destination, at_seconds=100.0, width=64, timeout=60
        )
    assert not destination.exists()


def test_a_time_below_one_hundred_thousandth_of_a_second_is_accepted(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "tiny.ppm"
    extract_frame(
        red_then_blue_clip, destination, at_seconds=1e-5, width=64, timeout=60
    )
    _, _, (red, _, _) = _read_ppm(destination)
    assert red > 200


@pytest.mark.parametrize(
    ("at_seconds", "width"),
    [(-1.0, 64), (math.nan, 64), (math.inf, 64), (1.0, 0), (1.0, -5)],
)
def test_an_invalid_time_or_width_raises_without_running(
    at_seconds: float, width: int, tmp_path: Path
) -> None:
    destination = tmp_path / "unwritten.ppm"
    with pytest.raises(ValueError, match="at_seconds|width"):
        extract_frame(
            tmp_path / "absent.mp4",
            destination,
            at_seconds=at_seconds,
            width=width,
            timeout=60,
        )


def test_a_width_of_one_writes_a_frame_one_pixel_wide(
    red_then_blue_clip: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "narrow.ppm"
    extract_frame(red_then_blue_clip, destination, at_seconds=0.0, width=1, timeout=60)
    width, _, _ = _read_ppm(destination)
    assert width == 1
