"""CuePrecise MCP 서버 — stdio JSON-RPC (CONTRACT.md 12절).

owner: claude

계약이 요구하는 도구 표면을 제공한다.

  cueprecise_register     영상 등록/분석 시작 (단계 선택 가능)
  cueprecise_status       작업 상태와 로컬 Gemini 사용량 추정 조회
  cueprecise_outline      영상 개요와 timestamp 목차 조회
  cueprecise_query        내용 질의. 근거 span/frame 과 timestamp 반환
  cueprecise_excerpt      특정 시각 구간의 자막과 프레임 조회
  cueprecise_purge        derived 재생성 및 명시적 영상 자료 삭제
  cueprecise_subtitle       번역 자막 작업 패킷 조회 (CONTRACT.md 16절)
  cueprecise_set_subtitle   번역 자막 응답 검증·저장, 다음 패킷 반환
  cueprecise_boundary       청크 경계(겹침 구간) 검토 패킷 조회
  cueprecise_set_boundary   경계 검토 결과 검증·저장, 다음 패킷 반환

전사가 필요한 등록은 백그라운드 스레드에서 돈다. 도구 호출 하나는 요청 하나에
응답 하나라서, 등록이 전사 내내 응답을 붙잡고 있으면 에이전트가 그 사이에 아무것도
못 한다. 바로 응답하고 돌려 두면, 에이전트는 청크가 하나씩 끝날 때마다 준비된
경계를 합칠 수 있다.

의존성 없이 stdlib 만으로 MCP stdio 프로토콜을 구현한다. 외부 패키지를
새로 들이지 않는다는 합의서 7절 제약을 지키기 위해서다.

실행:
    python src/mcp_server.py [--bundle-root data]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import boundaries
import context
import chapters
import locking
import pipeline
import configuration
import credential_store
import subtitle
import summary as summary_mod
import viewer
import visual

MAX_EXCERPT_CHARS = 12000
SERVER_INFO = {"name": "cueprecise", "version": "1.0.0"}

# 스펙 2026-07-28 은 initialize 악수를 없애고 요청마다 판을 실어 보낸다. 그
# 이전 판들은 악수로 세션을 연다. 두 쪽을 다 받는다(dual-era).
#
# 이 서버는 원래부터 요청 사이에 아무 상태도 두지 않는다. `handle()` 은
# (요청, bundle_root) 만 보는 순수 함수라 신식 요구를 이미 만족한다. 남은
# 것은 자기가 신식도 한다고 밝히는 일뿐이라, 아래 상수와 `server/discover`
# 응답이 전부다. 요청 처리 경로에는 판 검사 한 줄만 늘어난다.
MODERN_PROTOCOL_VERSION = "2026-07-28"
LEGACY_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = (MODERN_PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION)
# 신식 요청이 판을 싣고 오는 자리. 스펙이 정한 이름이라 바꾸면 안 된다.
PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
# UnsupportedProtocolVersionError. 스펙이 정한 코드다.
UNSUPPORTED_VERSION_CODE = -32022

class ToolError(RuntimeError):
    """도구 실행 실패. 호출자에게 그대로 전달한다."""


# ---------------------------------------------------------------------- helpers

def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _transcript(bundle: Path) -> dict[str, Any]:
    for name in ("merged.json", "transcript.json"):
        path = bundle / "derived" / name
        if path.exists():
            return _read_json(path)
    raise ToolError(
        "%s 에 전사가 없다. 먼저 cueprecise_register 로 분석하라." % bundle.name)


def _frames(bundle: Path) -> list[dict[str, Any]]:
    path = bundle / "derived" / "frames.json"
    if not path.exists():
        return []
    return _read_json(path).get("frames", [])


def _fmt(seconds: float) -> str:
    total = int(round(seconds))
    return "%02d:%02d:%02d" % (total // 3600, (total % 3600) // 60, total % 60)


# ------------------------------------------------------------------------ tools

# ------------------------------------------------------------ background runs

BOUNDARY_WAIT_SECS = 300.0
"""전사가 끝난 뒤 남은 경계 검토를 기다리는 상한. 에이전트가 이번 등록에서 경계
검토를 시작했을 때만 기다린다. 아무도 검토하지 않으면 기다리지 않고 바로 잇는다."""
BOUNDARY_POLL_SECS = 1.0
BOUNDARY_LONG_POLL_SECS = 45.0
BOUNDARY_LONG_POLL_MAX = 110.0
REFRESH_STAGES = ("assemble", "merge", "chapters", "index")
"""경계 결정을 반영할 때 다시 도는 단계. 모두 Gemini 호출이 없다."""

_RUNS: dict[str, dict[str, Any]] = {}
_RUNS_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_key(bundle: Path) -> str:
    return str(bundle.resolve())


def _active_run(bundle: Path) -> dict[str, Any] | None:
    with _RUNS_LOCK:
        state = _RUNS.get(_run_key(bundle))
    if state and state["thread"].is_alive():
        return state
    return None


def _run_view(bundle: Path) -> dict[str, Any] | None:
    with _RUNS_LOCK:
        state = _RUNS.get(_run_key(bundle))
    if state is None:
        return None
    return {k: v for k, v in state.items() if k != "thread"}


def join_runs(timeout: float = 30.0) -> None:
    """백그라운드 등록이 끝나기를 기다린다. 테스트와 종료 정리용이다."""
    with _RUNS_LOCK:
        threads = [s["thread"] for s in _RUNS.values()]
    for thread in threads:
        thread.join(timeout)


def _await_boundaries(bundle: Path, state: dict[str, Any]) -> None:
    """assemble 직전. 에이전트가 검토 중이면 남은 경계를 잠시 기다린다."""
    try:
        if not state.get("engaged"):
            return
        state["stage"] = "awaiting_boundaries"
        deadline = time.monotonic() + BOUNDARY_WAIT_SECS
        while time.monotonic() < deadline:
            job = pipeline._load_job(bundle)
            progress = boundaries.overview(bundle, job)
            if progress["ready"] == 0 and progress["waiting"] == 0:
                return
            time.sleep(BOUNDARY_POLL_SECS)
        state["boundary_wait_timed_out"] = True
    finally:
        state["stage"] = "assembling"
        state["assembled"] = True


def _start_background(bundle_root: Path, bundle: Path, *, url: str,
                      stages: tuple[str, ...], codes: list[str] | None,
                      api_key: str | None, allow_blocked_embed: bool) -> dict[str, Any]:
    state: dict[str, Any] = {"state": "running", "stage": "transcribing",
                             "started_at": _now(), "finished_at": None,
                             "engaged": False, "assembled": False,
                             "reassemble": False, "error": None, "summary": None}

    def worker() -> None:
        try:
            state["summary"] = pipeline.run(
                url, bundle_root=bundle_root, stages=stages, language_codes=codes,
                api_key=api_key, allow_blocked_embed=allow_blocked_embed,
                before_assemble=lambda b: _await_boundaries(b, state))
            while True:
                # assemble 이 지난 뒤 들어온 경계 결정을 반영한다. 그 사이에 또 들어오면
                # 한 번 더. 끝낼 때는 잠금 아래서 표시해, 이후 결정은 set_boundary 가 맡는다.
                with _RUNS_LOCK:
                    if not state.get("reassemble"):
                        state["closing"] = True
                        break
                    state["reassemble"] = False
                pipeline.run(url, bundle_root=bundle_root, stages=REFRESH_STAGES,
                             api_key=api_key)
            state["state"] = "done"
        except Exception as error:  # 스레드 밖으로는 못 올린다. 상태로 남긴다.
            state["state"] = "failed"
            state["error"] = configuration.mask_secrets(str(error), api_key)
        finally:
            with _RUNS_LOCK:
                state["closing"] = True
            state["stage"] = None
            state["finished_at"] = _now()

    thread = threading.Thread(target=worker, name="cueprecise-register:" + bundle.name,
                              daemon=True)
    state["thread"] = thread
    with _RUNS_LOCK:
        _RUNS[_run_key(bundle)] = state
    thread.start()
    return state


def tool_register(bundle_root: Path, *, url: str, stages: list[str] | None = None,
                  language: str | None = None,
                  api_key: str | None = None,
                  allow_blocked_embed: bool = False,
                  wait: bool = False) -> dict[str, Any]:
    codes = [s.strip() for s in language.split(",") if s.strip()] if language else None
    selected = pipeline.resolve_stages(stages)
    video_id = pipeline.video_id_from_url(url)
    bundle = pipeline.bundle_path(bundle_root, video_id)
    active = _active_run(bundle)
    if active is not None:
        return {"video_id": video_id, "background": True, "already_running": True,
                "run": _run_view(bundle),
                "next": "이미 도는 중이다. cueprecise_boundary 로 준비된 경계를 합치고, "
                        "진행은 cueprecise_status 로 본다."}
    if wait or "transcribe" not in selected:
        return pipeline.run(url, bundle_root=bundle_root, stages=selected,
                            language_codes=codes, api_key=api_key,
                            allow_blocked_embed=allow_blocked_embed)
    _start_background(bundle_root, bundle, url=url, stages=selected, codes=codes,
                      api_key=api_key, allow_blocked_embed=allow_blocked_embed)
    return {"video_id": video_id, "background": True, "run": _run_view(bundle),
            "next": "전사를 백그라운드로 시작했다. 지금 cueprecise_boundary 를 불러, 이웃한 두 "
                    "청크가 끝날 때마다 생기는 경계를 합친다(전사가 도는 사이에 하면 기다리는 "
                    "시간이 준다). 준비된 경계가 없으면 그 도구가 잠시 기다렸다가 돌려준다. "
                    "경계가 다 끝나면 assemble 이후 단계가 이어 돈다. 진행은 cueprecise_status."}


def _job_or_error(bundle: Path) -> dict[str, Any]:
    if not (bundle / "job.json").exists():
        raise ToolError("job.json 이 없습니다. cueprecise_register 를 먼저 부르세요.")
    return pipeline._load_job(bundle)


def tool_boundary(bundle_root: Path, *, video_id: str,
                  wait_secs: float = BOUNDARY_LONG_POLL_SECS) -> dict[str, Any]:
    """다음에 합칠 경계를 돌려준다. 없으면 생길 때까지 잠시 기다린다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    active = _active_run(bundle)
    if active is not None:
        active["engaged"] = True
    deadline = time.monotonic() + max(0.0, min(float(wait_secs), BOUNDARY_LONG_POLL_MAX))
    while True:
        job = _job_or_error(bundle)
        packet = boundaries.next_packet(bundle, job)
        progress = boundaries.overview(bundle, job)
        running = _active_run(bundle) is not None
        if packet is not None:
            return {"packet": packet, "instructions": boundaries.INSTRUCTIONS,
                    "progress": progress, "run": _run_view(bundle),
                    "reply_with": "cueprecise_set_boundary(video_id, boundary_id, "
                                  "fingerprint, pick)"}
        if not running or progress["waiting"] == 0 or time.monotonic() >= deadline:
            if progress["waiting"] and running:
                note = "아직 전사 중인 청크가 있다. 잠시 뒤 다시 부른다."
            elif progress["ready"] == 0 and progress["waiting"] == 0:
                note = "합칠 경계가 없다."
            else:
                note = "전사가 멈췄다. cueprecise_status 로 확인한다."
            return {"packet": None, "progress": progress, "run": _run_view(bundle),
                    "note": note}
        time.sleep(BOUNDARY_POLL_SECS)


