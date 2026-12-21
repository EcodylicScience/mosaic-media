"""Extract one frame of a video, or of a still image, as an image file.

`extract_first_frame` writes the first frame at full resolution. This is a
different artifact from the downscaled tile poster the upload client writes to
`<staging_dir>/<file_id>.poster.jpg`. Neither replaces the other.
`extract_frame` writes the frame at a given time, scaled to a given width.
"""

import math
from pathlib import Path

from ..ffmpeg import require_output, run_to_completion
from ..probe.errors import MediaProbeError

EXTRACT_TIMEOUT_SECONDS = 60


def _write_one_frame(
    source: Path,
    destination: Path,
    *,
    before_input: list[str],
    after_input: list[str],
    action: str,
    timeout: float,
) -> None:
    """Write one frame of `source` to `destination`, whose suffix picks the format.

    A file already at `destination` is removed first. ffmpeg exits 0 and leaves
    it in place when the requested time lies past the end of the source.
    """
    destination.unlink(missing_ok=True)
    command = [
        "ffmpeg",
        "-v",
        "error",
        *before_input,
        "-i",
        str(source.absolute()),
        *after_input,
        "-frames:v",
        "1",
        "-y",
        str(destination.absolute()),
    ]
    _ = run_to_completion(
        command, timeout=timeout, action=action, error_type=MediaProbeError
    )
    require_output(destination, binary=command[0], error_type=MediaProbeError)


def extract_first_frame(source: Path, destination: Path) -> None:
    _write_one_frame(
        source,
        destination,
        before_input=[],
        after_input=[],
        action=f"extracting the first frame from {source}",
        timeout=EXTRACT_TIMEOUT_SECONDS,
    )


def extract_frame(
    source: Path,
    destination: Path,
    *,
    at_seconds: float,
    width: int,
    timeout: float,
) -> None:
    """Write the frame at `at_seconds`, `width` pixels wide, to `destination`.

    The suffix of `destination` picks the image format. The height follows from
    the stored pixel aspect of the source. A still image is a source at time 0.
    Raises `ValueError` for a negative or non-finite `at_seconds` or a `width`
    below 1.
    """
    if not math.isfinite(at_seconds) or at_seconds < 0:
        message = f"at_seconds must be finite and not negative, got {at_seconds}"
        raise ValueError(message)
    if width < 1:
        message = f"width must be at least 1, got {width}"
        raise ValueError(message)
    _write_one_frame(
        source,
        destination,
        before_input=["-ss", f"{at_seconds:.6f}"],
        after_input=["-vf", f"scale={width}:-1"],
        action=f"extracting the frame at {at_seconds:g}s from {source}",
        timeout=timeout,
    )
