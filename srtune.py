#!/usr/bin/env python3
"""srtune — fix out-of-sync SRT subtitle files.

Three modes:
  shift   constant offset
  linear  two-anchor linear correction (also handles drift)
  fps     framerate ratio scaling
  info    inspect a file without modifying it

Zero dependencies. Pure Python 3.9+ standard library.
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, TextIO, Tuple


# --------------------------------------------------------------------------- #
# Time arithmetic                                                             #
# --------------------------------------------------------------------------- #

_SRT_TS = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})[,\.](\d{1,3})$")
_SHORT_TS = re.compile(r"^(\d{1,3}):(\d{2})[,\.](\d{1,3})$")  # MM:SS,mmm
_NUMERIC = re.compile(r"^([+-]?\d+(?:\.\d+)?)(ms|s|m)?$")


def parse_timestamp(text: str) -> int:
    """Parse a flexible timestamp string into integer milliseconds.

    Accepted forms:
        HH:MM:SS,mmm     standard SRT
        HH:MM:SS.mmm     dotted variant
        MM:SS,mmm        short form (used in --by sometimes)
        1500ms           millisecond suffix
        1.5s             second suffix (float allowed)
        2m               minute suffix (integer or float)
        -3s              negative durations allowed for shifts
        12345            bare integer = milliseconds
    """
    s = text.strip()
    if not s:
        raise ValueError("empty timestamp")

    m = _SRT_TS.match(s)
    if m:
        h, mi, se, ms = m.groups()
        ms = ms.ljust(3, "0")[:3]
        return ((int(h) * 60 + int(mi)) * 60 + int(se)) * 1000 + int(ms)

    m = _SHORT_TS.match(s)
    if m:
        mi, se, ms = m.groups()
        ms = ms.ljust(3, "0")[:3]
        return (int(mi) * 60 + int(se)) * 1000 + int(ms)

    m = _NUMERIC.match(s)
    if m:
        n, unit = m.groups()
        val = float(n)
        unit = unit or "ms"
        scale = {"ms": 1, "s": 1000, "m": 60_000}[unit]
        return round(val * scale)

    raise ValueError(f"cannot parse timestamp: {text!r}")


def format_timestamp(ms: int) -> str:
    """Render integer milliseconds as SRT-style HH:MM:SS,mmm."""
    if ms < 0:
        ms = 0
    h, rem = divmod(ms, 3_600_000)
    mi, rem = divmod(rem, 60_000)
    se, ml = divmod(rem, 1000)
    return f"{h:02d}:{mi:02d}:{se:02d},{ml:03d}"


# --------------------------------------------------------------------------- #
# SRT parser                                                                  #
# --------------------------------------------------------------------------- #

_TIMING_LINE = re.compile(
    r"^\s*(\d{1,2}:\d{2}:\d{2}[,\.]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}[,\.]\d{1,3})"
    r"(.*)$"
)


@dataclass
class Cue:
    start_ms: int
    end_ms: int
    text_lines: List[str] = field(default_factory=list)
    # Anything trailing the second timestamp on the timing line — e.g. WebVTT
    # positioning hints `X1:0 Y1:240` that some SRT-ish files carry. We keep
    # it verbatim so round-trips don't drop user data.
    timing_trailer: str = ""


@dataclass
class ParseResult:
    cues: List[Cue]
    encoding: str
    had_bom: bool
    line_ending: str  # "\n" or "\r\n"
    warnings: List[str] = field(default_factory=list)


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _decode(raw: bytes, encoding_hint: Optional[str]) -> Tuple[str, str, bool]:
    """Return (text, encoding_used, had_bom). Falls back to latin-1 on failure."""
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    if had_bom:
        raw = raw[3:]

    candidates = [encoding_hint] if encoding_hint else ["utf-8", "utf-8-sig", "cp1252"]
    last_err: Optional[Exception] = None
    for enc in candidates:
        if not enc:
            continue
        try:
            return raw.decode(enc), enc, had_bom
        except UnicodeDecodeError as e:
            last_err = e
    # Latin-1 never raises; use as last resort.
    return raw.decode("latin-1"), "latin-1", had_bom


def _detect_line_ending(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def parse_srt(text: str) -> Tuple[List[Cue], List[str]]:
    """Lenient SRT parser. Returns (cues, warnings)."""
    cues: List[Cue] = []
    warnings: List[str] = []

    # Normalize line endings for parsing only.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    # Split into blocks separated by one-or-more blank lines.
    blocks = re.split(r"\n[ \t]*\n+", normalized)

    for block_no, block in enumerate(blocks, start=1):
        lines = [ln for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue

        # First non-blank line may be a cue index; if it's purely numeric, drop it.
        if lines[0].strip().isdigit() and len(lines) >= 2:
            lines = lines[1:]

        timing = lines[0]
        m = _TIMING_LINE.match(timing)
        if not m:
            warnings.append(f"block {block_no}: no timing line, skipped")
            continue

        try:
            start = parse_timestamp(m.group(1).replace(".", ","))
            end = parse_timestamp(m.group(2).replace(".", ","))
        except ValueError as e:
            warnings.append(f"block {block_no}: bad timestamp ({e}), skipped")
            continue

        trailer = m.group(3) or ""
        text_lines = lines[1:]
        cues.append(Cue(start_ms=start, end_ms=end, text_lines=text_lines,
                        timing_trailer=trailer.rstrip()))

    return cues, warnings


def load_srt(path: Path, encoding_hint: Optional[str] = None) -> ParseResult:
    raw = _read_bytes(path)
    text, enc, had_bom = _decode(raw, encoding_hint)
    line_ending = _detect_line_ending(text)
    cues, warnings = parse_srt(text)
    return ParseResult(cues=cues, encoding=enc, had_bom=had_bom,
                       line_ending=line_ending, warnings=warnings)


# --------------------------------------------------------------------------- #
# SRT writer                                                                  #
# --------------------------------------------------------------------------- #

def render_srt(cues: Sequence[Cue], line_ending: str = "\n") -> str:
    out: List[str] = []
    for i, cue in enumerate(cues, start=1):
        out.append(str(i))
        timing = f"{format_timestamp(cue.start_ms)} --> {format_timestamp(cue.end_ms)}"
        if cue.timing_trailer:
            timing += " " + cue.timing_trailer
        out.append(timing)
        out.extend(cue.text_lines)
        out.append("")  # blank line separator
    body = "\n".join(out)
    # Trim trailing blank to a single newline.
    if not body.endswith("\n"):
        body += "\n"
    if line_ending == "\r\n":
        body = body.replace("\n", "\r\n")
    return body


# --------------------------------------------------------------------------- #
# Transformations                                                             #
# --------------------------------------------------------------------------- #

def shift(cues: Sequence[Cue], delta_ms: int) -> List[Cue]:
    out: List[Cue] = []
    for c in cues:
        new_start = c.start_ms + delta_ms
        new_end = c.end_ms + delta_ms
        if new_end < 0:
            # Whole cue dropped off the front of the timeline.
            continue
        out.append(Cue(start_ms=max(0, new_start),
                       end_ms=max(0, new_end),
                       text_lines=list(c.text_lines),
                       timing_trailer=c.timing_trailer))
    return out


def linear(cues: Sequence[Cue],
           src1: int, dst1: int, src2: int, dst2: int) -> List[Cue]:
    """Apply affine map f(t)=a*t+b such that f(src1)=dst1, f(src2)=dst2."""
    if src1 == src2:
        raise ValueError("linear correction needs two distinct source times")
    a = (dst2 - dst1) / (src2 - src1)
    b = dst1 - a * src1

    def f(t: int) -> int:
        return max(0, round(a * t + b))

    return [Cue(start_ms=f(c.start_ms), end_ms=f(c.end_ms),
                text_lines=list(c.text_lines),
                timing_trailer=c.timing_trailer)
            for c in cues]


def linear_anchors(cues: Sequence[Cue],
                   first_should_be_ms: int,
                   last_should_be_ms: int) -> List[Cue]:
    if len(cues) < 2:
        raise ValueError("need at least 2 cues for anchor mode")
    src1 = cues[0].start_ms
    src2 = cues[-1].start_ms
    if src1 == src2:
        raise ValueError("first and last cue have identical start times; "
                         "cannot anchor")
    return linear(cues, src1, first_should_be_ms, src2, last_should_be_ms)


def fps_scale(cues: Sequence[Cue], src_fps: float, dst_fps: float) -> List[Cue]:
    """Rescale timestamps for a framerate change.

    When source-fps content is replayed at dst-fps, the playback speeds up by
    dst/src; cue timestamps must therefore be multiplied by src/dst so they
    still land on the right frames.
    """
    if src_fps <= 0 or dst_fps <= 0:
        raise ValueError("fps must be positive")
    ratio = src_fps / dst_fps
    return linear(cues, 0, 0, 1_000_000, round(1_000_000 * ratio))


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #

def _preview(before: Sequence[Cue], after: Sequence[Cue], out: TextIO) -> None:
    def show(label: str, cues: Sequence[Cue]) -> None:
        out.write(f"  {label}:\n")
        n = len(cues)
        if n <= 6:
            indexed: List[Tuple[int, Cue]] = list(enumerate(cues, start=1))
            elide_after: Optional[int] = None
        else:
            indexed = [(i, cues[i - 1]) for i in (1, 2, 3, n - 2, n - 1, n)]
            elide_after = 3  # print elision marker after the 3rd entry
        for k, (idx, c) in enumerate(indexed):
            first = c.text_lines[0] if c.text_lines else ""
            out.write(f"    #{idx}  {format_timestamp(c.start_ms)} --> "
                      f"{format_timestamp(c.end_ms)}  {first[:60]}\n")
            if elide_after is not None and k + 1 == elide_after:
                out.write(f"    ... ({n - 6} cues elided) ...\n")

    out.write("Preview (dry-run, no file written)\n")
    show("BEFORE", before)
    show("AFTER ", after)


def _write_output(result: ParseResult, transformed: Sequence[Cue],
                  input_path: Path, output: Optional[Path]) -> Path:
    target = output or input_path
    if target == input_path and not output:
        backup = input_path.with_suffix(input_path.suffix + ".bak")
        shutil.copy2(input_path, backup)
    body = render_srt(transformed, line_ending=result.line_ending)
    raw = body.encode(result.encoding, errors="replace")
    if result.had_bom and result.encoding.lower().startswith("utf"):
        raw = b"\xef\xbb\xbf" + raw
    target.write_bytes(raw)
    return target


def _cmd_info(args: argparse.Namespace) -> int:
    path = Path(args.file)
    res = load_srt(path, args.encoding)
    print(f"file: {path}")
    print(f"encoding: {res.encoding}{' (BOM)' if res.had_bom else ''}")
    print(f"line endings: {'CRLF' if res.line_ending == chr(13)+chr(10) else 'LF'}")
    print(f"cues: {len(res.cues)}")
    if res.cues:
        print(f"first cue: {format_timestamp(res.cues[0].start_ms)} "
              f"--> {format_timestamp(res.cues[0].end_ms)}")
        print(f"last cue:  {format_timestamp(res.cues[-1].start_ms)} "
              f"--> {format_timestamp(res.cues[-1].end_ms)}")
        duration = res.cues[-1].end_ms - res.cues[0].start_ms
        print(f"span: {format_timestamp(duration)}")
    if res.warnings:
        print(f"warnings: {len(res.warnings)}")
        for w in res.warnings[:5]:
            print(f"  - {w}")
    return 0


def _resolve_and_apply(args: argparse.Namespace,
                       transform) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"srtune: file not found: {path}", file=sys.stderr)
        return 2
    res = load_srt(path, args.encoding)
    if not res.cues:
        print("srtune: no cues parsed (file empty or all blocks invalid)",
              file=sys.stderr)
        for w in res.warnings:
            print(f"  warning: {w}", file=sys.stderr)
        return 3

    try:
        transformed = transform(res.cues)
    except ValueError as e:
        print(f"srtune: {e}", file=sys.stderr)
        return 4

    if args.dry_run:
        _preview(res.cues, transformed, sys.stdout)
        return 0

    out_path = Path(args.output) if args.output else None
    written = _write_output(res, transformed, path, out_path)
    print(f"wrote {len(transformed)} cues to {written}")
    if not out_path:
        print(f"backup: {path}.bak")
    if res.warnings:
        print(f"({len(res.warnings)} warning(s) during parse — re-run "
              f"`srtune info` to inspect)")
    return 0


def _cmd_shift(args: argparse.Namespace) -> int:
    try:
        delta = parse_timestamp(args.by)
    except ValueError as e:
        print(f"srtune: bad --by value: {e}", file=sys.stderr)
        return 2
    return _resolve_and_apply(args, lambda cues: shift(cues, delta))


def _cmd_linear(args: argparse.Namespace) -> int:
    explicit = all(getattr(args, k) is not None
                   for k in ("src1", "dst1", "src2", "dst2"))
    anchors = args.first is not None and args.last is not None
    if explicit and anchors:
        print("srtune: use either anchor mode (--first/--last) or explicit "
              "4-point mode (--src1/--dst1/--src2/--dst2), not both",
              file=sys.stderr)
        return 2
    if not (explicit or anchors):
        print("srtune: linear needs either --first/--last (anchor mode) or "
              "--src1/--dst1/--src2/--dst2 (explicit mode)", file=sys.stderr)
        return 2

    try:
        if anchors:
            first_ms = parse_timestamp(args.first)
            last_ms = parse_timestamp(args.last)
            return _resolve_and_apply(
                args, lambda cues: linear_anchors(cues, first_ms, last_ms))
        s1 = parse_timestamp(args.src1)
        d1 = parse_timestamp(args.dst1)
        s2 = parse_timestamp(args.src2)
        d2 = parse_timestamp(args.dst2)
        return _resolve_and_apply(
            args, lambda cues: linear(cues, s1, d1, s2, d2))
    except ValueError as e:
        print(f"srtune: {e}", file=sys.stderr)
        return 2


def _cmd_fps(args: argparse.Namespace) -> int:
    try:
        src = float(args.src_fps)
        dst = float(args.dst_fps)
    except ValueError:
        print("srtune: --from and --to must be numbers", file=sys.stderr)
        return 2
    return _resolve_and_apply(args, lambda cues: fps_scale(cues, src, dst))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="srtune",
        description="Fix out-of-sync SRT subtitle files. "
                    "Three modes: shift, linear, fps.")
    p.add_argument("--encoding",
                   help="force input encoding (default: auto-detect UTF-8/CP1252)")
    sub = p.add_subparsers(dest="command", required=True)

    common_io = argparse.ArgumentParser(add_help=False)
    common_io.add_argument("file", help="path to .srt file")
    common_io.add_argument("-o", "--output",
                           help="output path (default: rewrite input, "
                                "creating .bak)")
    common_io.add_argument("--dry-run", action="store_true",
                           help="preview transformation; write nothing")

    p_shift = sub.add_parser("shift", parents=[common_io],
                             help="apply constant time offset to every cue")
    p_shift.add_argument("--by", required=True,
                         help="duration like +2.5s, -1500ms, 0:01.500")
    p_shift.set_defaults(func=_cmd_shift)

    p_linear = sub.add_parser(
        "linear", parents=[common_io],
        help="two-point linear correction (handles offset + drift together)")
    p_linear.add_argument("--first", help="what time the FIRST cue should start at")
    p_linear.add_argument("--last", help="what time the LAST cue should start at")
    p_linear.add_argument("--src1", help="explicit source time #1")
    p_linear.add_argument("--dst1", help="explicit destination time #1")
    p_linear.add_argument("--src2", help="explicit source time #2")
    p_linear.add_argument("--dst2", help="explicit destination time #2")
    p_linear.set_defaults(func=_cmd_linear)

    p_fps = sub.add_parser("fps", parents=[common_io],
                           help="scale timestamps by a framerate ratio")
    p_fps.add_argument("--from", dest="src_fps", required=True,
                       help="source framerate, e.g. 23.976")
    p_fps.add_argument("--to", dest="dst_fps", required=True,
                       help="target framerate, e.g. 25")
    p_fps.set_defaults(func=_cmd_fps)

    p_info = sub.add_parser("info", help="inspect a file without modifying it")
    p_info.add_argument("file")
    p_info.set_defaults(func=_cmd_info)

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