def tool_set_boundary(bundle_root: Path, *, video_id: str, boundary_id: str,
                      fingerprint: str, pick: str) -> dict[str, Any]:
    bundle = pipeline.bundle_path(bundle_root, video_id)
    job = _job_or_error(bundle)
    try:
        decision = boundaries.apply(bundle, job, bid=boundary_id,
                                    fingerprint=fingerprint, pick=pick)
    except boundaries.BoundaryError as error:
        raise ToolError(str(error)) from error
    progress = boundaries.overview(bundle, job)
    reply: dict[str, Any] = {"saved": boundary_id, "text": decision["text"],
                             "progress": progress}
    active = _active_run(bundle)
    deferred = False
    if active is not None:
        with _RUNS_LOCK:
            active["engaged"] = True
            if not active.get("closing"):
                if active.get("assembled"):
                    active["reassemble"] = True  # 등록이 끝날 때 반영한다.
                deferred = True
    if not deferred and (progress["ready"] == 0 and progress["waiting"] == 0
          and (bundle / "derived" / "transcript.json").exists()):
        # 등록이 이미 끝났다. 결정을 반영해 transcript 와 색인을 다시 만든다.
        url = (job.get("input") or {}).get("source") or video_id
        pipeline.run(url, bundle_root=bundle_root, stages=REFRESH_STAGES)
        reply["reassembled"] = True
    following = boundaries.next_packet(bundle, job)
    if following is not None:
        reply["next"] = {"packet": following, "instructions": boundaries.INSTRUCTIONS}
    return reply


