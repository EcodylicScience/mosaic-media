# Dropped frames lower the fitted frame rate

## Problem

`measure_timing` fits the rate as `fps = (frame_count - 1) / span`, dividing
the timestamp span by the interval count. An interval spanning several grid
periods counts as one, and the missing periods reduce the rate.

Measured on two chunks from one recording system, both written on `time_base`
1/15360 with every packet 512 ticks apart, a period of 1/30. One is unbroken.
The other has a single 2048-tick interval at its last position, three missing
frames:

| Chunk | Packets | `fps` |
| --- | --- | --- |
| unbroken | 1745 | 30.00000017201835 |
| one 4-period gap | 1742 | 29.94839466713529 |

`uniform_properties` then refuses the pair:

```
property mismatch across sequence: fps 30.00000017201835 vs 29.94839466713529
```

The drift is 3.0 frames over the shorter chunk, against the 0.5 budget in
`_MAX_FRAME_DRIFT`. Two chunks of one rate cannot form a sequence.

`_reencode_argv` also writes the fitted rate into the analysis transcode, as
`-r {fps_value:.6f} -fps_mode cfr`. Measured through ffmpeg's null muxer:

| Output rate | Frames | Result |
| --- | --- | --- |
| `-r 29.948395` | 1742 | dup=1 drop=1 |
| `-r 30` | 1745 | dup=3 drop=0 |

At the fitted rate the dropped frame appears by the `frame=1352` progress line,
away from the gap. That repair discards a frame from an unbroken part of the
file and shifts every timestamp after it. At the grid period every frame is
preserved at its slot, and duplication fills the three missing frames at
the gap. The error grows with duration: 0.17% over 58 seconds costs one frame,
and the six-minute chunk from the same system would cost about eighteen.

### A misnegotiated chunk probes clean

A third chunk from that system declares 31 fps in its container and 31 in its
H.264 sequence parameter set (`time_scale` 62, `num_units_in_tick` 1), against
30 in both places for the other two. Its timestamps are a uniform 1/31 grid, so
it probes `constant_frame_rate: true` with an empty `analysis_reasons`, and
`_select_operation` returns None for it. The rate is wrong by 3.3%, and a
single-file probe cannot detect it, because the file is internally consistent.
Only a comparison across the sequence shows it.

Repairing it means writing a 30 fps grid over the existing packets, a copy
remux. `_copy_remux_argv` already writes timestamps from a rate, as
`setts=ts=N/{timestamp_fps:.6f}/TB`, but `build_command` supplies that value
only through `timestamp_fps = facts.declared_fps if facts.timing_source == "absent"
else 0.0`. A chunk with presentation timestamps does not qualify. That gate is
correct as written, because from inside one file a declared rate may be the
header error the remux exists to correct. The rate that authorizes the repair
is a property of the sequence, and `canonical_fps` computes it one level above
this package's per-file decision.

## Scope

Affected: `fps` and `duration` from `measure_timing`; `uniform_properties` and
`canonical_fps`, which read them; the `-r` in `_reencode_argv`; the timestamp
gate in `build_command`; `derive`, once the disagreement becomes a verdict
reason.

Unaffected: `video_uuid` and `content_digest`, neither of which hashes a rate.
`frame_count`, `max_timestamp_gap_frame_periods` and the drift measurement
already describe the gap.

Bounded fix, in two parts. Count grid slots: take a period from the deltas,
convert each interval to `round(delta / period)` slots, and fit `fps =
total_slots / span`. Measured against the three chunks, that returns
30.00000017201835 for both 30 fps chunks and 31.00000004325984 for the 31 fps
one, with the gapped chunk's drift at 3.0, which keeps it non-constant and
still requiring the analysis transcode. On a file without gaps the formula
reduces to today's. Then inject the expected rate: `derive` and `build_command`
take an optional rate from the caller, a disagreement emits a verdict reason on
both sets, and that reason selects `REMUX_TIMEBASE`, writing `setts` and an
`h264_metadata` tick rate so that the container and the bitstream agree.

Open design question for the spec. Slot fitting breaks the identity
`measure_timing` documents, that `frame_count / duration` reproduces `fps`. A
gapped chunk has 1742 frames and 1745 slots. `canonical_fps` computes
`total_frames / total_duration`, and `MultiVideoReader` lays out its global
frame space by frame count. Each gap compresses the concatenated timeline by
its width. Settle whether the slot count becomes a fact that the frame
space maps through, or whether the divergence is documented and both readers
keep counting frames.

## Why deferred

The open design question in Scope needs a spec, and the expected rate reaches
`derive` and `build_command` from a consumer one level up (mosaic's sequence
layer and mosaic-api), so the change spans repositories.

It does not wait on exact timestamps.
`probe-scan-rounds-timestamps-to-six-decimals.md` closed without a fix, so the
probe keeps its six-decimal times. Slot counting tolerates that rounding,
because `round(delta / period)` absorbs a 1e-5 relative error. The rate must
then come from `total_slots / span` rather than from a median delta: a median
over rounded deltas reads 30.00030000299978 for a file of period 1/30, because
rounding makes consecutive deltas alternate between 0.033333 and 0.033334.

## Precedents

Checked in each tool's source or specification on 2026-12-16.

