# VALIDATION — `srtune`

## Test suite

```
$ python3 -m unittest test_srtune.py
....................................................
Ran 40 tests in 0.008s
OK
```

40 unit tests pass. Coverage breakdown:

- **Timestamp parsing** (10 tests): every accepted form, error cases, padding edge.
- **Timestamp formatting** (3 tests): zero, typical, negative-clamp.
- **SRT parser** (5 tests): clean, CRLF, missing indices, malformed-block warning,
  multi-line payload.
- **Transformations** (10 tests): shift positive/negative/clamp/drop, linear
  identity/scaling/anchor mode, fps round-trip, degenerate rejection.
- **Round-trip rendering** (3 tests): text-payload preservation, sequential
  renumbering, CRLF preservation.
- **Encoding** (2 tests): BOM detection + preservation, CP1252 fallback.
- **CLI integration** (7 tests): info, dry-run, in-place write with backup,
  linear-anchor, fps, missing file → non-zero exit, bad timestamp → non-zero exit,
  linear-missing-args → non-zero exit.

## Realistic edge cases (smoke-tested)

| Edge case | Result |
|-----------|--------|
| File with UTF-8 BOM (`\xef\xbb\xbf`) | BOM stripped on parse, re-emitted on write |
| CRLF line endings | Preserved through round-trip |
| CJK characters (Japanese 日本語, French Café, em-dash —) | Preserved byte-for-byte |
| 10,000-cue file (~450 KB) | shift completes in ~80 ms (incl. Python startup) |
| Malformed block in the middle | Skipped with warning; surrounding cues survive |
| All cues shifted before t=0 | Dropped (not silently rendered with negative times) |
| Identical first/last cue start times in anchor mode | Clear error message |
| Non-UTF-8 file (CP1252 with curly quotes) | Falls back to CP1252; characters preserved |

## UX verification

- **`--help` outputs** for the top-level command and each subcommand are clear and
  list every flag with a one-line description.
- **`--dry-run`** prints a clean BEFORE/AFTER preview showing first 3 and last 3
  cues, with an elision marker for files larger than 6 cues. No duplicate rows when
  the file has 4–6 cues (regression-tested manually).
- **Error messages** identify the offending input (`bad --by value: cannot parse
  timestamp: 'not_a_time'`) and exit non-zero.
- **In-place edits** always create a `.bak` next to the original; explicit `-o`
  output suppresses backup creation.

## Performance

```
shift  10,000 cues: ~80 ms
linear 10,000 cues: ~80 ms
```

Linear pass through ~half a megabyte of SRT data, including process startup.
Bottleneck is the regex-based block splitter — adequate for typical files (a
2-hour feature film rarely exceeds 2,000 cues).

## Known limitations

- **Encoding auto-detection** uses a small candidate list (UTF-8 with/without BOM,
  CP1252, then latin-1 as last resort). Files in GB2312, Shift-JIS, or other Asian
  encodings need the `--encoding` flag.
- **WebVTT (`.vtt`)** is not supported. The format is close to SRT but has a header
  block and slightly different timestamp punctuation (`.` vs `,`). Out of scope for
  v1 — explicit non-goal in DESIGN.md.
- **Embedded styling tags** (`<i>`, `<b>`, ASS overrides like `{\an8}`) are
  preserved verbatim because they live in the text payload, not the timing line.
  No effort is made to validate them.
- **`linear` rounding** can theoretically reorder adjacent cues that started <1 ms
  apart when scaling aggressively. Hasn't been observed on real input.

## Future improvements

- Add `--encoding latin-1` auto-confirmation flow that prompts when the parsed
  payload contains many replacement characters.
- Optional WebVTT support behind a `--vtt` flag.
- Batch mode: accept multiple files and write `_resync` variants.
- "Identify drift" command: given two real timestamps the user knows are correct,
  *suggest* the right `linear` invocation.