def tool_status(bundle_root: Path, *, video_id: str, api_key: str | None = None,
                daily_limit: int = pipeline.DEFAULT_DAILY_LIMIT) -> dict[str, Any]:
    bundle = pipeline.bundle_path(bundle_root, video_id)
    ledger = Path(bundle_root) / "usage.json"
    info = pipeline.status(bundle, ledger=ledger if api_key else None,
                           api_key=api_key, daily_limit=daily_limit)
    run = _run_view(bundle)
    if run is not None:
        info["run"] = run
    return info


def tool_outline(bundle_root: Path, *, video_id: str,
                 max_entries: int = 100) -> dict[str, Any]:
    """영속 chapter를 만들거나 읽고, host가 지을 제목 후보를 반환한다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    payload = _transcript(bundle)
    words = payload["words"]
    if not words:
        raise ToolError("전사에 단어가 없다.")
    chapter_path = bundle / "derived" / "chapters.json"
    chapter_payload = _read_json(chapter_path) if chapter_path.exists() else None
    if (chapter_payload is None
            or chapter_payload.get("transcript_fingerprint")
            != chapters.transcript_fingerprint(bundle)):
        job_path = bundle / "job.json"
        source_url = None
        if job_path.exists():
            source_url = (_read_json(job_path).get("input") or {}).get("source")
        chapter_payload = chapters.build(bundle, url=source_url)
    selected_chapters = chapter_payload["chapters"][:max_entries]
    entries = []
    for item in selected_chapters:
        entries.append({**item, "timecode": _fmt(float(item["start"]))})

    restored = [w for w in words if w.get("origin") == "youtube"]
    return {
        "video_id": payload.get("video_id") or video_id,
        "duration": float(words[-1]["end"]),
        "word_count": len(words),
        "restored_terms": sorted({str(w["text"]) for w in restored}),
        # unresolved 라벨은 화자 목록에서 확정 정체성처럼 노출하지 않는다.
        "speakers": sorted({str(w.get("speaker_global") or w.get("speaker"))
                            for w in words
                            if (w.get("speaker") or w.get("speaker_global"))
                            and w.get("speaker_status") in {"confirmed", "inferred"}}),
        "unresolved_speaker_candidates": sorted({
            str(w.get("speaker_global") or w.get("speaker"))
            for w in words
            if (w.get("speaker") or w.get("speaker_global"))
            and w.get("speaker_status") == "unresolved"
        }),
        "unresolved_speaker_words": sum(
            1 for w in words if w.get("speaker_status") == "unresolved"),
        "transcript_fingerprint": chapter_payload["transcript_fingerprint"],
        "needs_titles": [
            {"id": item["id"], "start": item["start"], "end": item["end"],
             "keywords": item["keywords"], "excerpts": item["excerpts"]}
            for item in selected_chapters if item["needs_title"]
        ],
        "title_action": ("needs_titles 각각에 짧은 title을 직접 지은 뒤 "
                         "cueprecise_set_chapter_titles를 한 번 호출하라. 설명은 만들지 마라."
                         if any(item["needs_title"] for item in selected_chapters) else None),
        "outline": entries,
    }


def tool_set_chapter_titles(bundle_root: Path, *, video_id: str, fingerprint: str,
                            titles: list[dict[str, Any]]) -> dict[str, Any]:
    """호스트가 처음부터 지은 짧은 title만 검증해 일괄 저장한다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    result = chapters.set_titles(bundle, fingerprint=fingerprint, titles=titles)
    return {"video_id": video_id, "updated": len(titles),
            "quality": result["generation"]["quality"],
            "outline": [{"id": item["id"], "start": item["start"],
                         "end": item["end"], "title": item["title"],
                         "title_source": item["title_source"]}
                        for item in result["chapters"]]}


