from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import boundaries
import locking
import mcp_server
import pipeline


def _w(text, start, dur=0.3, spk="spk:0"):
    return {"text": text, "start": start, "end": round(start + dur, 3), "speaker": spk}


# 청크 0 은 0~20초, 청크 1 은 10~30초. 겹침 10~20초를 둘이 다르게 받아적었다.
CHUNK0_WORDS = [_w("앞", 1.0), _w("문장이다.", 1.5), _w("그래서", 9.0),
                _w("해", 12.0), _w("주는", 12.3), _w("게", 12.7), _w("좋아요.", 13.2),
                _w("강원도", 16.0), _w("강릉시", 16.6), _w("다", 19.6)]
CHUNK1_WORDS = [_w("주는", 10.1), _w("해주는", 12.05), _w("게", 12.7), _w("좋아요.", 13.2),
                _w("강원도", 16.0), _w("광명시", 16.6), _w("다음", 19.6), _w("문장.", 22.0)]


class BundleFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "abcdefghijk"
        (self.bundle / "raw" / "transcripts").mkdir(parents=True)
        self.job = {
            "video_id": "abcdefghijk",
            "input": {"source": "https://www.youtube.com/watch?v=abcdefghijk"},
            "config": {"chunk_max_secs": 1200.0, "overlap_secs": 10.0, "language_codes": None},
            "status": "complete",
            "chunks": [
                {"index": 0, "start": 0.0, "end": 20.0, "status": "complete",
                 "transcript_path": "raw/transcripts/chunk-000.json"},
                {"index": 1, "start": 10.0, "end": 30.0, "status": "complete",
                 "transcript_path": "raw/transcripts/chunk-001.json"},
            ],
        }
        self._write_job()
        self._write_chunk(0, 0.0, 20.0, CHUNK0_WORDS)
        self._write_chunk(1, 10.0, 30.0, CHUNK1_WORDS)

    def tearDown(self) -> None:
        mcp_server.join_runs()
        self.tmp.cleanup()

    def _write_job(self) -> None:
        (self.bundle / "job.json").write_text(json.dumps(self.job), encoding="utf-8")

    def _write_chunk(self, index, start, end, words) -> None:
        payload = {"source": "gemini", "model": "m", "language_codes": None,
                   "video_id": "abcdefghijk", "chunk_index": index,
                   "chunk_start": start, "chunk_end": end, "words": words}
        (self.bundle / "raw" / "transcripts" / ("chunk-%03d.json" % index)).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def packet(self) -> dict:
        packet = boundaries.next_packet(self.bundle, self.job)
        self.assertIsNotNone(packet)
        return packet

    def ids(self, packet, side, *texts) -> list[str]:
        out = []
        for text in texts:
            out.append(next(w["id"] for w in packet[side]
                            if w["text"] == text and w["id"] not in out))
        return out

    def assembled_text(self) -> str:
        payload = pipeline.stage_assemble(self.bundle, self.job)
        return " ".join(w["text"] for w in payload["words"])


class PacketTests(BundleFixture):
    def test_packet_shows_both_versions_with_context(self) -> None:
        packet = self.packet()
        self.assertEqual(packet["boundary_id"], "0|1")
        self.assertEqual([w["text"] for w in packet["A"]],
                         ["해", "주는", "게", "좋아요.", "강원도", "강릉시", "다"])
        self.assertEqual(packet["B"][0]["text"], "주는")
        self.assertIn("그래서", packet["context_before"])
        self.assertEqual(packet["context_after"], "문장.")
        self.assertNotIn("_a_index", packet)

    def test_overview_counts_waiting_ready_and_decided(self) -> None:
        self.job["chunks"][1]["status"] = "running"
        self.assertEqual(boundaries.overview(self.bundle, self.job),
                         {"total": 1, "decided": 0, "ready": 0, "waiting": 1})
        self.job["chunks"][1]["status"] = "complete"
        self.assertEqual(boundaries.overview(self.bundle, self.job)["ready"], 1)
        packet = self.packet()
        boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint=packet["fingerprint"],
                         pick=" ".join(w["id"] for w in packet["A"]))
        self.assertEqual(boundaries.overview(self.bundle, self.job)["decided"], 1)
        self.assertIsNone(boundaries.next_packet(self.bundle, self.job))


class ApplyValidationTests(BundleFixture):
    def test_rejects_unknown_duplicate_and_out_of_order_ids(self) -> None:
        packet = self.packet()
        fp = packet["fingerprint"]
        for pick in ("", "A0 Z9", "A0 A0", "A6 A0"):
            with self.assertRaises(boundaries.BoundaryError, msg=pick):
                boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint=fp, pick=pick)

    def test_rejects_stale_fingerprint(self) -> None:
        with self.assertRaises(boundaries.BoundaryError):
            boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint="sha256:old",
                             pick="A0")

    def test_small_backward_step_between_versions_is_allowed(self) -> None:
        packet = self.packet()
        # A 의 "주는"(12.3) 다음에 B 의 "해주는"(12.05) 처럼 0.75초 안팎 어긋남은 받는다.
        pick = self.ids(packet, "A", "주는") + self.ids(packet, "B", "해주는")
        boundaries.apply(self.bundle, self.job, bid="0|1",
                         fingerprint=packet["fingerprint"], pick=" ".join(pick))


