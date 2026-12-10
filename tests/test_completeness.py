"""전사 누락 점검 테스트. Gemini 를 호출하지 않는다.

실측 사례 두 가지를 본떴다 (2026-12-10, 기존 원문 34개):
- 마지막 청크의 끝 약 28초가 비었다. 그 구간 자막은 227자.
- 둘째 청크의 앞 약 10초가 비었다. 겹침 구간에서 앞 청크 22단어, 뒤 청크 0단어.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import completeness
import pipeline


def words(start: float, end: float, *, step: float = 0.5, speaker: str | None = "spk:0",
          prefix: str = "w") -> list[dict]:
    """[start, end) 를 step 간격 단어로 채운다."""
    out = []
    t = start
    index = 0
    while t < end - 1e-9:
        out.append({"text": f"{prefix}{index}", "start": round(t, 3),
                    "end": round(t + step * 0.8, 3), "speaker": speaker})
        t += step
        index += 1
    return out


def cues(start: float, end: float, *, text: str = "가나다라마바사아자차", every: float = 2.0) -> list[dict]:
    """[start, end) 를 every 초마다 자막 한 줄로 채운다 (초당 약 5글자)."""
    out = []
    t = start
    while t < end - 1e-9:
        out.append({"start": round(t, 3), "end": round(min(end, t + every), 3), "text": text})
        t += every
    return out


def chunk(index: int, start: float, end: float, ws: list[dict]) -> dict:
    return {"chunk_index": index, "chunk_start": start, "chunk_end": end, "words": ws}


class HoleTests(unittest.TestCase):
    def test_cut_tail_of_last_chunk_is_a_hole(self) -> None:
        # 100초 영상, 72초 이후 전사가 없다. 자막은 끝까지 있다.
        ws = words(0, 72)
        result = completeness.check([chunk(0, 0, 100, ws)], ws, cues(0, 100))
        self.assertEqual(len(result["holes"]), 1)
        hole = result["holes"][0]
        self.assertAlmostEqual(hole["start"], 71.9, places=1)
        self.assertEqual(hole["end"], 100.0)
        self.assertIn("warning", result)
        self.assertIn("1:11~1:40(28초)", result["warning"])
        self.assertEqual(result["chunks"][0]["tail_cut"], 28.1)

    def test_music_only_gap_is_not_a_hole(self) -> None:
        ws = words(0, 40) + words(70, 100)
        captions = cues(0, 40) + [{"start": 40, "end": 70, "text": "[음악]"}] + cues(70, 100)
        result = completeness.check([chunk(0, 0, 100, ws)], ws, captions)
        self.assertEqual(result["holes"], [])
        self.assertNotIn("warning", result)

    def test_caption_stretching_over_silence_is_not_a_hole(self) -> None:
        # 로컬 검증의 오탐 2곳(7_XK7mGMm1E 785~802초 무음, F9I7llmuhAk 박수):
        # 구멍보다 먼저 시작한 자막 큐 하나가 무음 위로 길게 늘어져 있었다.
        # 그 자막의 말은 구멍 앞에서 이미 전사됐다.
        ws = words(0, 40) + words(57, 100)
        captions = (cues(0, 38) + [{"start": 38.0, "end": 57.0, "text": "가나다라마바사아자차" * 5}]
                    + cues(57, 100))
        result = completeness.check([chunk(0, 0, 100, ws)], ws, captions)
        self.assertEqual(result["holes"], [])

    def test_short_pause_is_not_a_hole(self) -> None:
        ws = words(0, 40) + words(48, 100)
        result = completeness.check([chunk(0, 0, 100, ws)], ws, cues(0, 100))
        self.assertEqual(result["holes"], [])

    def test_without_captions_nothing_is_judged(self) -> None:
        ws = words(0, 50)
        result = completeness.check([chunk(0, 0, 100, ws)], ws, [])
        self.assertEqual((result["holes"], result["captions"]), ([], "none"))
        self.assertEqual(result["chunks"][0]["tail_cut"], 0.0)
        self.assertEqual(result["chunks"][0]["tail_gap"], 50.1)

    def test_overlapping_speech_out_of_order_does_not_open_a_hole(self) -> None:
        # 긴 발화 중간에 맞장구가 앞 시각으로 끼어 있어도 구멍이 아니다.
        ws = words(0, 100)
        ws.insert(150, {"text": "네", "start": 5.0, "end": 5.3, "speaker": "spk:1"})
        result = completeness.check([chunk(0, 0, 100, ws)], ws, cues(0, 100))
        self.assertEqual(result["holes"], [])

    def test_word_ending_before_it_starts_counts_its_start(self) -> None:
        # 실측: 시작보다 끝이 이른 단어가 있었다. 끝만 보면 가짜 구멍이 생긴다.
        ws = words(0, 50) + [{"text": "x", "start": 50.0, "end": 1.0, "speaker": "spk:0"}] \
            + words(50.4, 100)
        result = completeness.check([chunk(0, 0, 100, ws)], ws, cues(0, 100))
        self.assertEqual(result["holes"], [])


class BoundaryTests(unittest.TestCase):
    def test_head_cut_of_second_chunk_is_found_in_the_overlap(self) -> None:
        # 청크 0: 0~100, 청크 1: 90~200 (10초 겹침). 청크 1 은 앞 10.5초를 빠뜨렸다.
        first = words(0, 100)
        second = words(100.5, 200, prefix="v")
        merged = first + second
        result = completeness.check(
            [chunk(0, 0, 100, first), chunk(1, 90, 200, second)], merged, cues(0, 200))
        boundary = result["boundaries"][0]
        self.assertEqual(boundary["window"], [90.0, 100.0])
        self.assertEqual((boundary["words_before"], boundary["words_after"]), (20, 0))
        self.assertEqual(boundary["suspect"], "head_cut")
        self.assertEqual(result["chunks"][1]["head_cut"], 10.5)
        # 앞 청크가 겹침 구간을 덮었으므로 실제 전사에는 구멍이 없다.
        self.assertEqual(result["holes"], [])
        self.assertNotIn("warning", result)

    def test_tail_cut_longer_than_the_overlap_leaves_a_hole(self) -> None:
        first = words(0, 60)            # 60~100 을 빠뜨렸다 (40초)
        second = words(90, 200, prefix="v")
        merged = first + [w for w in second if w["start"] >= 100]
        result = completeness.check(
            [chunk(0, 0, 100, first), chunk(1, 90, 200, second)], merged, cues(0, 200))
        self.assertEqual(result["boundaries"][0]["suspect"], "tail_cut")
        self.assertEqual(len(result["holes"]), 1)
        self.assertAlmostEqual(result["holes"][0]["secs"], 40.1, places=1)

    def test_agreeing_boundary_has_similarity_and_no_suspect(self) -> None:
        first = words(0, 100)
        second = [dict(w) for w in first if w["start"] >= 90] + words(100, 200, prefix="v")
        result = completeness.check(
            [chunk(0, 0, 100, first), chunk(1, 90, 200, second)], first + second, cues(0, 200))
        boundary = result["boundaries"][0]
        self.assertIsNone(boundary["suspect"])
        self.assertEqual(boundary["similarity"], 1.0)


class SpeakerTests(unittest.TestCase):
    def test_long_run_without_speaker_is_reported(self) -> None:
        ws = words(0, 20) + words(20, 40, speaker=None) + words(40, 60)
        result = completeness.check([chunk(0, 0, 60, ws)], ws, cues(0, 60))
        report = result["chunks"][0]
        self.assertEqual((report["missing_speaker_words"], report["longest_missing_speaker_run"]),
                         (40, 40))
        self.assertIn("화자 라벨", result["warning"])

    def test_a_few_unlabelled_words_are_not_reported(self) -> None:
        ws = words(0, 60)
        for word in ws[10:15]:
            word["speaker"] = None
        result = completeness.check([chunk(0, 0, 60, ws)], ws, cues(0, 60))
        self.assertNotIn("warning", result)


class CaptionEvidenceTests(unittest.TestCase):
    def test_cue_starting_inside_counts_its_share_within(self) -> None:
        chars, _ = completeness.caption_evidence(
            [{"start": 5, "end": 15, "text": "가" * 20}], 5, 10)
        self.assertEqual(chars, 10)

    def test_cue_starting_before_the_span_is_not_evidence(self) -> None:
        chars, _ = completeness.caption_evidence(
            [{"start": 0, "end": 10, "text": "가" * 20}], 5, 10)
        self.assertEqual(chars, 0)

    def test_markers_and_spaces_are_not_speech(self) -> None:
        chars, _ = completeness.caption_evidence(
            [{"start": 0, "end": 10, "text": "[음악] ♪ (박수)  "}], 0, 10)
        self.assertEqual(chars, 0)


class PipelineIntegrationTests(unittest.TestCase):
    def test_assemble_writes_coverage_and_status_reports_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "vid"
            (bundle / "raw" / "transcripts").mkdir(parents=True)
            ws = words(0, 72)
            (bundle / "raw" / "transcripts" / "chunk-000.json").write_text(json.dumps(
                {"source": "gemini", "model": "m", "language_codes": None, "video_id": "vid",
                 "chunk_index": 0, "chunk_start": 0.0, "chunk_end": 100.0, "words": ws}),
                encoding="utf-8")
            (bundle / "raw" / "captions.json").write_text(json.dumps(
                {"source": "youtube", "language": "ko-orig", "video_id": "vid",
                 "cues": cues(0, 100)}), encoding="utf-8")
            job = {"video_id": "vid", "status": "complete", "chunks": [
                {"index": 0, "start": 0.0, "end": 100.0, "status": "complete",
                 "transcript_path": "raw/transcripts/chunk-000.json"}]}
            (bundle / "job.json").write_text(json.dumps(job), encoding="utf-8")

            pipeline.stage_assemble(bundle, job)

            coverage = json.loads((bundle / "derived" / "coverage.json").read_text(encoding="utf-8"))
            self.assertEqual(len(coverage["holes"]), 1)
            info = pipeline.status(bundle)
            self.assertEqual(info["coverage"]["holes"], 1)
            self.assertIn("warning", info["coverage"])


if __name__ == "__main__":
    unittest.main()