def tool_summary(bundle_root: Path, *, video_id: str) -> dict[str, Any]:
    """요청 시에만 영속 요약을 만들고 선택적 host 개선 패킷을 반환한다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    result = summary_mod.build(bundle)
    if result["needs_host_summary"]:
        result["summary_action"] = (
            "현재 summary는 로컬 추출본이므로 그대로 답해도 된다. 문장 품질을 개선할 수 "
            "있으면 packet의 근거만 사용해 overview, key_points, chapter_summaries, terms를 "
            "작성하고 cueprecise_set_summary를 한 번 호출하라. timestamp는 작성하지 마라."
        )
    else:
        result["summary_action"] = None
    return result


def tool_set_summary(bundle_root: Path, *, video_id: str, fingerprint: str,
                     content: dict[str, Any]) -> dict[str, Any]:
    """호스트의 구조화된 요약을 검증하고 timestamp를 서버에서 붙여 저장한다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    return summary_mod.set_host_summary(
        bundle, fingerprint=fingerprint, content=content)


def tool_query(bundle_root: Path, *, video_id: str, query: str,
               limit: int = 8) -> dict[str, Any]:
    """SQLite 색인에서 찾고 근거 span 과 frame 을 함께 돌려준다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    index = bundle / "index.sqlite3"
    if not index.exists():
        raise ToolError("index.sqlite3 가 없다. cueprecise_register 의 index 단계를 실행하라.")

    hits = context.search(index, query, limit=limit)
    if not hits:
        return {"video_id": video_id, "query": query, "evidence": [],
                "answer": "근거를 찾지 못했다. 이 영상 자료로는 답할 수 없다."}

    frames = _frames(bundle)
    for hit in hits:
        hit["timecode"] = _fmt(float(hit["start"]))
        hit["frames"] = [
            f for f in frames
            if float(hit["start"]) - 2.0 <= float(f["timestamp"]) <= float(hit["end"]) + 2.0
        ]
    return {
        "video_id": video_id,
        "query": query,
        "evidence": hits,
        "answer": "근거 %d건을 찾았다. 각 항목의 start/end 와 source_path 를 인용하라." % len(hits),
    }


def tool_excerpt(bundle_root: Path, *, video_id: str, start: float,
                 end: float) -> dict[str, Any]:
    """시각 구간의 자막 원문과 그 구간의 프레임을 돌려준다."""
    if end <= start:
        raise ToolError("end 는 start 보다 커야 한다.")
    bundle = pipeline.bundle_path(bundle_root, video_id)
    payload = _transcript(bundle)
    words = [w for w in payload["words"]
             if float(w["end"]) >= start and float(w["start"]) <= end]
    text = " ".join(str(w["text"]) for w in words)
    result = {
        "video_id": video_id,
        "start": start,
        "end": end,
        "timecode": "%s - %s" % (_fmt(start), _fmt(end)),
        "text": text,
        "word_count": len(words),
        "frames": [f for f in _frames(bundle)
                   if start <= float(f["timestamp"]) <= end],
    }
    if len(text) > MAX_EXCERPT_CHARS:
        cut = text.rfind(" ", 0, MAX_EXCERPT_CHARS)
        if cut <= 0:
            cut = MAX_EXCERPT_CHARS
        result["text"] = text[:cut]
        result["truncated"] = True
        result["note"] = ("구간이 길어 앞부분만 돌려준다. 나머지는 start 를 "
                          "옮겨 다시 부른다. 자른 지점의 원문 길이는 %d 자다."
                          % len(text))
    return result


def tool_purge(bundle_root: Path, *, video_id: str,
               scope: str = "derived", force: bool = False) -> dict[str, Any]:
    bundle = pipeline.bundle_path(bundle_root, video_id)
    removed = pipeline.purge(bundle, scope=scope, force=force)
    return {
        "video_id": video_id,
        "scope": scope,
        "forced": force,
        "removed": removed,
        "note": "derived 는 raw 가 남아 있으면 cueprecise_register 로 재생성할 수 있다. "
                "chunks 는 원본 오디오가 남아 있으면 plan 단계가 다시 뽑는다.",
    }


def tool_frames(bundle_root: Path, *, video_id: str,
                at: list[float] | None = None,
                max_frames: int = visual.DEFAULT_MAX_FRAMES) -> dict[str, Any]:
    # visual.build 를 직접 부르지 않는다. 영상이 없거나 --skip-video 로
    # 미뤄진 경우 프레임 요청 시점에 영상을 확보하는 일까지 pipeline 이 맡는다.
    bundle = pipeline.bundle_path(bundle_root, video_id)
    # 등록 중인 영상이면 막는다. stage_visual 은 frames.json 을 다시 쓰고 영상을
    # 지우므로, 같은 번들의 run 과 겹치면 서로의 영상과 프레임을 치운다.
    with locking.bundle_lock(bundle, activity="frames"):
        return pipeline.stage_visual(bundle, at=at, max_frames=max_frames)


def _viewer_url(bundle_root: Path, video_id: str) -> str | None:
    """뷰어 서버를 지연 시작하고 이 영상의 주소를 돌려준다. 실패하면 None.

    서버를 못 열어도 자막 작업 자체는 계속돼야 하므로 예외를 삼킨다 — 뷰어는
    2단계 부가 기능이다.
    """
    try:
        base_url, _reason = viewer.ensure_server(bundle_root)
    except Exception:  # noqa: BLE001 - 뷰어 실패가 자막 작업을 막으면 안 된다.
        return None
    return viewer.viewer_url_for(base_url, video_id) if base_url else None


def tool_subtitle(bundle_root: Path, *, video_id: str | None = None, url: str | None = None,
                  lang: str = "ko", allow_blocked_embed: bool = False) -> dict[str, Any]:
    """번역 자막 작업 패킷을 돌려준다 (CONTRACT.md 16절). Gemini 를 부르지 않는다.

    자막의 유일한 산출 용도는 뷰어 재생이다. 임베드가 막힌 영상에서 자막
    작업을 새로 시작하면 만들고도 얹어 볼 곳이 없다. 이미 시작한 작업
    (`translations/<lang>.json` 존재)은 이미 쓴 비용이므로 막지 않는다 —
    고지만 붙인다.
    """
    if not video_id and not url:
        raise ToolError("video_id 또는 url 중 하나가 필요하다.")
    if not video_id:
        video_id = pipeline.video_id_from_url(url)
    bundle = pipeline.bundle_path(bundle_root, video_id)
    _transcript(bundle)  # 전사가 없으면 여기서 ToolError 로 알린다.
    playable = pipeline.embed_playability(bundle)
    already_started = subtitle.load_state(bundle, lang) is not None
    if playable is False and not already_started and not allow_blocked_embed:
        raise ToolError(pipeline.EMBED_BLOCKED_SUBTITLE_NOTICE)
    try:
        packet = subtitle.build_packet(bundle, video_id=video_id, lang=lang,
                                       viewer_url=_viewer_url(bundle_root, video_id))
    except subtitle.SubtitleError as error:
        raise ToolError(str(error)) from error
    if playable is False:
        packet["embed_notice"] = pipeline.EMBED_BLOCKED_NOTICE
    return packet


def tool_set_subtitle(bundle_root: Path, *, video_id: str, phase: str, fingerprint: str,
                      text: str, lang: str = "ko") -> dict[str, Any]:
    """cueprecise_subtitle 패킷 응답을 검증·저장하고 다음 패킷을 돌려준다."""
    bundle = pipeline.bundle_path(bundle_root, video_id)
    _transcript(bundle)
    try:
        return subtitle.apply_response(bundle, video_id=video_id, phase=phase,
                                       fingerprint=fingerprint, lang=lang, text=text,
                                       viewer_url=_viewer_url(bundle_root, video_id))
    except subtitle.SubtitleError as error:
        raise ToolError(str(error)) from error


TOOLS: list[dict[str, Any]] = [
    {
        "name": "cueprecise_register",
        "description": "YouTube 영상을 등록하고 분석 파이프라인을 실행한다. "
                       "stages 를 주면 일부 단계만 재실행한다. 전사가 필요하면 백그라운드로 "
                       "돌리고 바로 응답한다 — 그 뒤 cueprecise_boundary 로 청크 경계를 합친다. "
                       "전사를 했으면 결과의 "
                       "usage 에 오늘의 Gemini 요청 사용량(로컬 추정)이 실린다. "
                       "usage.warning 이 있을 때만 그 내용을 사용자에게 알리고, "
                       "없으면 사용량을 언급하지 않아도 된다. coverage.warning 이 "
                       "있으면 전사에서 빠진 구간이 있다는 뜻이니 사용자에게 알리고, "
                       "그 시간대를 근거로 답할 때 밝힌다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "YouTube URL 또는 video_id"},
                "stages": {"type": "array", "items": {"type": "string"},
                           "description": "생략하면 기본(%s). 전체는 [\"all\"]. "
                                          "가능: %s"
                                          % (", ".join(pipeline.DEFAULT_STAGES),
                                             ", ".join(pipeline.STAGES))},
                "language": {"type": "string",
                             "description": "쉼표 구분 BCP-47. 생략하면 자동 감지"},
                "allow_blocked_embed": {
                    "type": "boolean",
                    "description": "외부 재생이 막힌 영상도 강행한다. 기본 false — 막힌 "
                                   "영상은 등록 자체를 하지 않는다(Gemini·다운로드 0). "
                                   "뷰어 재생 없이 분석·정리만 원하면 true로 강제한다.",
                },
                "wait": {"type": "boolean",
                         "description": "true 면 끝날 때까지 기다렸다가 응답한다. 기본 false — "
                                        "전사가 필요하면 백그라운드로 돌리고 바로 응답한다."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "cueprecise_boundary",
        "description": "청크 경계 검토 패킷을 받는다. 이웃한 두 청크는 같은 오디오 구간(앞 청크의 "
                       "끝, 뒤 청크의 처음)을 각자 받아적고, 청크 가장자리라 서로 갈린다. A·B 두 "
                       "전사와 앞뒤 문맥을 읽고 실제로 말한 내용을 한 번씩 담도록 단어를 골라 "
                       "cueprecise_set_boundary 로 보낸다. 등록 직후부터 부르면 전사가 도는 "
                       "사이에 처리된다. 준비된 경계가 없으면 wait_secs 까지 기다린다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "wait_secs": {"type": "number",
                              "description": "준비된 경계가 생길 때까지 기다릴 초. 기본 45, 최대 110"},
            },
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_set_boundary",
        "description": "cueprecise_boundary 패킷의 응답을 저장한다. pick 은 A0·B3 같은 단어 id 를 "
                       "말한 순서대로 공백으로 이은 것이다. 새 단어를 지어내지 않는다. 다음 패킷이 "
                       "있으면 함께 돌려준다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "boundary_id": {"type": "string"},
                "fingerprint": {"type": "string"},
                "pick": {"type": "string"},
            },
            "required": ["video_id", "boundary_id", "fingerprint", "pick"],
        },
    },
    {
        "name": "cueprecise_status",
        "description": "작업 상태, 청크 진행도, 산출물 존재 여부, "
                       "로컬 Gemini 사용량 추정, 전사 누락 점검(coverage)을 조회한다. "
                       "usage.warning 이나 coverage.warning 이 있으면 사용자에게 알린다.",
        "inputSchema": {
            "type": "object",
            "properties": {"video_id": {"type": "string"}},
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_outline",
        "description": "영상 개요와 timestamp 목차를 조회한다. needs_titles가 있으면 "
                       "근거를 보고 제목을 직접 지은 뒤 cueprecise_set_chapter_titles를 호출한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "max_entries": {"type": "integer", "description": "기본 100"},
            },
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_query",
        "description": "영상 내용을 질의한다. 근거 span 과 frame 을 timestamp 와 함께 반환한다. "
                       "근거가 없으면 없다고 답한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "기본 8"},
            },
            "required": ["video_id", "query"],
        },
    },
    {
        "name": "cueprecise_summary",
        "description": "사용자가 전체 영상 요약을 요청할 때만 요약을 만들거나 "
                       "현재 요약을 재사용한다. 로컬 요약은 즉시 사용 가능하며, packet이 "
                       "있으면 호스트가 cueprecise_set_summary로 한 번 개선할 수 있다.",
        "inputSchema": {
            "type": "object",
            "properties": {"video_id": {"type": "string"}},
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_set_summary",
        "description": "cueprecise_summary packet만 근거로 작성한 구조화 요약을 검증·저장한다. "
                       "chapter 경계와 timestamp는 서버가 결정한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "fingerprint": {"type": "string"},
                "content": {
                    "type": "object",
                    "properties": {
                        "overview": {"type": "string"},
                        "key_points": {"type": "array", "items": {"type": "object"}},
                        "chapter_summaries": {"type": "array", "items": {"type": "object"}},
                        "terms": {"type": "array", "items": {"type": "object"},
                                  "description": "선택. 없으면 빈 배열"},
                    },
                    "required": ["overview", "key_points", "chapter_summaries"],
                },
            },
            "required": ["video_id", "fingerprint", "content"],
        },
    },
    {
        "name": "cueprecise_set_chapter_titles",
        "description": "cueprecise_outline의 needs_titles에 대해 호스트가 직접 지은 제목을 "
                       "검증 후 저장한다. 경계와 원문은 바꿀 수 없다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "fingerprint": {"type": "string"},
                "titles": {"type": "array", "items": {"type": "object",
                           "properties": {"id": {"type": "string"},
                                          "title": {"type": "string"}},
                           "required": ["id", "title"]}},
            },
            "required": ["video_id", "fingerprint", "titles"],
        },
    },
    {
        "name": "cueprecise_excerpt",
        "description": "지정한 시각 구간의 자막 원문과 그 구간의 프레임을 조회한다. 긴 구간은 앞부분만 돌아오고 truncated 가 참이 된다 — 그때는 start 를 옮겨 이어 부른다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "start": {"type": "number"},
                "end": {"type": "number"},
            },
            "required": ["video_id", "start", "end"],
        },
    },
    {
        "name": "cueprecise_frames",
        "description": "화면 참조 시각의 프레임을 추출하고 frames.json 을 갱신한다. "
                       "영상이 없거나 --skip-video를 사용한 경우 원본 URL로 저해상도 영상을 "
                       "받아온다. Gemini 호출 없음.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "at": {"type": "array", "items": {"type": "number"},
                       "description": "추가로 뽑을 초 단위 시각"},
                "max_frames": {"type": "integer",
                               "description": "최대 프레임 수. 기본 %d"
                                              % visual.DEFAULT_MAX_FRAMES},
            },
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_purge",
        "description": "영상 자료를 명시적으로 삭제한다. "
                       "scope: derived(기본) | chunks | video | raw | all. "
                       "chunks 는 전사용 청크 오디오만 지우며 원본 오디오에서 다시 만들 수 있다. "
                       "다른 작업이 그 영상을 다루는 중이면 지우지 않는다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "scope": {"type": "string",
                          "enum": ["derived", "chunks", "video", "raw", "all"]},
                "force": {"type": "boolean",
                          "description": "도는 작업이 있어도 지운다. 그 실행이 죽고 "
                                         "이미 쓴 할당량을 다시 써야 할 수 있다."},
            },
            "required": ["video_id"],
        },
    },
    {
        "name": "cueprecise_subtitle",
        "description": "영어 영상의 한국어 자막 작업 패킷을 돌려준다. 패킷의 instructions 대로 "
                       "작성해 cueprecise_set_subtitle 에 보내고, 응답의 next 를 끝(phase done)까지 "
                       "반복한다. 멈췄다면 다시 부르면 이어서 한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "url": {"type": "string", "description": "YouTube URL. video_id 대신 줄 수 있다"},
                "lang": {"type": "string", "description": "기본 ko. 현재 ko 만 지원"},
                "allow_blocked_embed": {
                    "type": "boolean",
                    "description": "외부 재생이 막힌 영상에서도 자막 작업을 새로 시작한다. "
                                   "기본 false. 이미 시작한 자막 작업은 이 값과 무관하게 "
                                   "막히지 않는다.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "cueprecise_set_subtitle",
        "description": "cueprecise_subtitle 패킷에 대한 응답을 검증·저장하고 다음 패킷을 돌려준다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {"type": "string"},
                "phase": {"type": "string"},
                "fingerprint": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["video_id", "phase", "fingerprint", "text"],
        },
    },
]


TOOL_PREFIX = "cueprecise_"


# JSON Schema 의 타입 이름을 파이썬 타입으로 옮긴 것. `integer` 와 `number` 는
# bool 을 따로 걸러낸다. 파이썬에서 `True` 는 `int` 의 인스턴스라 그냥 두면
# `max_entries: true` 같은 것이 통과한다.
_SCHEMA_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "array": (list,),
    "object": (dict,),
    "boolean": (bool,),
}
_TYPE_NAMES_KO = {"string": "문자열", "integer": "정수", "number": "숫자",
                  "array": "목록", "object": "객체", "boolean": "참/거짓"}


def _tool_schema(name: str) -> dict[str, Any] | None:
    for tool in TOOLS:
        if tool["name"] == name:
            return tool["inputSchema"]
    return None


def validate_arguments(name: str, arguments: dict[str, Any]) -> None:
    """도구를 부르기 전에 인자를 스키마와 맞춰 본다.

    없으면 `arguments["video_id"]` 가 KeyError 를 내고, 그 문구는 그대로
    호스트에 `실패: 'video_id'` 로 나간다. 무엇이 잘못됐는지도, 어떻게 고치는
    지도 알 수 없다. 도구를 부르는 쪽은 사람이 아니라 모델이므로 **무엇이
    빠졌는지 말해 주면 스스로 고쳐서 다시 부른다.** 그 한 번을 벌기 위한
    검사다.
    """
    schema = _tool_schema(name)
    if schema is None:
        return
    properties = schema.get("properties") or {}

    missing = [key for key in schema.get("required") or [] if arguments.get(key) is None]
    if missing:
        raise ToolError(
            "%s 에 필요한 값이 빠졌다: %s" % (name, ", ".join(missing)))

    for key, value in arguments.items():
        declared = (properties.get(key) or {}).get("type")
        expected = _SCHEMA_TYPES.get(declared)
        if expected is None or value is None:
            continue
        if isinstance(value, bool) is not (declared == "boolean"):
            # bool 이 숫자로, 숫자가 참/거짓으로 새는 것을 둘 다 막는다.
            raise ToolError("%s 의 %s 는 %s여야 한다." %
                            (name, key, _TYPE_NAMES_KO.get(declared, declared)))
        if not isinstance(value, expected):
            raise ToolError("%s 의 %s 는 %s여야 한다." %
                            (name, key, _TYPE_NAMES_KO.get(declared, declared)))


def dispatch(name: str, arguments: dict[str, Any], *, bundle_root: Path,
             api_key: str | None = None) -> dict[str, Any]:
    validate_arguments(name, arguments)
    if name == "cueprecise_register":
        return tool_register(bundle_root, url=arguments["url"],
                             stages=arguments.get("stages"),
                             language=arguments.get("language"), api_key=api_key,
                             allow_blocked_embed=bool(arguments.get("allow_blocked_embed", False)),
                             wait=bool(arguments.get("wait", False)))
    if name == "cueprecise_boundary":
        return tool_boundary(bundle_root, video_id=arguments["video_id"],
                             wait_secs=float(arguments.get("wait_secs",
                                                           BOUNDARY_LONG_POLL_SECS)))
    if name == "cueprecise_set_boundary":
        return tool_set_boundary(bundle_root, video_id=arguments["video_id"],
                                 boundary_id=arguments["boundary_id"],
                                 fingerprint=arguments["fingerprint"],
                                 pick=arguments["pick"])
    if name == "cueprecise_status":
        return tool_status(bundle_root, video_id=arguments["video_id"], api_key=api_key)
    if name == "cueprecise_outline":
        return tool_outline(bundle_root, video_id=arguments["video_id"],
                            max_entries=int(arguments.get("max_entries", 100)))
    if name == "cueprecise_query":
        return tool_query(bundle_root, video_id=arguments["video_id"],
                          query=arguments["query"], limit=int(arguments.get("limit", 8)))
    if name == "cueprecise_summary":
        return tool_summary(bundle_root, video_id=arguments["video_id"])
    if name == "cueprecise_set_summary":
        return tool_set_summary(bundle_root, video_id=arguments["video_id"],
                                fingerprint=arguments["fingerprint"],
                                content=arguments["content"])
    if name == "cueprecise_set_chapter_titles":
        return tool_set_chapter_titles(
            bundle_root, video_id=arguments["video_id"],
            fingerprint=arguments["fingerprint"], titles=arguments["titles"])
    if name == "cueprecise_excerpt":
        return tool_excerpt(bundle_root, video_id=arguments["video_id"],
                            start=float(arguments["start"]), end=float(arguments["end"]))
    if name == "cueprecise_frames":
        return tool_frames(bundle_root, video_id=arguments["video_id"],
                           at=arguments.get("at"),
                           max_frames=int(arguments.get("max_frames",
                                                        visual.DEFAULT_MAX_FRAMES)))
    if name == "cueprecise_purge":
        return tool_purge(bundle_root, video_id=arguments["video_id"],
                          scope=arguments.get("scope", "derived"))
    if name == "cueprecise_subtitle":
        return tool_subtitle(bundle_root, video_id=arguments.get("video_id"),
                             url=arguments.get("url"), lang=arguments.get("lang", "ko"),
                             allow_blocked_embed=bool(arguments.get("allow_blocked_embed", False)))
    if name == "cueprecise_set_subtitle":
        return tool_set_subtitle(bundle_root, video_id=arguments["video_id"],
                                 phase=arguments["phase"], fingerprint=arguments["fingerprint"],
                                 text=arguments["text"])
    raise ToolError("알 수 없는 도구: %s" % name)


# --------------------------------------------------------------------- protocol

def requested_protocol_version(message: dict[str, Any]) -> str | None:
    """신식 요청이 `_meta` 에 실어 보낸 판을 읽는다. 없으면 None.

    구식 요청에는 이 자리가 없다. 없다고 거절하면 지금 쓰는 클라이언트가
    전부 끊기므로, 없으면 판을 따지지 않는다.
    """
    meta = (message.get("params") or {}).get("_meta")
    if not isinstance(meta, dict):
        return None
    version = meta.get(PROTOCOL_VERSION_KEY)
    return version if isinstance(version, str) else None


def handle(message: dict[str, Any], *, bundle_root: Path,
           api_key: str | None = None) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")

    version = requested_protocol_version(message)
    if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": UNSUPPORTED_VERSION_CODE,
                          "message": "Unsupported protocol version",
                          "data": {"supported": list(SUPPORTED_PROTOCOL_VERSIONS),
                                   "requested": version}}}

    if method == "server/discover":
        # 신식 클라이언트가 말을 걸기 전에 딱 한 번 묻는 것. 미리 적어 둔
        # 것을 그대로 돌려준다. 계산도 파일 접근도 없다.
        result: dict[str, Any] = {
            "resultType": "complete",
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "capabilities": {"tools": {}},
            "_meta": {SERVER_INFO_KEY: SERVER_INFO},
        }
    elif method == "initialize":
        # 구식 악수. 클라이언트가 우리가 아는 판을 부르면 그 판으로 답하고,
        # 모르는 판이면 우리 판을 알린다(구 스펙의 협상 규칙).
        asked = (message.get("params") or {}).get("protocolVersion")
        result = {
            "protocolVersion": (asked if asked in SUPPORTED_PROTOCOL_VERSIONS
                                else LEGACY_PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            payload = dispatch(params.get("name", ""), params.get("arguments") or {},
                               bundle_root=bundle_root, api_key=api_key)
            result = {"content": [{"type": "text",
                                   "text": json.dumps(payload, ensure_ascii=False, indent=1)}]}
        except Exception as error:
            safe_error = configuration.mask_secrets(str(error), api_key)
            result = {"content": [{"type": "text", "text": "실패: %s" % safe_error}],
                      "isError": True}
    elif method in {"notifications/initialized", "initialized"}:
        return None  # 알림에는 응답하지 않는다
    elif method == "ping":
        result = {}
    else:
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "지원하지 않는 method: %s" % method}}

    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(stream_in, stream_out, *, bundle_root: Path, api_key: str | None = None) -> None:
    for line in stream_in:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle(message, bundle_root=bundle_root, api_key=api_key)
        if response is not None:
            # 프로토콜 프레임만 ASCII 로 내보낸다. 비ASCII 는 \uXXXX 로 이스케이프
            # 되며 JSON 규격이고 클라이언트가 원문 그대로 복원한다. UTF-8 고정
            # (_force_utf8) 이 어떤 이유로 실패해도 이 줄에서는 안 죽는다.
            stream_out.write(json.dumps(response, ensure_ascii=True) + "\n")
            stream_out.flush()


def _force_utf8(*streams) -> None:
    """stdio 통로를 UTF-8 로 고정한다.

    MCP 는 stdout/stdin 이 항상 파이프다. 파이프면 Python 이 인코딩을
    로케일에서 가져오는데, 한국어 Windows 는 cp949 다. cp949 는 한글은 되지만
    `—` `’` 같은 문자를 못 쓴다. 전사·OCR 결과에 흔히 섞이는 문자들이라
    응답 한 건에 UnicodeEncodeError 가 나고 서버가 죽는다.

    테스트는 `serve()` 에 StringIO 를 직접 넘기므로 여기는 실제 실행 경로
    에서만 부른다. reconfigure 가 없는 스트림은 건드리지 않는다.
    """
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # 고정에 실패해도 죽지는 않는다. 아래 ensure_ascii 안전망이 받는다.
            pass


def _resolve_bundle_root(raw: str) -> Path:
    """클라이언트가 풀지 않고 넘긴 `${HOME}`·`~`·환경변수를 서버에서 푼다.

    Claude Desktop(MSIX 2.110)은 manifest user_config 기본값의 `${HOME}` 을
    치환하지 않고 글자 그대로 넘긴다.
    """
    home = str(Path.home())
    text = raw.replace("${HOME}", home).replace("${USERPROFILE}", home)
    return Path(os.path.expandvars(os.path.expanduser(text)))


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--yt-dlp":
        # 얼려진 빌드(PyInstaller setup.exe)에서는 별도 yt-dlp.exe 없이 이
        # 실행 파일 자신을 다시 불러 yt-dlp 를 실행한다. src/runtime.py 의
        # command() 가 이 경로를 선택한다(구 mcpb_entrypoint.py 와 동일한 계약).
        del sys.argv[1]
        from yt_dlp import main as yt_dlp_main

        return int(yt_dlp_main() or 0)
    # argparse의 --help도 비ASCII 문서를 출력하므로 파싱 전에 UTF-8로 고정한다.
    _force_utf8(sys.stdin, sys.stdout, sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bundle-root", type=_resolve_bundle_root, default=Path("data"))
    args = parser.parse_args()
    try:
        api_key = credential_store.resolve()
    except credential_store.CredentialError as error:
        print(f"CuePrecise credential error: {error}", file=sys.stderr)
        api_key = None
    serve(sys.stdin, sys.stdout, bundle_root=args.bundle_root, api_key=api_key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
