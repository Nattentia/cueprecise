"""뷰어(viewer.py) 테스트. 브라우저 없이, urllib 로 실제 소켓만 연다."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import mcp_server
import subtitle
import viewer


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _word(text: str, start: float, end: float) -> dict:
    return {"text": text, "start": start, "end": end}


class ViewerPayloadTests(unittest.TestCase):
    def _bundle(self, root: Path) -> Path:
        bundle = root / "vid"
        words = [
            _word("Well,", 0.0, 0.3), _word("this", 0.31, 0.5), _word("works.", 0.5, 0.8),
            _word("It", 2.0, 2.2), _word("has", 2.2, 2.4),
            _word("100", 2.4, 2.6), _word("categories.", 2.6, 3.0),
        ]
        _write_json(bundle / "derived" / "transcript.json",
                   {"video_id": "vid", "words": words})
        return bundle

    def test_no_transcript_raises(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(subtitle.SubtitleError):
                subtitle.viewer_payload(Path(directory) / "missing", "ko")

    def test_untranslated_bundle_is_all_pending(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = self._bundle(Path(directory))
            payload = subtitle.viewer_payload(bundle, "ko")
            self.assertEqual(len(payload["sentences"]), 2)
            self.assertTrue(all(s["state"] == "pending" for s in payload["sentences"]))
            self.assertTrue(all(s["ko"] is None for s in payload["sentences"]))
            self.assertFalse(payload["complete"])

    def test_segments_follow_breath_times(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = self._bundle(Path(directory))
            packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
            subtitle.apply_response(bundle, video_id="vid", phase="terms",
                                    fingerprint=packet["fingerprint"], text="")
            packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
            self.assertEqual(packet["phase"], "translate")
            subtitle.apply_response(
                bundle, video_id="vid", phase="translate", fingerprint=packet["fingerprint"],
                text="1|이건 /1 됩니다.\n2|그것은 100개 범주가 있습니다.")
            payload = subtitle.viewer_payload(bundle, "ko")
            first = payload["sentences"][0]
            self.assertEqual(first["ko"], "이건 됩니다.")
            self.assertIsNotNone(first["segments"])
            self.assertEqual(len(first["segments"]), 2)
            # 숨 지점(0.31s)이 두 조각의 경계 시각이어야 한다.
            self.assertAlmostEqual(first["segments"][0]["end"], first["breaths"][0])
            self.assertAlmostEqual(first["segments"][1]["start"], first["breaths"][0])
            self.assertEqual(first["segments"][0]["start"], first["start"])
            self.assertEqual(first["segments"][-1]["end"], first["end"])

    def test_lost_key_is_excluded_and_uncertain_included(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = self._bundle(Path(directory))
            packet = subtitle.build_packet(bundle, video_id="vid", lang="ko")
            subtitle.apply_response(bundle, video_id="vid", phase="terms",
                                    fingerprint=packet["fingerprint"], text="T1|Well|?|-|-|-")
            state = subtitle.load_state(bundle, "ko")
            self.assertEqual(state["terms"][0]["status"], "uncertain")
            # 전사를 바꿔 문장 키를 하나 잃게 만든다.
            words = subtitle._load_words(bundle)
            words[0] = _word("Hmm,", 0.0, 0.3)
            _write_json(bundle / "derived" / "transcript.json",
                       {"video_id": "vid", "words": words})
            payload = subtitle.viewer_payload(bundle, "ko")
            self.assertEqual(len(payload["sentences"]), 2)  # 잃은 키는 안 보인다.
            self.assertEqual(payload["terms"][0]["status"], "uncertain")


class _ServerFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "AAAAAAAAAAA"
        words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
        _write_json(self.bundle / "derived" / "transcript.json",
                   {"video_id": "AAAAAAAAAAA", "words": words})
        self.base_url, reason = viewer.ensure_server(self.root)
        self.assertIsNone(reason)
        self.assertIsNotNone(self.base_url)

    def tearDown(self) -> None:
        viewer.stop_server()
        self.tmp.cleanup()

    def _get(self, path: str, *, host: str | None = None):
        url = self.base_url + path
        request = urllib.request.Request(url, method="GET")
        if host is not None:
            request.add_header("Host", host)
        return urllib.request.urlopen(request, timeout=5)

    def _status(self, path: str, *, host: str | None = None, method: str = "GET") -> int:
        url = self.base_url + path
        request = urllib.request.Request(url, method=method)
        if host is not None:
            request.add_header("Host", host)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code


class ServerTests(_ServerFixture):
    def test_index_page_serves_html_with_only_iframe_api_external_script(self) -> None:
        with self._get("/") as response:
            self.assertEqual(response.status, 200)
            body = response.read().decode("utf-8")
        self.assertIn("<html", body)
        srcs = [line for line in body.splitlines() if "<script src=" in line]
        self.assertEqual(len(srcs), 1)
        self.assertIn("youtube.com/iframe_api", srcs[0])

    def test_api_subtitle_ok(self) -> None:
        with self._get("/api/subtitle?v=AAAAAAAAAAA&lang=ko") as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["video_id"], "AAAAAAAAAAA")
        self.assertEqual(len(payload["sentences"]), 1)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_invalid_video_id_is_400(self) -> None:
        self.assertEqual(self._status("/api/subtitle?v=short&lang=ko"), 400)

    def test_path_traversal_video_id_is_400(self) -> None:
        self.assertEqual(self._status("/api/subtitle?v=" + "..%2f..%2f..%2fetc" + "&lang=ko"), 400)

    def test_bad_host_header_is_403(self) -> None:
        self.assertEqual(self._status("/", host="evil.example.com"), 403)

    def test_post_is_405(self) -> None:
        self.assertEqual(self._status("/", method="POST"), 405)

    def test_health(self) -> None:
        with self._get("/__cueprecise/health") as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["app"], "cueprecise-viewer")
        self.assertIn("bundle_root_hash", payload)

    def test_ensure_server_reuses_address_for_same_bundle_root(self) -> None:
        url_again, reason = viewer.ensure_server(self.root)
        self.assertIsNone(reason)
        self.assertEqual(url_again, self.base_url)


class McpServerViewerUrlTests(unittest.TestCase):
    """viewer_url 이 채워지는지 확인한다 — 실제 서버는 mock 으로 대신한다."""

    def test_viewer_url_injected_without_starting_a_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = bundle_root / "AAAAAAAAAAA"
            words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
            _write_json(bundle / "derived" / "transcript.json",
                       {"video_id": "AAAAAAAAAAA", "words": words})
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=("http://127.0.0.1:9999", None)) as ensure:
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
                ensure.assert_called_once()
            self.assertEqual(result["viewer_url"], "http://127.0.0.1:9999/?v=AAAAAAAAAAA")

    def test_viewer_url_none_when_server_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = bundle_root / "AAAAAAAAAAA"
            words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
            _write_json(bundle / "derived" / "transcript.json",
                       {"video_id": "AAAAAAAAAAA", "words": words})
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "포트를 못 열었다")):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertIsNone(result["viewer_url"])


class SubtitleEmbedGateTests(unittest.TestCase):
    """실측(tr-CUpw--ck, 106분): 재생이 막힌 영상을 다 전사·번역한 뒤에야 알았다.

    자막의 유일한 산출 용도는 뷰어 재생이므로, 아직 시작하지 않은 자막 작업은
    `playable_in_embed: false` 면 기본으로 거절한다. 이미 시작한 작업은 이미
    쓴 비용이므로 막지 않는다.
    """

    def _bundle(self, root: Path) -> Path:
        bundle = root / "AAAAAAAAAAA"
        words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
        _write_json(bundle / "derived" / "transcript.json",
                   {"video_id": "AAAAAAAAAAA", "words": words})
        return bundle

    def _write_metadata(self, bundle: Path, playable: bool) -> None:
        _write_json(bundle / "raw" / "metadata.json",
                   {"video_id": "AAAAAAAAAAA", "playable_in_embed": playable})

    def test_blocks_fresh_subtitle_work_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = self._bundle(bundle_root)
            self._write_metadata(bundle, False)
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "무시")):
                with self.assertRaises(mcp_server.ToolError) as caught:
                    mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertIn("cueprecise_subtitle", str(caught.exception))
            self.assertIn("allow_blocked_embed", str(caught.exception))
            self.assertFalse((bundle / "translations" / "ko.json").exists(),
                             "차단됐는데 상태 파일을 만들었다")

    def test_allow_blocked_embed_forces_it_through(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = self._bundle(bundle_root)
            self._write_metadata(bundle, False)
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "무시")):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA",
                                                  allow_blocked_embed=True)
            self.assertEqual(result["embed_notice"], mcp_server.pipeline.EMBED_BLOCKED_NOTICE)
            self.assertTrue((bundle / "translations" / "ko.json").exists())

    def test_unknown_playability_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            self._bundle(bundle_root)  # metadata.json 없음 -> 판정 불가
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "무시")):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertNotIn("embed_notice", result)

    def test_playable_true_never_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = self._bundle(bundle_root)
            self._write_metadata(bundle, True)
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "무시")):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertNotIn("embed_notice", result)

    def test_already_started_work_is_not_blocked_but_gets_notice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = self._bundle(bundle_root)
            self._write_metadata(bundle, False)
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "무시")):
                # 강제로 한 번 시작해 translations/ko.json 을 만들어 둔다
                # (이미 만들어진 tr-CUpw--ck 번들과 같은 상태).
                mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA",
                                         allow_blocked_embed=True)
                # 이후에는 allow_blocked_embed 없이도 막히지 않는다.
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertEqual(result["embed_notice"], mcp_server.pipeline.EMBED_BLOCKED_NOTICE)

    def test_blocked_overlay_mentions_extension_and_mcp_tools(self) -> None:
        html = viewer.PAGE_HTML
        start = html.index('id="blocked"')
        end = html.index("</div>", html.index("ytLink", start))
        block = html[start:end]
        self.assertIn("확장 프로그램", block)
        self.assertIn("CuePrecise MCP", block)


@unittest.skipUnless(shutil.which("node"), "node 가 없다")
class CueLayoutTests(unittest.TestCase):
    """화면 큐 배치. 페이지의 JS 를 그대로 떼어 node 로 돌린다(글자 폭만 어림한다)."""

    def _run(self, expression: str):
        html = viewer.PAGE_HTML
        layout = html[html.index("function wrapToLines("):html.index("function wordsInRange(")]
        script = ("const MAX_LINES = 2, MIN_CUE = 1.5, cap = { maxPx: 28 };\n"
                  "function textPx(text) { return text.length; }\n" + layout +
                  "\nconsole.log(JSON.stringify(" + expression + "));")
        done = subprocess.run([shutil.which("node"), "-"], input=script, capture_output=True,
                              text=True, encoding="utf-8", timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def _layout(self, *texts: str) -> list:
        pieces = [{"text": text, "start": i, "end": i + 1} for i, text in enumerate(texts)]
        return [cue["lines"] for cue in self._run(f"layoutPieces({json.dumps(pieces)}, cap)")]

    def _arrange(self, *cues: tuple) -> list:
        items = [{"lines": [text], "start": start, "end": end, "speaker": speaker, "solo": True}
                 for text, start, end, speaker in cues]
        return self._run(f"arrangeCues({json.dumps(items)}, cap)")

    def test_countdown_shows_one_number_at_a_time(self) -> None:
        self.assertEqual(self._layout("10초 전, 10", "9초", "8초"), [["10초 전, 10"], ["9초"], ["8초"]])
        self.assertEqual(self._layout("3", "2", "1"), [["3"], ["2"], ["1"]])

    def test_other_short_pieces_are_still_joined(self) -> None:
        self.assertEqual(self._layout("네,", "맞습니다"), [["네, 맞습니다"]])
        self.assertEqual(self._layout("무려", "5"), [["무려 5"]])

    def test_short_exchange_becomes_two_lines_and_reply_waits_for_its_speaker(self) -> None:
        cues = self._arrange(("구조팀.", 10.0, 10.7, "a"), ("Go입니다.", 11.5, 11.8, "b"),
                             ("다음 말입니다", 20.0, 23.0, "a"))
        self.assertEqual([cue["lines"] for cue in cues], [["- 구조팀.", "- Go입니다."], ["다음 말입니다"]])
        self.assertEqual(cues[0]["reveal"], 11.5)
        self.assertEqual(cues[0]["end"], 13.0)

    def test_reply_keeps_reading_time_when_the_next_cue_follows(self) -> None:
        cue = self._arrange(("준비됐나요?", 10.0, 11.0, "a"), ("네.", 11.2, 11.4, "b"),
                            ("그럼 시작합니다", 11.5, 14.0, "a"))[0]
        self.assertAlmostEqual(cue["reveal"], 11.49 - 0.8)
        self.assertLess(cue["end"], 11.5)

    def test_exchange_is_not_joined_without_two_known_speakers_or_when_far_or_long(self) -> None:
        for first, second in ((("가", 0, 1, "a"), ("나", 1.2, 2, "a")),
                              (("가", 0, 1, None), ("나", 1.2, 2, "b")),
                              (("가", 0, 1, "a"), ("나", 3, 4, "b")),
                              (("가", 0, 1.8, "a"), ("나", 2, 3.9, "b")),
                              (("가", 0, 4, "a"), ("나", 4.2, 5, "b"))):
            with self.subTest(first=first, second=second):
                self.assertEqual(len(self._arrange(first, second)), 2)


class PseudoFullscreenFallbackTests(unittest.TestCase):
    """Bug 2: 인앱 브라우저 패널처럼 Fullscreen API 가 없거나 거부될 때의 대체 동작."""

    def test_page_html_has_pseudo_fullscreen_css_and_class_toggles(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn("#theater.pseudo-fs", html)
        self.assertIn("pseudo-fs-active", html)
        self.assertIn("classList.add(\"pseudo-fs\")", html)
        self.assertIn("classList.remove(\"pseudo-fs\")", html)

    def test_page_html_falls_back_on_missing_or_rejected_fullscreen(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn("fullscreenEnabled", html)
        self.assertIn("webkitRequestFullscreen", html)
        self.assertIn("enterPseudoFullscreen", html)
        self.assertIn("exitPseudoFullscreen", html)
        # requestFullscreen()의 거부된 프라미스도 대체로 이어져야 한다.
        self.assertIn(".catch(() => { enterPseudoFullscreen(); })", html)

    def test_page_html_treats_pseudo_fullscreen_like_real_fullscreen(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn("function isFullscreenish()", html)
        # idle-fade, 재배치(rebuildDisplay/placeCueLayer), 버튼 상태 모두 의사
        # 전체화면을 실제 전체화면과 동등하게 다뤄야 한다.
        self.assertIn("if (isFullscreenish())", html)
        self.assertIn("function updateFsBtn()", html)
        self.assertIn("rebuildDisplay(); placeCueLayer(); updateFsBtn();", html)

    def test_page_html_has_open_in_browser_escape_hatch(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn('id="openBrowserBtn"', html)
        self.assertIn("브라우저에서 열기", html)
        self.assertIn('window.open(location.href, "_blank", "noopener")', html)

    def test_page_html_escape_key_exits_pseudo_fullscreen(self) -> None:
        html = viewer.PAGE_HTML
        start = html.index('key === "escape"')
        end = html.index("}", html.index("}", start) + 1)
        block = html[start:end]
        self.assertIn("exitPseudoFullscreen", block)


class ViewerUrlBrowserNoteTests(unittest.TestCase):
    """Bug 2 연장: viewer_url 이 있으면 인앱 패널이 아니라 기본 브라우저로 열라고 안내한다."""

    def test_instructions_mention_default_browser_when_viewer_url_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = bundle_root / "AAAAAAAAAAA"
            words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
            _write_json(bundle / "derived" / "transcript.json",
                       {"video_id": "AAAAAAAAAAA", "words": words})
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=("http://127.0.0.1:9999", None)):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertIn("기본 웹 브라우저", result["instructions"])

    def test_instructions_unchanged_when_viewer_url_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_root = Path(directory)
            bundle = bundle_root / "AAAAAAAAAAA"
            words = [_word("Hello", 0.0, 0.5), _word("world.", 0.6, 1.1)]
            _write_json(bundle / "derived" / "transcript.json",
                       {"video_id": "AAAAAAAAAAA", "words": words})
            with mock.patch.object(mcp_server.viewer, "ensure_server",
                                   return_value=(None, "포트를 못 열었다")):
                result = mcp_server.tool_subtitle(bundle_root, video_id="AAAAAAAAAAA")
            self.assertNotIn("기본 웹 브라우저", result["instructions"])


class TermExplanationEmptyStateTests(unittest.TestCase):
    """터미널(용어) 탭: 용어 해설을 켰는데 short 가 전부 없으면 안내를 보여준다."""

    def test_page_html_shows_notice_when_no_explainable_short(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn("이 영상에는 표시할 용어 해설이 없습니다", html)
        self.assertIn("function explainableTermCount()", html)
        self.assertIn("prefs.terms && !explainableTermCount()", html)

    def test_no_overlay_element_used_for_the_notice(self) -> None:
        # 요구사항: 영상 위 오버레이가 아니라 설정/용어 탭에만 표시한다.
        html = viewer.PAGE_HTML
        start = html.index("이 영상에는 표시할 용어 해설이 없습니다")
        # 이 안내는 termList 안에 들어가는 문자열이어야 하고, termLayer(영상
        # 위 용어 팝업 레이어)를 조작하는 코드 근처가 아니어야 한다.
        context = html[max(0, start - 400):start]
        self.assertIn("renderTermTab", context)


class TermsToggleNotPersistedTests(unittest.TestCase):
    """용어 해설 on/off 는 항상 꺼진 채로 시작하고 localStorage 에 저장하지 않는다."""

    def test_page_html_never_persists_terms_toggle(self) -> None:
        html = viewer.PAGE_HTML
        self.assertNotIn("JSON.stringify(prefs)", html)  # 통짜 저장이면 terms 도 같이 샌다.
        self.assertIn("def.terms = false", html)
        self.assertIn("PERSISTED_KEYS", html)
        # 저장 목록 선언 자체에 "terms" 가 없어야 한다.
        start = html.index("const PERSISTED_KEYS")
        line_end = html.index("\n", start)
        persisted_line = html[start:line_end]
        self.assertNotIn('"terms"', persisted_line)

    def test_term_explanations_use_media_clock(self) -> None:
        html = viewer.PAGE_HTML
        self.assertIn("function advanceTermQueue(mediaTime)", html)
        self.assertIn("entry.showAt", html)
        self.assertIn("entry.expiresAt", html)
        self.assertNotIn("setTimeout(doShow", html)
        self.assertNotIn("termDuration(text) * 1000", html)
        self.assertNotIn("function videoPaused()", html)
        self.assertNotIn("entry.remainingMs", html)





if __name__ == "__main__":
    unittest.main()