class AssembleTests(BundleFixture):
    def test_unreviewed_boundary_keeps_legacy_duplicates(self) -> None:
        text = self.assembled_text()
        # 기계 대조는 철자가 갈린 쪽을 둘 다 남겨 시각순으로 섞는다.
        self.assertEqual(text, "앞 문장이다. 그래서 주는 해 해주는 주는 게 좋아요. "
                               "강원도 강릉시 광명시 다 다음 문장.")

    def test_reviewed_boundary_keeps_only_picked_words(self) -> None:
        packet = self.packet()
        pick = (self.ids(packet, "A", "해", "주는", "게", "좋아요.", "강원도", "강릉시")
                + self.ids(packet, "B", "다음"))
        boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint=packet["fingerprint"],
                         pick=" ".join(pick))
        self.assertEqual(self.assembled_text(),
                         "앞 문장이다. 그래서 해 주는 게 좋아요. 강원도 강릉시 다음 문장.")
        payload = pipeline.stage_assemble(self.bundle, self.job)
        self.assertEqual(payload["speaker_mapping"]["boundaries"]["reviewed"], 1)
        self.assertNotIn("_src_chunk", payload["words"][0])

    def test_decision_goes_stale_when_a_transcript_changes(self) -> None:
        packet = self.packet()
        boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint=packet["fingerprint"],
                         pick=" ".join(w["id"] for w in packet["A"]))
        changed = CHUNK1_WORDS[:-1] + [_w("바뀐", 15.0), _w("문장.", 22.0)]
        self._write_chunk(1, 10.0, 30.0, changed)
        self.assertEqual(boundaries.overview(self.bundle, self.job)["ready"], 1)
        self.assertIn("해주는", self.assembled_text())  # 낡은 결정은 쓰지 않는다


class EditAndInsertTests(BundleFixture):
    def test_agent_can_fix_a_word_and_fill_a_missing_one(self) -> None:
        packet = self.packet()
        a = self.ids(packet, "A", "해", "주는", "게", "좋아요.", "강원도", "강릉시")
        pick = a[:4] + [a[4], a[5] + "=강릉시,"] + ["+그리고"] + self.ids(packet, "B", "다음")
        decision = boundaries.apply(self.bundle, self.job, bid="0|1",
                                    fingerprint=packet["fingerprint"], pick=" ".join(pick))
        self.assertIn("강릉시, 그리고 다음", decision["text"])
        payload = pipeline.stage_assemble(self.bundle, self.job)
        text = " ".join(w["text"] for w in payload["words"])
        self.assertEqual(text, "앞 문장이다. 그래서 해 주는 게 좋아요. 강원도 강릉시, 그리고 다음 문장.")
        inserted = next(w for w in payload["words"] if w["text"] == "그리고")
        self.assertEqual(inserted["agent"], "insert")
        self.assertGreaterEqual(inserted["start"], 16.9)   # 강릉시 끝 뒤
        self.assertLessEqual(inserted["end"], 19.6)        # 다음 시작 앞
        self.assertEqual(inserted["speaker_raw"], "spk:0")
        fixed = next(w for w in payload["words"] if w["text"] == "강릉시,")
        self.assertEqual((fixed["agent"], fixed["start"]), ("edit", 16.6))

    def test_new_words_are_capped_and_need_one_picked_word(self) -> None:
        packet = self.packet()
        fp = packet["fingerprint"]
        too_many = " ".join(["A0"] + ["+말"] * (boundaries.MAX_NEW_WORDS + 1))
        for pick in (too_many, "+말 +만", "+", "A0=", "A99"):
            with self.assertRaises(boundaries.BoundaryError, msg=pick):
                boundaries.apply(self.bundle, self.job, bid="0|1", fingerprint=fp, pick=pick)

    def test_packet_carries_captions_for_the_window(self) -> None:
        (self.bundle / "raw" / "captions.json").write_text(json.dumps(
            {"cues": [{"start": 11.0, "end": 14.0, "text": "해 주는 게 좋아요"},
                      {"start": 40.0, "end": 41.0, "text": "먼 자막"}]}, ensure_ascii=False),
            encoding="utf-8")
        self.assertEqual(self.packet()["captions"], "해 주는 게 좋아요")

    def test_translated_captions_are_not_shown_as_evidence(self) -> None:
        (self.bundle / "raw" / "captions.json").write_text(json.dumps(
            {"original": False, "cues": [{"start": 11.0, "end": 14.0, "text": "translated"}]}),
            encoding="utf-8")
        self.assertEqual(self.packet()["captions"], "")


