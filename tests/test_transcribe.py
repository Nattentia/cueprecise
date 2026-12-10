"""transcribe 응답 파싱·복구 테스트. Gemini API 를 호출하지 않는다.

`transcribe.py` 는 google-genai 를 실제 호출 경로 안에서만 임포트하므로
파싱·복구 테스트는 SDK 없이도 전부 돈다.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

try:
    import transcribe
except ImportError:  # pragma: no cover - 임포트 실패는 회귀다
    transcribe = None


def annotation(text: str, start: str, end: str, speaker: str | None = "spk:0") -> dict:
    payload = {"type": "word_info", "text": text,
               "start_offset": start, "end_offset": end}
    if speaker is not None:
        payload["speaker"] = speaker
    return payload


def response(*annotations: dict) -> dict:
    return {"steps": [{"type": "model_output",
                       "content": [{"type": "text", "annotations": list(annotations)}]}]}


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class OffsetParsingTests(unittest.TestCase):
    def test_seconds_suffix_is_stripped(self) -> None:
        self.assertAlmostEqual(transcribe._offset("12.34s"), 12.34)

    def test_bare_number_is_accepted(self) -> None:
        self.assertAlmostEqual(transcribe._offset("7"), 7.0)

    def test_none_stays_none(self) -> None:
        self.assertIsNone(transcribe._offset(None))


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class WordExtractionTests(unittest.TestCase):
    def test_word_info_becomes_contract_shape(self) -> None:
        words = transcribe._extract_words(response(
            annotation("안녕하세요", "0.9s", "1.6s"),
            annotation("반갑습니다", "1.7s", "2.4s"),
        ))
        self.assertEqual(len(words), 2)
        self.assertEqual(sorted(words[0]), ["end", "speaker", "start", "text"])
        self.assertAlmostEqual(words[0]["start"], 0.9)
        self.assertEqual(words[0]["speaker"], "spk:0")

    def test_missing_speaker_is_allowed(self) -> None:
        words = transcribe._extract_words(
            response(annotation("가", "0.0s", "0.3s", speaker=None)))
        self.assertIsNone(words[0]["speaker"])

    def test_empty_text_is_dropped(self) -> None:
        words = transcribe._extract_words(response(
            annotation("  ", "0.0s", "0.3s"), annotation("가", "0.4s", "0.7s")))
        self.assertEqual([w["text"] for w in words], ["가"])

    def test_response_without_word_info_is_rejected(self) -> None:
        with self.assertRaises(transcribe.TranscriptionResultError):
            transcribe._extract_words({"steps": [
                {"type": "model_output", "content": [{"type": "text", "annotations": []}]}]})

    def test_non_object_response_is_rejected(self) -> None:
        with self.assertRaises(transcribe.TranscriptionResultError):
            transcribe._extract_words([])  # type: ignore[arg-type]

    def test_error_message_points_at_configuration(self) -> None:
        try:
            transcribe._extract_words({"steps": []})
        except transcribe.TranscriptionResultError as error:
            self.assertIn("word", str(error).lower())
        else:
            self.fail("빈 응답인데 오류가 나지 않았다")


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class TimestampRepairTests(unittest.TestCase):
    """단어 하나가 깨졌다고 청크 전체를 버리지 않는다. 실측 사례 기준.

    Gemini 가 'language' 의 end_offset 1120.3 을 120.3 으로 보냈다
    (앞자리 누락). 다음 단어 'model' 이 1120.3 에서 시작하므로 이웃으로
    정확히 복원할 수 있다.
    """

    def test_broken_end_is_restored_from_next_word(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("but", "1119.6s", "1119.8s"),
            annotation("language", "1119.8s", "120.3s"),   # end < start
            annotation("model", "1120.3s", "1120.6s"),
        ))
        broken = payload["words"][1]
        self.assertAlmostEqual(broken["start"], 1119.8)
        self.assertAlmostEqual(broken["end"], 1120.3)
        self.assertEqual(broken["timestamp_repaired"], ["end"])
        self.assertEqual(len(payload["words"]), 3, "단어를 버렸다")

    def test_repair_is_recorded_with_before_and_after(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("a", "1119.8s", "120.3s"),
            annotation("b", "1120.3s", "1120.6s"),
        ))
        record = payload["timestamp_repairs"][0]
        self.assertEqual(record["field"], "end")
        self.assertAlmostEqual(record["from"], 120.3)
        self.assertAlmostEqual(record["to"], 1120.3)

    def test_clean_response_records_no_repairs(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("가", "0.0s", "0.3s"), annotation("나", "0.4s", "0.7s")))
        self.assertNotIn("timestamp_repairs", payload)
        self.assertNotIn("timestamp_repaired", payload["words"][0])

    def test_broken_last_word_falls_back_to_duration_cap(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("가", "0.0s", "0.4s"),
            annotation("나", "10.0s", "1.0s"),   # 뒤에 이웃이 없다
        ))
        last = payload["words"][-1]
        self.assertGreaterEqual(last["end"], last["start"])
        self.assertLessEqual(last["end"] - last["start"], 1.0)

    def test_overlapping_speech_is_kept_and_sorted(self) -> None:
        """앞 단어보다 이른 start 는 손상이 아니다. 겹쳐 말한 것이다."""
        payload = transcribe.parse_raw(response(
            annotation("가", "10.0s", "10.4s"),
            annotation("나", "1.5s", "1.8s"),    # 다른 화자의 맞장구
        ))
        self.assertNotIn("timestamp_repairs", payload)
        self.assertEqual([w["text"] for w in payload["words"]], ["나", "가"])
        self.assertAlmostEqual(payload["words"][0]["start"], 1.5)

    def test_one_out_of_range_word_does_not_poison_the_rest(self) -> None:
        """이상치 하나가 뒤 단어를 전부 손상으로 만들면 안 된다.

        실측(`AMvF8VrTXWg`)에서 start=22979.7s 짜리 단어 하나 때문에 뒤따르는
        3,602단어가 전부 걸려 응답 전체가 거부됐다.
        """
        payload = transcribe.parse_raw(
            response(annotation("가", "1.0s", "1.2s"),
                     annotation("나", "999.0s", "999.2s"),   # 오디오 밖
                     annotation("다", "2.0s", "2.2s"),
                     annotation("라", "3.0s", "3.2s")),
            audio_secs=10.0)
        self.assertEqual(len(payload["timestamp_repairs"]), 2)   # 그 단어의 start/end
        repaired = [w for w in payload["words"] if "timestamp_repaired" in w]
        self.assertEqual([w["text"] for w in repaired], ["나"])
        self.assertEqual([w["text"] for w in payload["words"]], ["가", "나", "다", "라"])

    def test_range_check_is_skipped_without_a_duration(self) -> None:
        """길이를 모르면 범위로 판정하지 않는다. 없는 근거로 고치지 않는다."""
        payload = transcribe.parse_raw(response(
            annotation("가", "1.0s", "1.2s"), annotation("나", "999.0s", "999.2s")))
        self.assertNotIn("timestamp_repairs", payload)

    def test_repeated_span_is_collapsed(self) -> None:
        """모델이 같은 구간을 두 번 뱉으면 한 번만 남긴다.

        실측(`AMvF8VrTXWg`)에서 8,176단어 중 148단어가 timestamp·글자는 같고
        화자 라벨만 다른 채로 두 번 왔다.
        """
        payload = transcribe.parse_raw(response(
            annotation("가", "1.0s", "1.2s"),
            annotation("나", "1.2s", "1.5s"),
            annotation("가", "1.0s", "1.2s", speaker="spk:1"),
            annotation("나", "1.2s", "1.5s", speaker="spk:1"),
        ))
        self.assertEqual([w["text"] for w in payload["words"]], ["가", "나"])
        self.assertEqual(payload["duplicate_words_removed"], 2)
        self.assertEqual(payload["words"][0]["speaker"], "spk:0")

    def test_same_word_at_a_different_time_is_kept(self) -> None:
        """같은 말이라도 시각이 다르면 다른 발화다. 지우면 안 된다."""
        payload = transcribe.parse_raw(response(
            annotation("네", "1.0s", "1.2s"), annotation("네", "5.0s", "5.2s")))
        self.assertEqual(len(payload["words"]), 2)
        self.assertNotIn("duplicate_words_removed", payload)

    def test_missing_offsets_are_repaired_not_fatal(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("가", "0.0s", "0.4s"),
            {"type": "word_info", "text": "나", "speaker": "spk:0"},
        ))
        self.assertEqual(len(payload["words"]), 2)
        self.assertEqual(payload["words"][1]["timestamp_repaired"], ["start", "end"])

    def test_widespread_corruption_still_aborts(self) -> None:
        # 10단어 중 4건 손상. 허용치(max(3, 0.5%))를 넘으므로 중단해야 한다.
        annotations = [annotation("ok%d" % i, "%d.0s" % i, "%d.4s" % i) for i in range(6)]
        annotations += [annotation("bad%d" % i, "100.0s", "1.0s") for i in range(4)]
        with self.assertRaises(transcribe.TranscriptionResultError) as caught:
            transcribe.parse_raw(response(*annotations))
        self.assertIn("손상", str(caught.exception))

    def test_monotonic_order_holds_after_repair(self) -> None:
        payload = transcribe.parse_raw(response(
            annotation("가", "0.0s", "0.4s"),
            annotation("나", "0.4s", "0.1s"),
            annotation("다", "0.9s", "1.2s"),
        ))
        words = payload["words"]
        for previous, following in zip(words, words[1:]):
            self.assertLessEqual(previous["start"], following["start"])
            self.assertLessEqual(previous["start"], previous["end"])


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class RawRoundTripTests(unittest.TestCase):
    """저장된 응답 원문으로 호출 없이 결과를 다시 만든다."""

    def test_from_raw_rebuilds_payload_without_api(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chunk-000.raw.json"
            path.write_text(json.dumps({
                "model": transcribe.MODEL, "requested_langs": "en-US",
                "language_codes": ["en-US"],
                "response": response(annotation("hello", "0.0s", "0.5s")),
            }, ensure_ascii=False), encoding="utf-8")
            payload = transcribe.from_raw(path)
        self.assertEqual([w["text"] for w in payload["words"]], ["hello"])
        self.assertEqual(payload["language_codes"], ["en-US"])

    def test_from_raw_repairs_the_same_way(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "raw.json"
            path.write_text(json.dumps({
                "requested_langs": "auto", "language_codes": None,
                "response": response(annotation("a", "1119.8s", "120.3s"),
                                     annotation("b", "1120.3s", "1120.6s")),
            }, ensure_ascii=False), encoding="utf-8")
            payload = transcribe.from_raw(path)
        self.assertAlmostEqual(payload["words"][0]["end"], 1120.3)


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class GuardTests(unittest.TestCase):
    def test_missing_audio_file_is_rejected_before_any_call(self) -> None:
        with self.assertRaises(FileNotFoundError):
            transcribe.transcribe("존재하지-않는-파일.mp3", "auto")


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class ResponseStatusTests(unittest.TestCase):
    """끊긴 응답을 정상 전사로 쓰지 않는다."""

    def test_completed_and_legacy_responses_are_parsed(self) -> None:
        for status in (None, "completed"):
            raw = response(annotation("안녕", "0.1s", "0.4s"))
            if status is not None:
                raw["status"] = status
            self.assertEqual(len(transcribe.parse_raw(raw)["words"]), 1)

    def test_cut_short_statuses_are_rejected(self) -> None:
        for status in ("incomplete", "requires_continuation", "failed", "cancelled"):
            raw = response(annotation("안녕", "0.1s", "0.4s"))
            raw["status"] = status
            with self.subTest(status=status):
                with self.assertRaises(transcribe.TranscriptionResultError):
                    transcribe.parse_raw(raw)


@unittest.skipIf(transcribe is None, "transcribe 임포트 실패")
class ServerRequestCountTests(unittest.TestCase):
    def test_continuation_hops_are_counted(self) -> None:
        self.assertEqual(transcribe.server_requests({"continuation_ids": ["a", "b", "c"]}), 3)

    def test_missing_or_empty_ids_mean_one_request(self) -> None:
        self.assertEqual(transcribe.server_requests({}), 1)
        self.assertEqual(transcribe.server_requests({"continuation_ids": []}), 1)


try:
    import httpx2 as _httpx
    from google.genai import files as _genai_files
except ImportError:
    _httpx = None


@unittest.skipIf(transcribe is None or _httpx is None, "google-genai 3.x 없음")
class SdkRequestAccountingTests(unittest.TestCase):
    """실제 SDK 코드를 쓰고 HTTP 전송만 가짜로 바꿔 서버 요청 수를 센다."""

    def setUp(self) -> None:
        self.posts: list[dict] = []
        self.urls: list[str] = []
        self.replies: list = []
        self.tmp = tempfile.TemporaryDirectory()
        self.audio = Path(self.tmp.name) / "a.mp3"
        self.audio.write_bytes(b"\0")
        posts, urls, replies = self.posts, self.urls, self.replies

        def fake_send(client, request, **_kwargs):
            urls.append(str(request.url))
            posts.append(json.loads(request.content.decode() or "{}"))
            reply = replies.pop(0)
            if isinstance(reply, int):
                return _httpx.Response(reply, json={"error": {"code": reply}}, request=request)
            return _httpx.Response(200, json=reply, request=request)

        upload = lambda _self, file, **_k: type("F", (), {  # noqa: E731
            "uri": "https://x/files/a", "mime_type": "audio/mpeg", "name": "files/a"})()
        patches = [
            unittest.mock.patch.object(_httpx.Client, "send", fake_send),
            unittest.mock.patch.object(_genai_files.Files, "upload", upload),
            unittest.mock.patch.object(_genai_files.Files, "delete", lambda *_a, **_k: None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def hop(hop_id: str, status: str, words: list[str], token: str | None = None) -> dict:
        payload = {"id": hop_id, "status": status, "model": transcribe.MODEL,
                   "steps": [{"type": "model_output", "content": [{
                       "type": "text", "text": " ".join(words),
                       "annotations": [annotation(w, "%ds" % i, "%d.5s" % i)
                                       for i, w in enumerate(words)]}]}]}
        if token:
            payload["continuation_token"] = token
        return payload

    def test_transient_error_is_not_retried_silently(self) -> None:
        self.replies.extend([503, self.hop("h", "completed", ["a"])])
        with self.assertRaises(Exception):
            transcribe.request_raw(str(self.audio), "ko-KR", api_key="k")
        self.assertEqual(len(self.posts), 1, "SDK 가 장부 몰래 재시도했다")

    def test_continuation_hops_are_reported_as_extra_requests(self) -> None:
        self.replies.extend([self.hop("h1", "requires_continuation", ["a"], token="t"),
                             self.hop("h2", "completed", ["b"])])
        extra: list[int] = []
        raw, _codes = transcribe.request_raw(str(self.audio), "ko-KR", api_key="k",
                                             on_extra_requests=extra.append)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(extra, [1])
        self.assertEqual([w["text"] for w in transcribe.parse_raw(raw)["words"]], ["a", "b"])

    def test_request_goes_to_the_path_that_serves_the_model(self) -> None:
        # SDK 3.x 기본값 `/v1` 에는 gemini-3.5-transcribe 가 없어 404 가 났다
        # (2026-12-10 실호출). 가짜 200 응답은 이 차이를 숨기므로 경로를 못박는다.
        self.replies.append(self.hop("h", "completed", ["a"]))
        transcribe.request_raw(str(self.audio), None, api_key="k")
        self.assertEqual(len(self.urls), 1)
        self.assertTrue(self.urls[0].endswith("/v1beta/interactions"), self.urls[0])

    def test_single_request_reports_no_extra(self) -> None:
        self.replies.append(self.hop("h", "completed", ["a"]))
        extra: list[int] = []
        transcribe.request_raw(str(self.audio), None, api_key="k",
                               on_extra_requests=extra.append)
        self.assertEqual((len(self.posts), extra), (1, []))
