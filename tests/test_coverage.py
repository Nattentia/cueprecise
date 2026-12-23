"""전사 덮임 검증·이어 받기, 자막 상태 재기준 회귀 테스트. 네트워크·Gemini 호출 없음.

실측 사례(`ySV9CaDPTak`, DECISIONS/claude.md 2026-12-22):
- 28분 청크 하나의 전사가 `completed` 응답으로 696.8초에서 멈췄고, 끝에
  start 6.9초짜리 깨진 토큰이 붙어 영상 맨 앞 문장이 됐다.
- 전사를 고치자 자막 작업이 "전사가 바뀌었다"로 영원히 거절됐다.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import pipeline
import speakers
import subtitle
import transcribe
import transcript_coverage as coverage


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _spoken(start: float, end: float, step: float = 2.0) -> list[dict]:
    """[start, end) 를 덮는 영어 단어들(절대 시각)."""
    words, t = [], start
    while t < end:
        words.append({"text": "word", "start": round(t, 3), "end": round(t + 0.5, 3),
                      "speaker": "spk:0"})
        t += step
    return words


def _cues(start: float, end: float, step: float = 5.0) -> list[dict]:
    cues, t = [], start
    while t < end:
        cues.append({"start": t, "end": t + step, "text": "we are going to the moon today"})
        t += step
    return cues


class AssessTests(unittest.TestCase):
    """게이트는 하나: 소리가 나는데 단어가 없는 구간이 길면 빠진 것이다."""

    def test_long_sounding_hole_with_caption_speech_is_missing(self) -> None:
        report = coverage.assess(_spoken(0, 200), chunk_start=0, chunk_end=600,
                                 silences=[], captions=_cues(0, 600))
        self.assertEqual(report["verdict"], "missing")
        self.assertLess(report["missing"][0]["start"], 201)

    def test_silence_is_not_missing(self) -> None:
        """강의 휴식처럼 정말 조용한 구간은 길어도 빠진 게 아니다."""
        report = coverage.assess(_spoken(0, 200), chunk_start=0, chunk_end=600,
                                 silences=[(200.0, 600.0)])
        self.assertEqual(report["verdict"], "complete")

    def test_captioned_music_is_not_missing(self) -> None:
        """자막이 말이 없다고 하면 긴 음악 구간도 빠진 게 아니다(자막은 되돌리기만)."""
        captions = _cues(0, 200) + [{"start": 300.0, "end": 305.0, "text": "[Music]"}]
        report = coverage.assess(_spoken(0, 200), chunk_start=0, chunk_end=600,
                                 silences=[], captions=captions)
        self.assertEqual(report["verdict"], "complete")

    def test_threshold_without_captions(self) -> None:
        """실측 정상 최대 64초, 고장 218초. 그 사이의 120초가 문턱이다."""
        normal = coverage.assess(_spoken(0, 500), chunk_start=0, chunk_end=600, silences=[])
        self.assertEqual(normal["verdict"], "complete")
        broken = coverage.assess(_spoken(0, 380), chunk_start=0, chunk_end=600, silences=[])
        self.assertEqual(broken["verdict"], "missing")

    def test_hole_in_the_middle_is_found(self) -> None:
        words = _spoken(0, 100) + _spoken(400, 600)
        report = coverage.assess(words, chunk_start=0, chunk_end=600, silences=[])
        self.assertEqual(len(report["missing"]), 1)
        self.assertAlmostEqual(report["missing"][0]["start"], 98.5, delta=2)

    def test_unmeasured_sound_counts_as_sound(self) -> None:
        """무음을 못 재면 확인하는 쪽으로 기운다."""
        report = coverage.assess(_spoken(0, 200), chunk_start=0, chunk_end=600, silences=None)
        self.assertEqual(report["verdict"], "missing")
        self.assertFalse(report["sound_measured"])


def _ann(text: str, start: str | None, end: str | None) -> dict:
    payload = {"type": "word_info", "text": text, "speaker": "spk:0"}
    if start is not None:
        payload["start_offset"] = start
    if end is not None:
        payload["end_offset"] = end
    return payload


def _response(*annotations: dict) -> dict:
    return {"steps": [{"type": "model_output",
                       "content": [{"type": "text", "annotations": list(annotations)}]}]}


class RegressedTailTests(unittest.TestCase):
    def test_broken_final_token_is_split_off(self) -> None:
        """실측: 696.8초에서 멈추며 `が表示なし`(6.9s, end 없음)를 붙였다."""
        body = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(0, 100, 2)]
        payload = transcribe.parse_raw(_response(*body, _ann("が表示なし", "6.9s", None)),
                                       audio_secs=1700.0)
        self.assertNotIn("が表示なし", [w["text"] for w in payload["words"]])
        self.assertEqual([w["text"] for w in payload["misplaced_words"]], ["が表示なし"])
        self.assertNotIn("timestamp_repairs", payload)

    def test_timestamps_resetting_mid_response_are_split_off(self) -> None:
        """실측(`ku6ae43f857`): 468초 무렵부터 시각이 10~20초를 맴돈다. 사이에 start 만
        맞는 단어가 섞이고, 그 앞에는 end 하나만 틀린 정상 단어가 있다."""
        good = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(0, 460, 4)]
        lone = [_ann("보셨나요?", "460.0s", "18s")]        # end 만 망가진 낱단어
        more = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(462, 468)]
        reset = [_ann("음,", "468.9s", "19.4s")]
        reset += [_ann("r", "%.1fs" % (10 + (i % 10)), "%.1fs" % (10.3 + (i % 10)))
                  for i in range(40)]
        reset += [_ann("어,", "1485s", "15.4s")]            # start 만 맞는 단어
        reset += [_ann("r", "%.1fs" % (10 + (i % 10)), "%.1fs" % (10.3 + (i % 10)))
                  for i in range(40)]
        payload = transcribe.parse_raw(_response(*good, *lone, *more, *reset),
                                       audio_secs=1729.0)
        # 재설정이 있으면 시각이 크게 망가진 낱단어(보셨나요?)도 함께 뗀다.
        self.assertEqual(len(payload["misplaced_words"]), len(reset) + 1)
        self.assertLess(max(w["end"] for w in payload["words"]), 470)
        self.assertNotIn("timestamp_repairs", payload)

    def _jump_forward_then_back(self) -> tuple[list, list, list]:
        """실측(`ku6b1258c85` 청크 1): 9.6초까지 정상, 30단어가 1,000초대로 튐, 20.7초부터 정상."""
        start = [_ann("w", "%.1fs" % (i * 0.4), "%.1fs" % (i * 0.4 + 0.3)) for i in range(24)]
        jumped = [_ann("j", "%.1fs" % (1000 + i * 0.3), "%.1fs" % (1000.2 + i * 0.3))
                  for i in range(30)]
        body = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(20, 1550, 2)]
        return start, jumped, body

    def test_jump_over_sound_is_misplaced(self) -> None:
        """소리가 나는 구간을 건너뛴 덩어리는 시각이 틀린 것이다. 틀린 쪽이 먼저 와도 된다."""
        start, jumped, body = self._jump_forward_then_back()
        payload = transcribe.parse_raw(_response(*start, *jumped, *body),
                                       audio_secs=1554.0, silences=[])
        self.assertEqual([w["text"] for w in payload["misplaced_words"]], ["j"] * 30)
        self.assertEqual(len(payload["words"]), len(start) + len(body))

    def test_jump_over_silence_is_kept(self) -> None:
        """강의 휴식처럼 조용한 구간을 건너뛴 것은 정상이다."""
        before = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(0, 480, 2)]
        after = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(1485, 1700, 2)]
        payload = transcribe.parse_raw(_response(*before, *after), audio_secs=1729.0,
                                       silences=[(481.0, 1484.0)])
        self.assertNotIn("misplaced_words", payload)

    def test_stretched_repass_is_misplaced(self) -> None:
        """실측(`ku6ae43a834` 청크 1): 1,020초까지 정상, 이어서 남은 내용을 11~1,302초에 늘어뜨림."""
        good = [_ann("w", "%.1fs" % (t * 0.5), "%.1fs" % (t * 0.5 + 0.3)) for t in range(2040)]
        stretched = [_ann("s", "%.1fs" % (11 + i * 2.25), "%.1fs" % (11.3 + i * 2.25))
                     for i in range(574)]
        payload = transcribe.parse_raw(_response(*good, *stretched), audio_secs=1303.6,
                                       silences=[])
        self.assertEqual(len(payload["misplaced_words"]), 574)
        self.assertLess(max(w["end"] for w in payload["words"]), 1021)

    def test_without_sound_evidence_forward_jumps_are_trusted(self) -> None:
        """무음을 못 재면 앞으로 건너뛰기를 의심할 근거가 없다(덮임 판정이 대신 잡는다)."""
        start, jumped, body = self._jump_forward_then_back()
        payload = transcribe.parse_raw(_response(*start, *jumped, *body), audio_secs=1554.0)
        self.assertEqual(len(payload["words"]), len(start) + len(jumped))

    def test_overlapping_backchannel_is_kept(self) -> None:
        """겹쳐 말하기 맞장구는 몇 초 이르게 와도 정상 단어다."""
        body = [_ann("w", "%.1fs" % t, "%.1fs" % (t + 0.4)) for t in range(0, 100, 2)]
        payload = transcribe.parse_raw(_response(*body, _ann("yeah", "95.0s", "95.3s")),
                                       audio_secs=1700.0)
        self.assertIn("yeah", [w["text"] for w in payload["words"]])
        self.assertNotIn("misplaced_words", payload)


class ReconcileOrderTests(unittest.TestCase):
    def test_chunks_are_joined_by_time_not_index(self) -> None:
        """이어 받기 청크는 번호가 크지만 시각으로는 원래 청크 바로 뒤다."""
        first = {"chunk_index": 0, "chunk_start": 0.0, "chunk_end": 200.0,
                 "words": _spoken(0, 200)}
        tail = {"chunk_index": 3, "chunk_start": 190.0, "chunk_end": 600.0,
                "words": _spoken(190, 600)}
        later = {"chunk_index": 1, "chunk_start": 590.0, "chunk_end": 900.0,
                 "words": _spoken(590, 900)}
        merged = speakers.reconcile_chunks([later, tail, first])
        starts = [w["start"] for w in merged["words"]] if isinstance(merged, dict) else \
            [w["start"] for w in merged]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(starts), len(set(starts)))


class ContinuationPipelineTests(unittest.TestCase):
    """잘린 청크는 남은 꼬리만 새 청크로 이어 받는다. Gemini·ffmpeg 호출 없음."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "vid"
        self.ledger = self.root / "usage.json"
        chunk = self.bundle / "raw/audio/chunk-000.mp3"
        chunk.parent.mkdir(parents=True, exist_ok=True)
        chunk.write_bytes(b"fake-audio")
        (self.bundle / "raw/source.m4a").write_bytes(b"fake-source")
        _write_json(self.bundle / "raw/captions.json",
                    {"language": "en", "original": True, "cues": _cues(0, 600)})
        self.job = {
            "schema_version": 1, "video_id": "vid",
            "input": {"source": "u", "fingerprint": "sha256:x"},
            "config": {"chunk_max_secs": 1790.0, "overlap_secs": 10.0,
                       "language_codes": None},
            "status": "planned",
            "chunks": [{"index": 0, "start": 0.0, "end": 600.0,
                        "path": "raw/audio/chunk-000.mp3", "status": "planned",
                        "attempts": 0, "transcript_path": "raw/transcripts/chunk-000.json",
                        "error": None}],
        }
        self.extracted: list[dict] = []

        def fake_extract(_source, bundle_root, chunks):
            for item in chunks:
                self.extracted.append(dict(item))
                path = Path(bundle_root) / item["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fake-tail")

        self.patches = [
            mock.patch.object(pipeline.audio, "source_audio",
                              return_value=self.bundle / "raw/source.m4a"),
            mock.patch.object(pipeline.audio, "extract_chunks", side_effect=fake_extract),
            # 가짜 오디오라 무음을 잴 수 없다. 전부 소리가 난 것으로 둔다.
            mock.patch.object(pipeline.coverage, "silent_spans", return_value=[]),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def _run(self, transcriber) -> dict:
        return pipeline.stage_transcribe(
            self.bundle, self.job, ledger=self.ledger, api_key="k",
            daily_limit=25, rpm_limit=None, request_interval=0.0,
            transcriber=transcriber)

    @staticmethod
    def _local(words: list[dict], offset: float) -> dict:
        shifted = [{**w, "start": round(w["start"] - offset, 3),
                    "end": round(w["end"] - offset, 3)} for w in words]
        return {"source": "gemini", "model": "fake", "language_codes": None,
                "video_id": None, "words": shifted}

    def test_truncated_chunk_gets_a_continuation_in_the_same_run(self) -> None:
        calls: list[str] = []

        def transcriber(path: str, _langs: str) -> dict:
            name = Path(path).name
            calls.append(name)
            if name == "chunk-000.mp3":
                return self._local(_spoken(0, 200), 0.0)  # 200초에서 멈춤
            start = self.extracted[-1]["start"]
            return self._local(_spoken(start, 600), start)

        job = self._run(transcriber)
        self.assertEqual(calls, ["chunk-000.mp3", "chunk-001.mp3"])
        self.assertEqual(job["status"], "complete")
        tail = next(c for c in job["chunks"] if c["index"] == 1)
        self.assertEqual(tail["continues"], 0)
        self.assertAlmostEqual(tail["end"], 600.0)
        self.assertLess(tail["start"], 200.0)  # 겹침을 두고 시작
        parent = _read_json(self.bundle / "raw/transcripts/chunk-000.json")
        self.assertEqual(parent["coverage"]["verdict"], "missing")
        self.assertLess(parent["chunk_end"], 201.0)  # 겹침 경계는 실제로 덮은 곳
        child = _read_json(self.bundle / "raw/transcripts/chunk-001.json")
        self.assertEqual(child["coverage"]["verdict"], "complete")
        self.assertEqual(child["continues"], 0)

        transcripts = [_read_json(self.bundle / c["transcript_path"]) for c in job["chunks"]]
        merged = speakers.reconcile_chunks(transcripts)
        words = merged["words"] if isinstance(merged, dict) else merged
        starts = [w["start"] for w in words]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(starts), len(set(starts)))  # 겹침 구간 중복 없음
        self.assertGreater(max(w["end"] for w in words), 590.0)

    def test_hole_asked_twice_is_reported_not_retried(self) -> None:
        """이어 받기도 0단어면 같은 구간을 또 묻지 않는다. 완료로 숨기지도 않는다."""
        def transcriber(path: str, _langs: str) -> dict:
            if Path(path).name == "chunk-000.mp3":
                return self._local(_spoken(0, 200), 0.0)
            raise transcribe.EmptyTranscriptionError("word_info가 없습니다")

        job = self._run(transcriber)
        self.assertEqual(len(job["chunks"]), 2)
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["coverage_gaps"][0]["chunk_index"], 1)

    def test_middle_hole_cuts_the_chunk_and_reasks_the_rest(self) -> None:
        """중간 구멍: 구멍 뒤 단어는 덜어 내고, 구멍부터 끝까지 다시 받는다."""
        def transcriber(path: str, _langs: str) -> dict:
            if Path(path).name == "chunk-000.mp3":
                return self._local(_spoken(0, 100) + _spoken(400, 600), 0.0)
            start = self.extracted[-1]["start"]
            return self._local(_spoken(start, 600), start)

        job = self._run(transcriber)
        self.assertEqual(job["status"], "complete")
        parent = _read_json(self.bundle / "raw/transcripts/chunk-000.json")
        self.assertLess(max(w["end"] for w in parent["words"]), 101)
        self.assertEqual(parent["coverage"]["dropped_after_cut"], 100)
        tail = next(c for c in job["chunks"] if c["index"] == 1)
        self.assertLess(tail["start"], 100.0)

    def test_empty_original_chunk_is_still_a_failure(self) -> None:
        def transcriber(_path: str, _langs: str) -> dict:
            raise transcribe.EmptyTranscriptionError("word_info가 없습니다")

        with self.assertRaises(pipeline.StageError):
            self._run(transcriber)
        self.assertEqual(self.job["chunks"][0]["status"], "failed")

    def test_continuations_are_capped(self) -> None:
        """매번 조금씩만 받아적어도 호출 수에 상한이 있고, 남은 구간은 숨기지 않는다."""
        def transcriber(path: str, _langs: str) -> dict:
            if Path(path).name == "chunk-000.mp3":
                return self._local(_spoken(0, 100), 0.0)
            start = self.extracted[-1]["start"]
            return self._local(_spoken(start, start + 60), start)

        job = self._run(transcriber)
        tails = [c for c in job["chunks"] if c.get("continues") == 0]
        self.assertEqual(len(tails), coverage.MAX_CONTINUATIONS)
        self.assertEqual(job["status"], "partial")
        self.assertTrue(job["coverage_gaps"])

    def test_missing_source_audio_leaves_a_visible_gap(self) -> None:
        def transcriber(_path: str, _langs: str) -> dict:
            return self._local(_spoken(0, 200), 0.0)

        with mock.patch.object(pipeline.audio, "source_audio", return_value=None):
            job = self._run(transcriber)
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["coverage_gaps"][0]["chunk_index"], 0)
        self.assertEqual(len(job["chunks"]), 1)

    def test_old_complete_chunk_without_coverage_is_audited(self) -> None:
        """판정이 없던 시절에 완료된 청크도 다시 등록하면 고쳐진다."""
        _write_json(self.bundle / "raw/transcripts/chunk-000.json",
                    {"video_id": "vid", "chunk_index": 0, "chunk_start": 0.0,
                     "chunk_end": 600.0, "words": _spoken(0, 200)})
        self.job["chunks"][0]["status"] = "complete"
        calls: list[str] = []

        def transcriber(path: str, _langs: str) -> dict:
            calls.append(Path(path).name)
            start = self.extracted[-1]["start"]
            return self._local(_spoken(start, 600), start)

        job = self._run(transcriber)
        self.assertEqual(calls, ["chunk-001.mp3"])  # 원래 청크는 다시 부르지 않는다
        self.assertEqual(job["status"], "complete")
        parent = _read_json(self.bundle / "raw/transcripts/chunk-000.json")
        self.assertEqual(parent["coverage"]["verdict"], "missing")