class McpFlowTests(BundleFixture):
    def test_register_runs_in_background_and_answers_at_once(self) -> None:
        release = threading.Event()
        started = threading.Event()

        def slow_run(*args, **kwargs):
            started.set()
            release.wait(5)
            return {"ok": True}

        with mock.patch.object(mcp_server.pipeline, "run", side_effect=slow_run) as run:
            reply = mcp_server.tool_register(self.root, url="abcdefghijk")
            self.assertTrue(reply["background"])
            self.assertTrue(started.wait(5))
            again = mcp_server.tool_register(self.root, url="abcdefghijk")
            self.assertTrue(again["already_running"])
            self.assertEqual(mcp_server.tool_status(self.root, video_id="abcdefghijk")
                             ["run"]["state"], "running")
            release.set()
            mcp_server.join_runs()
        self.assertEqual(run.call_count, 1)
        self.assertIsNotNone(run.call_args.kwargs["before_assemble"])

    def test_wait_true_keeps_the_old_blocking_behaviour(self) -> None:
        with mock.patch.object(mcp_server.pipeline, "run", return_value={"ok": 1}) as run:
            reply = mcp_server.tool_register(self.root, url="abcdefghijk", wait=True)
        self.assertEqual(reply, {"ok": 1})
        self.assertNotIn("before_assemble", run.call_args.kwargs)

    def test_boundary_tool_returns_ready_packet(self) -> None:
        reply = mcp_server.tool_boundary(self.root, video_id="abcdefghijk", wait_secs=0)
        self.assertEqual(reply["packet"]["boundary_id"], "0|1")
        self.assertIn("instructions", reply)

    def test_await_boundaries_does_not_wait_when_nobody_reviews(self) -> None:
        state = {"engaged": False}
        with mock.patch.object(mcp_server, "BOUNDARY_WAIT_SECS", 30.0):
            mcp_server._await_boundaries(self.bundle, state)
        self.assertTrue(state["assembled"])
        self.assertNotIn("boundary_wait_timed_out", state)

    def test_await_boundaries_gives_up_after_the_limit(self) -> None:
        state = {"engaged": True}
        with mock.patch.object(mcp_server, "BOUNDARY_WAIT_SECS", 0.05), \
             mock.patch.object(mcp_server, "BOUNDARY_POLL_SECS", 0.01):
            mcp_server._await_boundaries(self.bundle, state)
        self.assertTrue(state["boundary_wait_timed_out"])

    def test_set_boundary_after_the_run_rebuilds_the_transcript(self) -> None:
        (self.bundle / "derived").mkdir()
        (self.bundle / "derived" / "transcript.json").write_text("{}", encoding="utf-8")
        packet = mcp_server.tool_boundary(self.root, video_id="abcdefghijk",
                                          wait_secs=0)["packet"]
        with mock.patch.object(mcp_server.pipeline, "run", return_value={}) as run:
            reply = mcp_server.tool_set_boundary(
                self.root, video_id="abcdefghijk", boundary_id="0|1",
                fingerprint=packet["fingerprint"],
                pick=" ".join(w["id"] for w in packet["A"]))
        self.assertTrue(reply["reassembled"])
        self.assertEqual(run.call_args.kwargs["stages"], mcp_server.REFRESH_STAGES)

    def test_decision_arriving_during_the_refresh_gets_its_own_refresh(self) -> None:
        packet = mcp_server.tool_boundary(self.root, video_id="abcdefghijk",
                                          wait_secs=0)["packet"]
        calls: list[tuple[str, ...] | None] = []

        def fake_run(*args, **kwargs):
            calls.append(kwargs.get("stages"))
            if kwargs.get("before_assemble"):
                kwargs["before_assemble"](self.bundle)
                state = mcp_server._active_run(self.bundle)
                state["reassemble"] = True          # 결정이 assemble 뒤에 들어왔다
            elif len(calls) == 2:
                # 첫 다시 만들기 도중에 또 결정이 들어온다.
                mcp_server.tool_set_boundary(
                    self.root, video_id="abcdefghijk", boundary_id="0|1",
                    fingerprint=packet["fingerprint"],
                    pick=" ".join(w["id"] for w in packet["A"]))
            return {}

        with mock.patch.object(mcp_server.pipeline, "run", side_effect=fake_run):
            mcp_server.tool_register(self.root, url="abcdefghijk")
            mcp_server.join_runs()
        self.assertEqual(calls[1:], [mcp_server.REFRESH_STAGES] * 2)

    def test_replace_retries_while_a_reader_holds_the_file(self) -> None:
        target, tmp = self.root / "x.json", self.root / "x.json.tmp"
        target.write_text("old", encoding="utf-8")
        tmp.write_text("new", encoding="utf-8")
        real = Path.replace
        failures = iter([PermissionError("busy"), PermissionError("busy")])

        def flaky(self_, other):
            error = next(failures, None)
            if error is not None:
                raise error
            return real(self_, other)

        with mock.patch.object(Path, "replace", flaky):
            locking.replace_file(tmp, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "new")

    def test_set_boundary_reports_bad_pick_as_tool_error(self) -> None:
        packet = mcp_server.tool_boundary(self.root, video_id="abcdefghijk",
                                          wait_secs=0)["packet"]
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.tool_set_boundary(self.root, video_id="abcdefghijk", boundary_id="0|1",
                                         fingerprint=packet["fingerprint"], pick="A0 A0")


if __name__ == "__main__":
    unittest.main()