| Tool | How it gets a rate | Effect of a dropped frame |
| --- | --- | --- |
| FFmpeg `avg_frame_rate` | frame count over summed packet durations, snapped to a standard rate within 1% | lowers the rate, as `measure_timing` does today |
| FFmpeg `r_frame_rate` (`ff_rfps_add_frame`, `ff_rfps_calculate`) | for each candidate in a fixed list of standard rates, the variance of every timestamp's phase residual against that rate's lattice; the smallest variance below 0.01 wins | none: the frames that remain still sit on the lattice. The header calls the value "just a guess", and the fit runs only for codecs whose time base is unreliable |
| FFmpeg `-fps_mode cfr` (`video_sync_process`) | the output rate is given | each frame goes to its nearest output slot, and a gap wider than 1.1 slots is filled by duplication |
| pyxdf `_jitter_removal` | least squares of timestamp on sample index per segment; `effective_srate` pooled as the sum of `n - 1` over the sum of segment durations | a segment breaks only where a gap exceeds both 1 s and 500 nominal periods, so a dropped frame lowers the rate as it does here. A stream marked `can_drop_samples` (video) skips the fit, because linear dejittering "compresses dropped-frame intervals" |
| NWB and nwbinspector | `rate` and `starting_time` only when every interval is equal to nine decimals, otherwise per-sample `timestamps` | one dropped frame keeps the timestamps. No check detects dropped frames |
| mkvmerge external timestamp files | v1: an `assume` rate and per-range rates; v2 and v4: one time per frame; v3: durations and a `gap` keyword | the gap is stated as time, and the frame index stays dense |
| loopbio imgstore | `frame_number` from the camera, `frame_time`, and a dense `frame_index` from 0 | the camera counter shows the gap beside the dense index |

What they show for this issue:

- The estimators that survive a dropped frame fit a lattice (`r_frame_rate`)
  or place frames in their nearest slot (`-fps_mode cfr`). The proposed
  `round(delta / period)` count is the second idea applied to measurement.
  The lattice-phase fit is the alternative to weigh in the spec: it absorbs
  jitter as well as gaps, but chooses from a fixed list of rates, and the
  misnegotiated chunk above is at 31 fps.
- Every rate computed as a frame count over a duration (`avg_frame_rate`,
  pyxdf's `effective_srate`) shares this defect. pyxdf excludes video from its
  correction for this reason.
- On the frame-space question, every format that records gaps (NWB
  `starting_frame`, mkvmerge timestamp files, imgstore `frame_index`) keeps a
  dense frame index and carries the gap as time or as a separate counter. None
  renumbers frames by slot. That favors keeping frame counts in
  `MultiVideoReader` and recording the slot count as a separate fact.

Sources:

- FFmpeg `avformat.h` (`r_frame_rate`, `avg_frame_rate`): https://github.com/FFmpeg/FFmpeg/blob/2a475454f8a995d0ce2aee733c09ddc711376c5c/libavformat/avformat.h#L896-L904
- FFmpeg `demux.c` (`get_std_framerate`, `ff_rfps_add_frame`, `ff_rfps_calculate`): https://github.com/FFmpeg/FFmpeg/blob/2a475454f8a995d0ce2aee733c09ddc711376c5c/libavformat/demux.c#L2511-L2684 and the `avg_frame_rate` estimate at https://github.com/FFmpeg/FFmpeg/blob/2a475454f8a995d0ce2aee733c09ddc711376c5c/libavformat/demux.c#L3261-L3302
- FFmpeg `ffmpeg_filter.c` (`video_sync_process`): https://github.com/FFmpeg/FFmpeg/blob/2a475454f8a995d0ce2aee733c09ddc711376c5c/fftools/ffmpeg_filter.c#L2719-L2839
- pyxdf `_detect_breaks` and `_jitter_removal`: https://github.com/xdf-modules/pyxdf/blob/243bae8db706f8a8898b8facf112e1b197345ad6/src/pyxdf/pyxdf.py#L861-L964
- nwbinspector `check_regular_timestamps`: https://github.com/NeurodataWithoutBorders/nwbinspector/blob/e6c09cc5bcd8948216b706f7a1c1c4c7667cf9e9/src/nwbinspector/checks/_time_series.py#L14-L39
- NWB `ImageSeries` `starting_frame`: https://github.com/NeurodataWithoutBorders/nwb-schema/blob/3ada52e0152847c937e168fd9565d95b37582112/core/nwb.image.yaml#L88-L102
- mkvmerge external timestamp files: https://mkvtoolnix.download/doc/mkvmerge.html#mkvmerge.external_timestamp_files
- imgstore frame axes: https://github.com/loopbio/imgstore/blob/e4b688548e50a5a6cff350c0bea301a510f0ea34/README.md#L46-L53

## What would close it

- `measure_timing` reports 30.0 for a fixture with one multi-period gap on an
  otherwise uniform 1/30 grid, equal to the rate it reports for the ungapped
  fixture, and reports that fixture non-constant.
- `uniform_properties` admits the pair.
- The analysis transcode of the gapped fixture runs at the grid period,
  verified by dup and drop counts: every source frame preserved, duplication
  only at the gap.
- `derive` and `build_command` accept an optional expected rate. A
  disagreement emits a reason on both reason sets and selects a copy remux
  that rewrites the timestamps and the H.264 tick rate.
- A fixture given an injected rate below its measured one produces that
  command, and the acceptance re-probe of the output reports the injected
  rate.
- The spec settles the frame-space question above, and `measure_timing`'s
  docstring states whichever relation then applies.