def _word(text: str, start: float, end: float) -> dict:
    return {"text": text, "start": start, "end": end, "origin": "gemini"}


class RebaseTests(unittest.TestCase):
    """전사가 바뀌어도 자막 작업은 거절 고리에 빠지지 않고 이어 간다."""

    BASE = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1),
            _word("It", 2.0, 2.2), _word("has", 2.2, 2.4),
            _word("100", 2.4, 2.6), _word("categories.", 2.6, 3.0)]

    def _write(self, bundle: Path, words: list[dict]) -> None:
        _write_json(bundle / "derived" / "transcript.json", {"video_id": "vid", "words": words})

    def _translate_all(self, bundle: Path, text: str) -> None:
        packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
        result = subtitle.apply_response(bundle, video_id="vid", phase="terms",
                                         fingerprint=packet["fingerprint"], text="")
        subtitle.apply_response(bundle, video_id="vid", phase="translate",
                                fingerprint=result["next"]["fingerprint"], text=text)

    def test_appended_sentences_continue_without_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "vid"
            self._write(bundle, self.BASE)
            self._translate_all(bundle, "1|안녕 세상아.\n2|그것은 100개 범주가 있습니다.")
            old = subtitle.load_state(bundle, "ko")
            self.assertTrue(old["lines"])

            # 끊긴 전사를 이어 받아 문장이 뒤에 더 생겼다.
            self._write(bundle, self.BASE + [_word("Goodbye", 5.0, 5.4),
                                             _word("everyone.", 5.5, 6.0)])
            packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
            indexed = subtitle.index_sentences(bundle)
            self.assertEqual(packet["fingerprint"], indexed.fingerprint)
            self.assertEqual(packet["phase"], "translate")
            result = subtitle.apply_response(bundle, video_id="vid", phase="translate",
                                             fingerprint=packet["fingerprint"],
                                             text="3|모두 안녕히 가세요.")
            self.assertIn(3, result["accepted"])

            state = subtitle.load_state(bundle, "ko")
            self.assertEqual(state["sentences_fingerprint"], indexed.fingerprint)
            for key, line in old["lines"].items():  # 옛 번역은 그대로
                self.assertEqual(state["lines"][key]["ko"], line["ko"])
            self.assertEqual(state["rebases"][-1]["kept_lines"], len(old["lines"]))

    def test_changed_sentence_drops_only_its_own_translation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "vid"
            self._write(bundle, self.BASE)
            self._translate_all(bundle, "1|안녕 세상아.\n2|그것은 100개 범주가 있습니다.")
            first_key = subtitle.index_sentences(bundle).sentences[0]["key"]

            changed = self.BASE[:4] + [_word("200", 2.4, 2.6), _word("categories.", 2.6, 3.0)]
            self._write(bundle, changed)
            packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
            state = subtitle.load_state(bundle, "ko")
            self.assertEqual(list(state["lines"]), [first_key])
            self.assertEqual(state["rebases"][-1]["dropped_missing"], 1)
            # 키를 잃은 번역은 지우지 않고 숨긴다 (CONTRACT §16).
            self.assertEqual(len(state["orphaned_lines"]), 1)
            self.assertEqual(packet["phase"], "translate")

    def test_merge_group_losing_a_member_is_invalidated(self) -> None:
        """실측: 머리 줄은 살아남고 구성원만 바뀌어 같은 내용이 두 번 떴다."""
        words = [_word("My", 0.0, 0.2), _word("team", 0.2, 0.4), _word("would", 0.4, 0.6),
                 _word("create", 0.6, 0.8), _word("the", 0.8, 1.0), _word("neural", 1.0, 1.2),
                 _word("networks", 1.2, 1.4), _word("that", 1.4, 1.6),
                 _word("create", 3.0, 3.2), _word("these", 3.2, 3.4),
                 _word("predictions.", 3.4, 3.7)]
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "vid"
            self._write(bundle, words)
            self._translate_all(bundle, "1|우리 팀은 신경망을 만들 예정이었습니다.\n2|=")
            state = subtitle.load_state(bundle, "ko")
            head = subtitle.index_sentences(bundle).sentences[0]["key"]
            self.assertTrue(any(l.get("merged_into") == head for l in state["lines"].values()))

            self._write(bundle, words[:-1] + [_word("outputs.", 3.4, 3.7)])
            indexed = subtitle.index_sentences(bundle)
            self.assertEqual(indexed.sentences[0]["key"], head)  # 머리 키는 살아남음
            self.assertIn(head, subtitle.stale_line_keys(state["lines"], indexed))

            subtitle.build_packet(bundle, video_id="vid", lang="ko")
            state = subtitle.load_state(bundle, "ko")
            self.assertNotIn(head, state["lines"])
            self.assertEqual(state["rebases"][-1]["dropped_broken_merge"], 1)

    def test_new_evidence_is_appended_without_renumbering(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "vid"
            self._write(bundle, self.BASE)
            _write_json(bundle / "raw" / "captions.json", {"cues": [
                {"start": 0.0, "end": 1.1, "text": "Hello world"}]})
            self._translate_all(bundle, "1|안녕 세상아.\n2|그것은 100개 범주가 있습니다.")
            before_state = subtitle.load_state(bundle, "ko")
            before = before_state["evidence"]

            self._write(bundle, self.BASE + [_word("Use", 5.0, 5.2), _word("torch.", 5.2, 5.6)])
            _write_json(bundle / "raw" / "captions.json", {"cues": [
                {"start": 0.0, "end": 1.1, "text": "Hello world"},
                {"start": 5.0, "end": 5.6, "text": "Use PyTorch"}]})
            subtitle.build_packet(bundle, video_id="vid", lang="ko")
            state = subtitle.load_state(bundle, "ko")
            after = state["evidence"]
            old_ids = [s["id"] for s in before["suspects"]]
            self.assertEqual([s["id"] for s in after["suspects"][:len(old_ids)]], old_ids)
            new = after["suspects"][len(old_ids):]
            self.assertTrue(any(s["youtube"] == "PyTorch" for s in new))
            self.assertEqual(new[0]["id"], "S%d" % (len(old_ids) + 1))
            # 커서는 옛 목록 끝에 남아 용어 단계가 새 항목만 묻는다.
            self.assertEqual(state["terms_cursor"], before_state["terms_cursor"])
            self.assertFalse(state["terms_done"])


if __name__ == "__main__":
    unittest.main()
