# DESIGN — `srtune`

## Architecture

A single Python module (`srtune.py`) plus a test suite (`test_srtune.py`).
Four layers, top-down:

```
+--------------------+    argparse subcommands, I/O,
|   CLI (main)       |    encoding detection, dry-run output
+--------------------+
| Transformations    |    shift / linear / fps — pure functions on
|                    |    a list of Cue objects
+--------------------+
| Time arithmetic    |    Timestamp model (milliseconds-based int),
|                    |    parser for HH:MM:SS,mmm and shorthand
+--------------------+
| SRT parser/writer  |    Lenient block-based parser, preserves text
|                    |    payload byte-for-byte
+--------------------+
```

Pure functions everywhere; no global state. The CLI is the only layer that touches
the filesystem or stdout.

## Stack rationale

- **Python 3.9+ stdlib only.** Zero `pip install`. Runs on any system with Python.
- **No `srt` PyPI package** — would defeat the "no deps" pitch and forces us to use
  its model. Hand-rolling the parser is ~80 lines and gives us full control over the
  malformed-input behavior we promised users.
- **`argparse` for CLI.** Stdlib, ubiquitous, supports subcommands cleanly. Anything
  else (click, typer) means a dependency for a project where the whole differentiation
  is "drop this one file anywhere".
- **`unittest` for tests.** Stdlib. `pytest` is nicer but, again, deps.

## Scope

**In:**
- SRT file format (`.srt`) — the common case.
- Three transformation modes: shift, 2-anchor linear, framerate ratio.
- An `info` command that just inspects a file.
- Encoding: UTF-8 with optional BOM. Auto-detect Latin-1 fallback on UnicodeDecodeError
  (very common for European subtitles ripped years ago).
- Line endings: accept LF/CRLF on input; preserve the input convention on output.
- Dry-run preview showing first 3 / last 3 cues before-and-after.

**Out (explicit):**
- WebVTT / SubStation Alpha / SubRip with embedded HTML styling tags — keep simple.
- Speech-recognition-based auto-resync (subsync's other big mode) — needs ML.
- GUI.
- Batch directory walking — `find ... -exec srtune` already solves that.

## File structure

```
new/
├── DISCOVERY.md      # phase 1
├── DESIGN.md         # phase 2  (this)
├── README.md         # ship phase
├── VALIDATION.md     # phase 4
├── srtune.py         # the entire app (~400 lines target)
├── test_srtune.py    # ~250 lines of tests
└── examples/
    ├── basic.srt
    └── drifted.srt
```

## Key algorithms

### Timestamp model

Internal representation: **integer milliseconds**. Avoids float drift, makes
arithmetic trivial, and SRT's native resolution is ms.

```
parse_timestamp("01:23:45,678") -> 5_025_678
parse_timestamp("23:45.678")    -> 1_425_678   # MM:SS,mmm shorthand
parse_timestamp("1500ms")       -> 1_500
parse_timestamp("1.5s")         -> 1_500
parse_timestamp("-2s")          -> -2_000      # for shift command
```

### Block parser (lenient)

```
split text on blank-line boundaries (handles CRLF, LF, mixed)
for each block:
    skip blank
    if first line is an integer:  consume as index (we'll re-number on write anyway)
    timing line:  match regex  HH:MM:SS,mmm --> HH:MM:SS,mmm
        if no match: skip block, record warning
    remaining lines: payload (kept verbatim, including any HTML/ASS tags)
    append Cue(start_ms, end_ms, payload_lines)
on write: re-number sequentially starting from 1
```

### Transformations

```
shift(cues, delta_ms):
    new_start = cue.start + delta_ms      (clamp to 0)
    new_end   = cue.end   + delta_ms

linear(cues, src1, dst1, src2, dst2):
    # affine map f(t) = a*t + b  such that f(src1)=dst1, f(src2)=dst2
    a = (dst2 - dst1) / (src2 - src1)
    b = dst1 - a * src1
    apply a*t + b to every start/end, clamp to 0, round to nearest ms.

linear_anchors(cues, first_should_be, last_should_be):
    src1 = cues[0].start
    src2 = cues[-1].start
    delegate to linear()

fps(cues, src_fps, dst_fps):
    # When a 23.976 fps track plays at 25 fps it speeds up; timestamps must shrink.
    ratio = src_fps / dst_fps
    apply t -> t * ratio    (i.e. linear(cues, 0, 0, T, T*ratio))
```

### CLI shape

```
srtune shift   FILE --by DURATION                  [-o OUT] [--dry-run]
srtune linear  FILE --first TIME --last TIME       [-o OUT] [--dry-run]
                                       (anchor mode: first/last cue should be at TIME)
srtune linear  FILE --src1 T --dst1 T --src2 T --dst2 T   (explicit two-point form)
srtune fps     FILE --from FPS --to FPS            [-o OUT] [--dry-run]
srtune info    FILE
```

Defaults: with no `-o`, write back to `FILE` after copying `FILE` to `FILE.bak`.
With `--dry-run`, write nothing; print the preview to stdout.

## Test strategy

Test file `test_srtune.py` with `unittest`. Aim for ≥3 tests in each major area; in
practice ~15 tests:

1. **Timestamp parser**: every accepted form + 3 error forms.
2. **SRT parser**: clean file, BOM-prefixed file, CRLF file, missing index lines,
   malformed timing line (skipped + warning), trailing blank lines.
3. **Transformations**:
   - `shift` positive and negative; clamp at zero.
   - `linear` with two anchors recovers identity when src==dst.
   - `linear` correctly scales — e.g. mapping [1s, 10s] → [3s, 14s] yields 8s → 12s.
   - `fps` 23.976 → 25 produces ~95.9% of original timestamps.
4. **Writer**: round-trip clean SRT preserves payload text verbatim and produces
   sequentially-numbered indices.
5. **CLI**: invoke `main(["shift", path, "--by", "+1s", "--dry-run"])` and assert
   stdout shape; invoke with bad timestamp → non-zero exit, error on stderr.

All tests run with `python -m unittest test_srtune.py`. No external fixtures —
synthetic SRT strings inline.

## Risks

- **Encoding zoo**: Real SRTs come in Windows-1252, ISO-8859-1, GB2312, etc. We will
  default to UTF-8 and fall back to Latin-1 (which never errors but may mangle bytes).
  Document the fallback; offer `--encoding` flag for explicit control.
- **Overlapping / non-monotonic cues**: parser tolerates them; transformations are
  point-wise so they survive untouched.
- **Negative timestamps after shift**: clamp `start` to 0; if both start and end <0,
  drop the cue and warn (very long negative shifts).
- **Float precision in `linear`**: do the math in floats but round only on output;
  keep cue ordering after rounding (a degenerate input where two adjacent cues are
  1ms apart could swap after aggressive scaling — we accept this and note it).

## Definition of done for the build phase

1. `python srtune.py info examples/basic.srt` works.
2. `python srtune.py shift examples/drifted.srt --by +2.5s --dry-run` previews.
3. `python -m unittest test_srtune.py` is green.
4. `srtune.py` is < 500 lines, no imports outside the stdlib.
