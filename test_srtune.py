"""Tests for srtune."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import srtune
from srtune import (
    Cue,
    format_timestamp,
    fps_scale,
    linear,
    linear_anchors,
    main,
    parse_srt,
    parse_timestamp,
    render_srt,
    shift,
)


CLEAN_SRT = """\
1
00:00:01,000 --> 00:00:03,500
Hello, world.

2
00:00:04,000 --> 00:00:06,000
This is a clean SRT.

3
00:00:07,250 --> 00:00:09,750
Three short cues.
"""


class TimestampParsing(unittest.TestCase):
    def test_full_srt_form(self):
        self.assertEqual(parse_timestamp("01:23:45,678"), 5_025_678)

    def test_dotted_variant(self):
        self.assertEqual(parse_timestamp("00:00:01.500"), 1_500)

    def test_short_mm_ss(self):
        self.assertEqual(parse_timestamp("23:45,678"), 1_425_678)

    def test_seconds_suffix(self):
        self.assertEqual(parse_timestamp("1.5s"), 1_500)

    def test_ms_suffix(self):
        self.assertEqual(parse_timestamp("1500ms"), 1_500)

    def test_negative_for_shift(self):
        self.assertEqual(parse_timestamp("-3s"), -3_000)

    def test_minute_suffix(self):
        self.assertEqual(parse_timestamp("2m"), 120_000)

    def test_bare_integer_is_ms(self):
        self.assertEqual(parse_timestamp("12345"), 12_345)

    def test_padding_short_milliseconds(self):
        # "00:00:01,5" should be 1.500 seconds, not 1.005.
        self.assertEqual(parse_timestamp("00:00:01,5"), 1_500)

    def test_rejects_garbage(self):
        for bad in ["", "not a time", "1:2:3:4,000", "abc"]:
            with self.assertRaises(ValueError):
                parse_timestamp(bad)


class TimestampFormat(unittest.TestCase):
    def test_zero(self):
        self.assertEqual(format_timestamp(0), "00:00:00,000")

    def test_typical(self):
        self.assertEqual(format_timestamp(5_025_678), "01:23:45,678")

    def test_clamps_negative(self):
        self.assertEqual(format_timestamp(-5), "00:00:00,000")


class SrtParser(unittest.TestCase):
    def test_clean_file(self):
        cues, warnings = parse_srt(CLEAN_SRT)
        self.assertEqual(warnings, [])
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[0].start_ms, 1_000)
        self.assertEqual(cues[0].end_ms, 3_500)
        self.assertEqual(cues[0].text_lines, ["Hello, world."])
        self.assertEqual(cues[-1].text_lines, ["Three short cues."])

    def test_crlf(self):
        crlf = CLEAN_SRT.replace("\n", "\r\n")
        cues, warnings = parse_srt(crlf)
        self.assertEqual(warnings, [])
        self.assertEqual(len(cues), 3)

    def test_missing_indices(self):
        # Same file with index lines stripped — still parseable.
        body = (
            "00:00:01,000 --> 00:00:02,000\nA\n\n"
            "00:00:03,000 --> 00:00:04,000\nB\n"
        )
        cues, warnings = parse_srt(body)
        self.assertEqual(warnings, [])
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[1].text_lines, ["B"])

    def test_malformed_block_skipped_with_warning(self):
        body = (
            "1\n00:00:01,000 --> 00:00:02,000\nOK\n\n"
            "2\nGARBAGE\nstill garbage\n\n"
            "3\n00:00:04,000 --> 00:00:05,000\nOK\n"
        )
        cues, warnings = parse_srt(body)
        self.assertEqual(len(cues), 2)
        self.assertEqual(len(warnings), 1)
        self.assertIn("no timing line", warnings[0])

    def test_multiline_payload(self):
        body = (
            "1\n00:00:01,000 --> 00:00:02,000\n"
            "line one\nline two\nline three\n"
        )
        cues, warnings = parse_srt(body)
        self.assertEqual(warnings, [])
        self.assertEqual(cues[0].text_lines, ["line one", "line two", "line three"])


class Transformations(unittest.TestCase):
    def setUp(self):
        self.cues, _ = parse_srt(CLEAN_SRT)

    def test_shift_positive(self):
        out = shift(self.cues, 2_000)
        self.assertEqual(out[0].start_ms, 3_000)
        self.assertEqual(out[0].end_ms, 5_500)
        self.assertEqual(out[-1].end_ms, 11_750)

    def test_shift_negative_clamps(self):
        # All cues shifted -800ms; the 1000ms-start cue should become 200ms.
        out = shift(self.cues, -800)
        self.assertEqual(out[0].start_ms, 200)
        self.assertEqual(len(out), 3)

    def test_shift_drops_cue_that_falls_off_front(self):
        out = shift(self.cues, -10_000)
        # All cues end before 0 — all dropped.
        self.assertEqual(out, [])

    def test_linear_identity_when_src_equals_dst(self):
        out = linear(self.cues, 0, 0, 10_000, 10_000)
        self.assertEqual([c.start_ms for c in out],
                         [c.start_ms for c in self.cues])

    def test_linear_scales_correctly(self):
        # Map [1s, 7.25s] → [3s, 14s]. Compute new value of the middle cue (4s).
        out = linear(self.cues, 1_000, 3_000, 7_250, 14_000)
        # affine a = (14000-3000)/(7250-1000) = 11000/6250 = 1.76
        # f(4000) = 1.76*4000 + (3000 - 1.76*1000) = 7040 + 1240 = 8280
        self.assertEqual(out[1].start_ms, 8_280)
        self.assertEqual(out[0].start_ms, 3_000)
        self.assertEqual(out[-1].start_ms, 14_000)

    def test_linear_anchors_uses_first_last_cue(self):
        out = linear_anchors(self.cues, 0, 7_250)
        # first cue's start was 1000ms — must now be 0; last cue's start was 7250
        # — must still be 7250. So the transform shifts by -1000 and scales
        # 6250 → 7250 (ratio 1.16).
        self.assertEqual(out[0].start_ms, 0)
        self.assertEqual(out[-1].start_ms, 7_250)

    def test_fps_scale_2397_to_25(self):
        out = fps_scale(self.cues, 23.976, 25.0)
        # Ratio 23.976/25 = 0.95904. First cue 1000ms → 959ms.
        self.assertEqual(out[0].start_ms, 959)
        # Last cue 7250ms → ~6953ms.
        self.assertAlmostEqual(out[-1].start_ms, round(7250 * 23.976 / 25), delta=1)

    def test_fps_inverse_reverts(self):
        once = fps_scale(self.cues, 23.976, 25.0)
        back = fps_scale(once, 25.0, 23.976)
        for a, b in zip(self.cues, back):
            self.assertAlmostEqual(a.start_ms, b.start_ms, delta=1)

    def test_linear_rejects_degenerate_anchors(self):
        with self.assertRaises(ValueError):
            linear(self.cues, 1_000, 0, 1_000, 5_000)


class RoundTrip(unittest.TestCase):
    def test_render_then_parse_preserves_text(self):
        cues, _ = parse_srt(CLEAN_SRT)
        rendered = render_srt(cues)
        cues2, warnings = parse_srt(rendered)
        self.assertEqual(warnings, [])
        self.assertEqual(len(cues), len(cues2))
        for a, b in zip(cues, cues2):
            self.assertEqual(a.start_ms, b.start_ms)
            self.assertEqual(a.end_ms, b.end_ms)
            self.assertEqual(a.text_lines, b.text_lines)

    def test_render_uses_sequential_indices(self):
        cues, _ = parse_srt(CLEAN_SRT)
        rendered = render_srt(cues[::-1])  # reversed order
        lines = rendered.splitlines()
        # First non-blank line of each block is the index — must be 1,2,3.
        indices = [int(line) for line in lines if line.isdigit()]
        self.assertEqual(indices, [1, 2, 3])

    def test_render_preserves_crlf(self):
        cues, _ = parse_srt(CLEAN_SRT)
        rendered = render_srt(cues, line_ending="\r\n")
        self.assertIn("\r\n", rendered)
        self.assertNotIn("\n\n\n", rendered)


class EncodingHandling(unittest.TestCase):
    def test_bom_stripped_and_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bom.srt"
            p.write_bytes(b"\xef\xbb\xbf" + CLEAN_SRT.encode("utf-8"))
            res = srtune.load_srt(p)
            self.assertTrue(res.had_bom)
            self.assertEqual(res.encoding.lower(), "utf-8")
            self.assertEqual(len(res.cues), 3)

    def test_cp1252_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cp1252.srt"
            # Write raw bytes that are invalid UTF-8 but valid CP1252.
            # 0x93/0x94 are CP1252 curly quotes; 0xe9 is "é".
            raw = (
                b"1\n00:00:01,000 --> 00:00:02,000\n"
                b"Caf\xe9 \x93hello\x94\n"
            )
            p.write_bytes(raw)
            res = srtune.load_srt(p)
            self.assertEqual(res.encoding, "cp1252")
            self.assertEqual(len(res.cues), 1)
            self.assertIn("Café", res.cues[0].text_lines[0])


class CliIntegration(unittest.TestCase):
    def _write_srt(self, d: Path, name: str, body: str) -> Path:
        p = d / name
        p.write_text(body, encoding="utf-8")
        return p

    def test_info_command_runs(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_srt(Path(d), "x.srt", CLEAN_SRT)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["info", str(p)])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("cues: 3", out)
            self.assertIn("first cue:", out)

    def test_shift_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_srt(Path(d), "x.srt", CLEAN_SRT)
            before = p.read_bytes()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["shift", str(p), "--by", "+2s", "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertEqual(p.read_bytes(), before)
            self.assertIn("Preview", buf.getvalue())
            self.assertIn("BEFORE", buf.getvalue())
            self.assertIn("AFTER", buf.getvalue())

    def test_shift_writes_and_backs_up(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_srt(Path(d), "x.srt", CLEAN_SRT)
            with redirect_stdout(io.StringIO()):
                rc = main(["shift", str(p), "--by", "+2s"])
            self.assertEqual(rc, 0)
            self.assertTrue((p.parent / "x.srt.bak").exists())
            new_cues, _ = parse_srt(p.read_text(encoding="utf-8"))
            self.assertEqual(new_cues[0].start_ms, 3_000)

    def test_linear_anchors_via_cli(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_srt(Path(d), "x.srt", CLEAN_SRT)
            out = Path(d) / "out.srt"
            with redirect_stdout(io.StringIO()):
                rc = main(["linear", str(p),
                           "--first", "00:00:00,000",
                           "--last", "00:00:07,250",
                           "-o", str(out)])
            self.assertEqual(rc, 0)
            cues, _ = parse_srt(out.read_text(encoding="utf-8"))
            self.assertEqual(cues[0].start_ms, 0)
            self.assertEqual(cues[-1].start_ms, 7_250)

    def test_fps_via_cli(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write_srt(Path(d), "x.srt", CLEAN_SRT)
            out = Path(d) / "out.srt"
            with redirect_stdout(io.StringIO()):
                rc = main(["fps", str(p), "--from", "25", "--to", "23.976",
                           "-o", str(out)])
            self.assertEqual(rc, 0)
            cues, _ = parse_srt(out.read_text(encoding="utf-8"))
            # 1000ms * 25/23.976 ≈ 1043ms.
            self.assertAlmostEqual(cues[0].start_ms, 1043, delta=1)

    def test_missing_file_returns_error_code(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            rc = main(["shift", "/tmp/does_not_exist_xyz.srt", "--by", "+1s"])
        self.assertNotEqual(rc, 0)
        self.assertIn("not found", buf.getvalue())

    def test_bad_timestamp_returns_error_code(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.srt"
            p.write_text(CLEAN_SRT)
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = main(["shift", str(p), "--by", "not_a_time"])
            self.assertNotEqual(rc, 0)
            self.assertIn("bad --by", buf.getvalue())

    def test_linear_requires_args(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.srt"
            p.write_text(CLEAN_SRT)
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = main(["linear", str(p)])
            self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
