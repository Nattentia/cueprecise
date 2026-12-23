"""YouTube URL 하나로 전체 파이프라인을 실행한다 (CONTRACT.md 7·9·10·12절).

owner: claude

단계는 JSON 파일로만 이어지고 각각 독립적으로 재실행할 수 있다.

    fetch      URL -> raw/source.<ext>, raw/source_video.<ext>, raw/captions.json
    plan       source 오디오 -> job.json, raw/audio/chunk-NNN.mp3
    transcribe chunk-NNN.mp3 -> raw/transcripts/chunk-NNN.json   (Gemini 호출)
    assemble   chunk transcripts -> derived/transcript.json      (화자 정합)
    merge      transcript + captions -> derived/merged.json
    render     merged.json -> derived/output.srt, output.txt
    visual     merged.json + source_video -> raw/frames/, derived/frames.json
    index      bundle -> index.sqlite3

사용법:
    python src/pipeline.py run <url> [--bundle-root data] [--stages a,b,c]
    python src/pipeline.py status <video_id>
    python src/pipeline.py purge <video_id> [--scope chunks|derived|raw|all]

완료된 청크는 job.json 의 fingerprint/config 가 일치하면 다시 호출하지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from bisect import bisect_right
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audio
import chapters
import completeness
import context
import fetch_youtube
import locking
import merge as merge_mod
import render as render_mod
import boundaries
import speakers
import transcribe as transcribe_mod
import usage
import visual
import configuration
import transcript_coverage as coverage
import runtime

# transcribe 임포트는 SDK 를 요구하지 않는다. google-genai 는 실제 호출 경로
# (transcribe.request_raw) 안에서만 불러오므로 fetch/merge/render/index/status
# 와 저장된 응답 재파싱은 SDK 없이 동작한다.

# STAGES 는 "실행할 수 있는 단계" 이고 DEFAULT_STAGES 는 "생략했을 때 도는
# 단계" 다. 둘을 한 상수로 겸하면 기본을 줄일 때마다 호출부마다 예외를 심게
# 된다. OPTIONAL_STAGES 만 고치면 CLI·MCP·status 가 함께 따라온다.
STAGES = ("fetch", "plan", "transcribe", "assemble", "merge", "chapters",
          "render", "visual", "index")

# 기본에서 빠지는 단계. 요청이 있을 때만 돈다.
#
# render — SRT/TXT 는 사람이 자막 파일을 원할 때 쓴다. 근거 검색은
# merged.json 과 index 로 하므로 기본 산출물에 있을 이유가 없다. 기능은
# 그대로다. `--stages render` / `cueprecise_register(stages=["render"])` 로 언제든
# 만들 수 있고 단어 보존율 100% 도 그대로다.
#
# visual 은 기본에 남긴다. 이 도구의 목적이 "오디오에 안 잡히는 화면 정보를
# 캡처로 가져오는 것" 이라 프레임이 없으면 목적의 절반이 빠진다.
OPTIONAL_STAGES: tuple[str, ...] = ("render",)

DEFAULT_STAGES = tuple(s for s in STAGES if s not in OPTIONAL_STAGES)

# 단계가 만드는 산출물. status 가 선택 산출물의 부재를 실패로 보이지 않게
# 하는 데 쓴다.
STAGE_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "fetch": ("captions",),
    "assemble": ("transcript",),
    "merge": ("merged",),
    "chapters": ("chapters",),
    "render": ("srt", "txt"),
    "visual": ("frames",),
    "index": ("index",),
}

ALL_STAGES_KEYWORD = "all"


def resolve_stages(value: object = None) -> tuple[str, ...]:
    """단계 선택을 정규화한다.

    생략(`None` 또는 빈 값)은 `DEFAULT_STAGES`, `"all"` 은 `STAGES` 전체다.
    명시적 선택은 기본 목록이 아니라 항상 `STAGES` 전체에서 검증한다 —
    기본에서 빠진 단계도 이름을 대면 돌아가야 한다.
    """
    if value is None:
        return DEFAULT_STAGES
    if isinstance(value, str):
        items = [s.strip() for s in value.split(",") if s.strip()]
    else:
        items = [str(s).strip() for s in value if str(s).strip()]
    if not items:
        return DEFAULT_STAGES
    if len(items) == 1 and items[0] == ALL_STAGES_KEYWORD:
        return STAGES
    for stage in items:
        if stage not in STAGES:
            raise ValueError("알 수 없는 단계: %s (가능: %s, %s)"
                             % (stage, ", ".join(STAGES), ALL_STAGES_KEYWORD))
    return tuple(items)

DEFAULT_DAILY_LIMIT = 25
DEFAULT_RPM_LIMIT = 2
DEFAULT_REQUEST_INTERVAL = 30.0
DEFAULT_WIDTH = 20

# 프레임용 영상. 슬라이드 글자를 읽을 만한 저해상도면 된다. m3u8 은 구간 추출이
# 느려 직접 https 포맷을 먼저 고른다.
VIDEO_FORMAT = ("bv*[height<=480][ext=mp4][protocol^=http]/"
                "bv*[height<=480][protocol^=http]/bv*[height<=480]/wv*")

# 오디오는 받은 형식 그대로 둔다. mp3 로 변환하면 파일이 오히려 커지고
# (m4a 129k 21.7MB -> mp3 160k 26.8MB) 재압축이라 음질도 떨어진다. 어차피
# 청크를 만들 때 16kHz 모노로 낮추므로 원본을 고음질로 보관할 이유가 없다.
AUDIO_FORMAT = "ba[protocol^=http]/ba/bestaudio"

_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/)([0-9A-Za-z_-]{11})")


class StageError(RuntimeError):
    """단계 실패. 부분 결과는 bundle 에 남는다."""


# --------------------------------------------------------------------------- util

def video_id_from_url(url: str) -> str:
    match = _ID_RE.search(url)
    if match:
        return match.group(1)
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", url.strip()):
        return url.strip()
    raise ValueError(f"URL 에서 video_id 를 찾지 못했습니다: {url}")


def bundle_path(bundle_root: Path, video_id: str) -> Path:
    return Path(bundle_root) / video_id


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    locking.replace_file(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_job(bundle: Path, job: dict[str, Any]) -> None:
    _write_json(bundle / "job.json", job)


def _load_job(bundle: Path) -> dict[str, Any]:
    """job.json 을 읽는다. 없으면 무엇을 해야 하는지 알려준다."""
    path = bundle / "job.json"
    if not path.exists():
        raise StageError(
            "%s 가 없습니다. plan 단계를 먼저 실행하세요 "
            "(--stages plan,... 또는 단계 지정 없이 run)." % path)
    return _read_json(path)


def _log(message: str) -> None:
    """진행 로그는 stderr 로 보낸다.

    MCP 서버가 stdout 을 JSON-RPC 통신 통로로 쓴다. 진행 로그가 같은 곳으로
    나가면 프로토콜이 깨져 클라이언트가 응답을 파싱하지 못한다. CLI 사용자는
    터미널에서 그대로 보이므로 달라지는 것이 없다.

    Windows cp949 등 좁은 콘솔 인코딩에서도 죽지 않게 감싼다.
    """
    try:
        print(message, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
        print(message.encode(encoding, "replace").decode(encoding),
              file=sys.stderr, flush=True)


# -------------------------------------------------------------------------- stages

def _remove_stale_sources(bundle: Path, names: tuple[str, ...],
                          keep: str | None = None) -> list[str]:
    """이전 원본을 지운다. `keep` 은 방금 받은 파일이라 남긴다.

    형식이 바뀌면(mp3 -> webm, source.mp4 -> source_video.mp4) 옛 파일이 그대로
    남아 용량만 두 배가 된다. 반드시 **다운로드가 성공한 뒤에** 부른다.
    """
    removed: list[str] = []
    for name in names:
        if name == keep:
            continue
        path = bundle / "raw" / name
        if path.exists():
            path.unlink()
            removed.append(name)
    return removed


def _download(url: str, fmt: str, raw: Path, stem: str,
              names: tuple[str, ...]) -> tuple[Path | None, str]:
    """받아서 성공했을 때만 자리를 바꾼다. 실패하면 기존 원본이 그대로 남는다.

    예전에는 다시 받기 전에 옛 파일을 먼저 지웠다. 다운로드가 실패하면(연결
    끊김, 포맷 없음, 연령 제한) 옛 것도 새 것도 없는 상태가 됐다. 임시
    디렉터리에 받고, 성공한 뒤에 옛 것을 치우고 옮긴다.
    """
    staging = raw / ".download"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [*runtime.command("yt-dlp"), "--no-playlist", "-f", fmt,
             "-o", str(staging / stem) + ".%(ext)s", url],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        files = [path for path in staging.iterdir() if path.is_file()]
        if result.returncode != 0 or not files:
            return None, (result.stderr or "")
        # 여러 개가 남으면 가장 큰 것이 본편이다 (.part 등 부산물 배제).
        downloaded = max(files, key=lambda path: path.stat().st_size)
        _remove_stale_sources(raw.parent, names, keep=downloaded.name)
        target = raw / downloaded.name
        if target.exists():
            target.unlink()
        downloaded.replace(target)
        return target, ""
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _has_video_stream(path: Path) -> bool:
    """영상 트랙이 있는 파일인가. 소리·영상을 한 번에 받은 뒤 가려낸다."""
    try:
        result = subprocess.run(
            [runtime.tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
    except FileNotFoundError:
        # ffprobe 가 없으면 확장자로 짐작한다. 정확도가 낮지만 여기서 멈추는
        # 것보다 낫다 — ffprobe 는 어차피 청크 분할에 필요하다.
        return path.suffix.lower() in (".mp4", ".mkv")
    return "video" in (result.stdout or "")


METADATA_NAME = "metadata.json"
"""yt-dlp 가 알려주는 영상 정보. 언어 근거로만 쓴다."""


def _trim_metadata(info: dict[str, Any]) -> dict[str, Any]:
    """info.json 에서 언어 판정에 쓸 것만 남긴다.

    통째로 두면 수백 KB 에 썸네일 URL 과 포맷 목록이 딸려 온다. 우리가 보는
    것은 넷뿐이다. 제목과 채널은 사람이 번들을 알아보라고 남긴다.
    """
    automatic = info.get("automatic_captions") or {}
    subtitles = info.get("subtitles") or {}
    playable_in_embed = info.get("playable_in_embed")
    return {
        "video_id": info.get("id"),
        "title": (info.get("title") or "")[:200],
        "channel": info.get("channel") or info.get("uploader"),
        "language": info.get("language"),
        "auto_caption_langs": sorted(k for k in automatic if k.endswith("-orig")),
        "subtitle_langs": sorted(subtitles)[:20],
        "chapters": info.get("chapters") or [],
        # 업로더가 외부 사이트 재생을 껐는지. yt-dlp 가 안 주면 None(판정 불가) —
        # 모르는 것을 차단으로 몰지 않는다. 뷰어 재생 가능 여부의 유일한 공짜
        # 근거라 register/subtitle 선행 검사가 이 필드만 본다.
        "playable_in_embed": playable_in_embed if isinstance(playable_in_embed, bool) else None,
    }


def _write_metadata_from_info(info_path: Path, raw: Path) -> Path | None:
    """staging 의 info.json 을 추려 raw/metadata.json 으로 남긴다."""
    try:
        info = _read_json(info_path)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(info, dict):
        return None
    target = raw / METADATA_NAME
    _write_json(target, _trim_metadata(info))
    return target


def _fetch_metadata(url: str, raw: Path) -> Path | None:
    """메타데이터만 따로 받는다. 미디어를 다시 받지 않으므로 몇 초로 끝난다.

    소리·영상이 이미 있어 통합 호출이 돌지 않은 번들에서만 쓴다. 실패해도
    파이프라인은 진행한다 — 언어 근거가 하나 없을 뿐이다.
    """
    try:
        result = subprocess.run(
            [*runtime.command("yt-dlp"), "--no-playlist", "--skip-download", "--dump-json", url],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0 or not (result.stdout or "").strip():
        return None
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(info, dict):
        return None
    target = raw / METADATA_NAME
    _write_json(target, _trim_metadata(info))
    return target


# 임베드 차단 선행 검사 -------------------------------------------------------
#
# 업로더가 외부 사이트 재생을 끈 영상은 뷰어에서 절대 재생되지 않는다
# (YouTube IFrame API 오류 101/150). 실측: 106분 강연을 전사하고 한국어 자막
# 1121문장을 다 만든 뒤에야 이 사실을 알았다 — Gemini 호출과 전사 시간을
# 전부 버렸다. `playable_in_embed` 는 `--dump-json` 몇 초로 공짜로 안다.

EMBED_BLOCKED_NOTICE = (
    "이 영상은 업로더가 외부 사이트 재생을 허용하지 않아 CuePrecise 뷰어에서 "
    "재생되지 않습니다. 분석을 시작하지 않았습니다. YouTube 페이지 위에 자막을 "
    "얹는 브라우저 확장 프로그램을 준비하고 있습니다. "
    "영상 내용을 질문하거나 요약·타임스탬프 목차·스크립트 같은 정리 파일을 "
    "만드는 기능은 그대로 쓸 수 있습니다. 그대로 진행하려면 cueprecise_register 에 "
    "allow_blocked_embed: true 를 주십시오(명령줄은 --allow-blocked-embed)."
)

EMBED_BLOCKED_SUBTITLE_NOTICE = (
    "이 영상은 업로더가 외부 사이트 재생을 허용하지 않아 CuePrecise 뷰어에서 "
    "재생되지 않습니다. 자막을 만들어도 영상 위에 얹어 볼 수 없어 자막 작업을 "
    "시작하지 않았습니다. YouTube 페이지 위에 자막을 얹는 브라우저 확장 "
    "프로그램을 준비하고 있습니다. 자막을 미리 만들어 두려면 cueprecise_subtitle 에 "
    "allow_blocked_embed: true 를 주십시오."
)


def embed_playability(bundle: Path) -> bool | None:
    """캐시된 `raw/metadata.json` 만 본다. 네트워크를 쓰지 않는다.

    `playable_in_embed` 키가 없는 번들(이 기능 이전에 만든 번들, 또는
    yt-dlp 가 안 준 경우)은 판정 불가 -> `None`. 판정 불가는 차단하지 않는다.
    """
    path = bundle / "raw" / METADATA_NAME
    if not path.exists():
        return None
    try:
        payload = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("playable_in_embed")
    return value if isinstance(value, bool) else None


def _preflight_embed_block(bundle: Path, url: str, *,
                           allow_blocked_embed: bool) -> dict[str, Any] | None:
    """등록 전에 임베드 재생 가능 여부를 판정한다. 막혔으면 차단 결과를 돌려준다.

    전사가 이미 끝난 번들은 검사하지 않는다 — 이미 쓴 Gemini 호출은 되돌릴 수
    없고, 남은 단계(merge/render/chapters/index)는 Gemini 도 다운로드도 쓰지
    않으므로 막을 이유가 없다. `--skip-video`·캐시 재사용 경로는 이 판정과
    무관하게 그대로 동작한다 — 여기서 손대는 것은 최초 등록 여부뿐이다.
    """
    if allow_blocked_embed:
        return None
    if (bundle / "derived" / "transcript.json").exists():
        return None
    playable = embed_playability(bundle)
    if playable is None:
        # 아직 모른다. 미디어는 받지 않고 메타데이터만 몇 초짜리로 받는다.
        raw = bundle / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        _fetch_metadata(url, raw)
        playable = embed_playability(bundle)
    if playable is False:
        return {"blocked_embed": True, "playable_in_embed": False,
                "notice": EMBED_BLOCKED_NOTICE}
    return None


def _fetch_sources(url: str, raw: Path, *, want_video: bool,
                   want_captions: bool) -> tuple[dict[str, Path | None], str]:
    """yt-dlp 한 번으로 소리·영상·자막을 받는다.

    셋을 따로 받으면 같은 페이지를 세 번 해석한다 (실측 12.3초, 회당 약 4초).
    한 번에 요청하면 해석도 한 번이고 다운로드도 이어서 돈다 (실측 5.4초).

    성공 여부는 종료 코드가 아니라 **실제로 받아진 파일**로 판단한다. 자막
    하나가 실패해도 소리까지 실패로 처리하면 안 된다.
    """
    staging = raw / ".download"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    found: dict[str, Path | None] = {"audio": None, "video": None, "captions": None}
    try:
        fmt = AUDIO_FORMAT + ("," + VIDEO_FORMAT if want_video else "")
        command = [*runtime.command("yt-dlp"), "--no-playlist", "-f", fmt]
        if want_captions:
            command += ["--write-auto-sub", "--sub-langs",
                        ",".join(fetch_youtube.ORIGINAL_LANGS),
                        "--convert-subs", "srt"]
        # 메타데이터는 같은 호출에 얹는다. 왕복이 늘지 않는다.
        command += ["--write-info-json"]
        command += ["-o", str(staging / "media") + ".%(format_id)s.%(ext)s", url]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)

        media: list[Path] = []
        caption_candidates: list[Path] = []
        info: Path | None = None
        for path in sorted(staging.iterdir()):
            if not path.is_file():
                continue
            name = path.name.lower()
            if name.endswith(".info.json"):
                # 포맷마다 한 벌씩 나올 수 있다. 내용이 같으므로 하나만 쓴다.
                # media 로 새면 가장 큰 파일 규칙에 걸려 오디오로 오인된다.
                if info is None:
                    info = path
            elif path.suffix.lower() == ".srt":
                caption_candidates.append(path)
            elif path.suffix.lower() != ".part":
                media.append(path)
        preferred_language = None
        if info is not None:
            _write_metadata_from_info(info, raw)
            try:
                preferred_language = _read_json(info).get("language")
            except (OSError, json.JSONDecodeError, AttributeError):
                preferred_language = None
        if caption_candidates:
            found["captions"] = fetch_youtube._pick(
                caption_candidates, fetch_youtube.ORIGINAL_LANGS,
                preferred_language=preferred_language)

        for path in sorted(media, key=lambda item: item.stat().st_size, reverse=True):
            kind = "video" if want_video and _has_video_stream(path) else "audio"
            if found[kind] is None:
                found[kind] = path

        moved: dict[str, Path | None] = {"audio": None, "video": None,
                                         "captions": found["captions"]}
        for kind, stem, names in (("audio", "source", audio.AUDIO_NAMES),
                                  ("video", "source_video", visual.VIDEO_NAMES)):
            source = found[kind]
            if source is None:
                continue
            target = raw / (stem + source.suffix)
            _remove_stale_sources(raw.parent, names, keep=target.name)
            if target.exists():
                target.unlink()
            source.replace(target)
            moved[kind] = target
        if moved["captions"] is not None:
            # staging 은 곧 지워지므로 자막은 여기서 읽어 둔다.
            moved["captions"] = _stage_captions(moved["captions"], raw)
        return moved, (result.stderr or "")
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _stage_captions(srt: Path, raw: Path) -> Path:
    """받아둔 srt 를 captions.json 으로 옮긴다.

    `video_id` 는 **번들 이름**으로 덮어쓴다. `payload_from_srt` 는 파일 이름
    (`<video_id>.<lang>.srt`)에서 뽑는데, 통합 취득은 포맷 id 로 이름을 짓기
    때문에(`media.251-2.ko-orig.srt`) 그대로 두면 `media.251-2` 가 들어가고
    `merge` 가 "video_id 가 다릅니다" 로 멈춘다.
    """
    payload = fetch_youtube.payload_from_srt(srt)
    payload["video_id"] = raw.parent.name
    target = raw / "captions.json"
    fetch_youtube.write_payload(payload, target)
    return target


def _pin_captions_video_id(captions: Path, video_id: str) -> None:
    """자막의 video_id 를 번들 이름에 맞춘다. 어긋나면 merge 가 멈춘다."""
    try:
        payload = _read_json(captions)
    except (OSError, json.JSONDecodeError):
        return
    if payload.get("video_id") != video_id:
        payload["video_id"] = video_id
        _write_json(captions, payload)


def stage_fetch(bundle: Path, url: str, *, force: bool = False,
                video: bool = True) -> dict[str, Any]:
    """오디오·영상·자막을 **한 번의 yt-dlp 호출로** 받는다. Gemini 호출 없음.

    영상과 자막은 실패해도 치명이 아니다. 영상은 나중에 `ensure_video` 가,
    자막은 `fetch_youtube.fetch` 의 폴백이 다시 시도한다.
    """
    raw = bundle / "raw"
    captions = raw / "captions.json"
    raw.mkdir(parents=True, exist_ok=True)

    source = audio.source_audio(bundle)
    existing_video = visual.source_video(bundle)
    need_audio = force or source is None
    need_video = video and (force or existing_video is None)
    need_captions = force or not captions.exists()

    if need_audio or need_video:
        got, error = _fetch_sources(url, raw, want_video=need_video,
                                    want_captions=need_captions)
        if need_audio and got["audio"] is None:
            # 기존 원본이 있었다면 그대로 살아 있다.
            raise StageError("오디오 다운로드 실패: " + error[-500:])
        if got["audio"] is not None:
            source = audio.source_audio(bundle)
            _log("  오디오 %.1fMB (%s)" % (source.stat().st_size / 1048576, source.name))
        else:
            _log("  오디오 재사용 (%s)" % source.name)
        if need_video:
            if got["video"] is None:
                tail = error.strip().splitlines()
                _log("  경고: 영상 취득 실패, 프레임 추출을 건너뛴다 (%s)"
                     % (tail[-1][:200] if tail else "원인 불명"))
            else:
                _log("  영상 %.1fMB (%s)"
                     % (got["video"].stat().st_size / 1048576, got["video"].name))
                if force:
                    # 옛 영상에서 뽑아둔 프레임은 새 영상과 무관하다.
                    shutil.rmtree(raw / "frames", ignore_errors=True)
        if need_captions and got["captions"] is not None:
            need_captions = False
    else:
        _log("  오디오 재사용 (%s)" % source.name)
        if existing_video is not None:
            _log("  영상 재사용 (%s)" % existing_video.name)

    if need_captions:
        # 자막이 없는 경우가 번역문 검사의 사각지대다. 이 갈래는 어차피
        # yt-dlp 를 부르므로, 메타데이터가 없으면 여기서 같이 받아 둔다.
        # 소리·영상을 재사용한 갈래에서는 부르지 않는다 (호출 0 보장).
        if not (raw / METADATA_NAME).exists():
            _fetch_metadata(url, raw)
        # 원어 자동자막이 같이 안 왔을 때만 한 번 더 시도한다 (사람이 올린 자막).
        try:
            metadata = raw / METADATA_NAME
            preferred_language = None
            if metadata.exists():
                try:
                    preferred_language = _read_json(metadata).get("language")
                except (OSError, json.JSONDecodeError, AttributeError):
                    preferred_language = None
            fetch_youtube.fetch(url, captions,
                                preferred_language=preferred_language)
            _pin_captions_video_id(captions, bundle.name)
        except Exception as error:  # 자막은 선택 자료다. 없어도 파이프라인은 진행한다.
            _log("  경고: 자막 취득 실패, 라틴 문자 용어 복원을 건너뛴다 (%s)" % error)
            # 자막이 원래 없는 영상과 취득이 고장난 것은 사람이 할 일이 다르다.
            # 0 cue 만 남기면 구분할 수 없으므로 이유를 함께 적는다.
            _write_json(captions, {"source": "youtube", "language": None,
                                   "original": False, "error": str(error)[:300],
                                   "video_id": bundle.name, "cues": []})

    payload = _read_json(captions) if captions.exists() else {"cues": []}
    cue_count = len(payload.get("cues", []))
    _log("  자막 %d cues (%s)" % (cue_count, payload.get("language") or "없음"))
    script = _metadata_script(bundle)
    _log("  영상 원어(메타데이터) %s" % (script or "불명"))
    found = visual.source_video(bundle)
    return {"source_audio": str(source), "captions": str(captions), "cues": cue_count,
            "captions_language": payload.get("language"),
            "metadata_script": script,
            "video": str(found) if found else None}


def _plan_config(job: dict[str, Any]) -> dict[str, Any]:
    """저장된 config 에서 계획에 영향을 주는 항목만 남긴다.

    `diarization` 은 Gemini 요청에 닿은 적이 없는 죽은 값이었고 지금은 계획에서
    빠졌다. 옛 job.json 에는 아직 남아 있으므로 비교 전에 떼어낸다. 그러지
    않으면 키 하나 때문에 계획을 다시 세워 완료된 청크를 전부 다시 부른다.
    """
    config = dict(job.get("config", {}))
    config.pop("diarization", None)
    return config


def _resolve_chunk_plan(bundle: Path, requested_max: float | None,
                        requested_target: float | None) -> tuple[float, float | None]:
    """청크 상한과 기준 길이를 정한다. 명시한 값이 가장 우선이다.

    명시하지 않았으면 이 번들이 이미 쓴 값을 이어 쓴다. 기본값이 바뀌어도 기존
    번들의 계획이 그대로여야, 재등록이 끝난 전사를 처음부터 다시 사지 않는다
    (`stage_plan` 은 설정이 다르면 계획을 새로 세운다). 옛 번들에는 기준 길이가
    없으니 None, 곧 옛 분할 규칙이다. 계획이 없는 새 번들만 현재 기본값을 쓴다.

    상한만 명시하면 그 상한 하나로 나눈다(기준 길이 없음). 예전부터 있던
    `--chunk-max-secs` 의 뜻을 바꾸지 않기 위해서다.
    """
    previous: dict[str, Any] | None = None
    job_path = bundle / "job.json"
    if job_path.exists():
        try:
            config = _read_json(job_path).get("config", {})
        except (OSError, ValueError):
            config = None
        cap = config.get("chunk_max_secs") if isinstance(config, dict) else None
        if isinstance(cap, (int, float)) and cap > 0:
            previous = config

    if requested_max is not None:
        chunk_max = float(requested_max)
    elif previous is not None:
        chunk_max = float(previous["chunk_max_secs"])
    else:
        chunk_max = audio.DEFAULT_CHUNK_MAX_SECS

    if requested_target is not None:
        target: float | None = float(requested_target)
    elif requested_max is not None:
        target = None
    elif previous is not None:
        value = previous.get("chunk_target_secs")
        target = float(value) if isinstance(value, (int, float)) and value > 0 else None
    else:
        target = audio.DEFAULT_CHUNK_TARGET_SECS
    return chunk_max, target


def stage_plan(bundle: Path, url: str, *, chunk_max_secs: float, overlap_secs: float,
               language_codes: list[str] | None,
               force: bool = False,
               chunk_target_secs: float | None = None) -> dict[str, Any]:
    """청크 계획과 분할. Gemini 호출 없음."""
    job_path = bundle / "job.json"
    source = audio.source_audio(bundle)
    if source is None:
        raise StageError("raw 에 원본 오디오가 없습니다. fetch 단계를 먼저 실행하세요.")

    config = {"chunk_max_secs": chunk_max_secs, "overlap_secs": overlap_secs,
              "language_codes": language_codes}
    if chunk_target_secs is not None:
        config["chunk_target_secs"] = chunk_target_secs

    if job_path.exists() and not force:
        job = _read_json(job_path)
        if (job.get("input", {}).get("fingerprint") == audio.file_fingerprint(source)
                and _plan_config(job) == config):
            # 전사가 끝난 청크는 오디오가 없는 것이 정상이다 (_release_chunks).
            # 아직 전사할 청크만 다시 뽑는다. 전부 뽑으면 재등록할 때마다 ffmpeg 로
            # 청크를 다시 만들었다가 전사 뒤에 또 지우게 된다.
            missing = [c for c in _pending_chunks(job, bundle)
                       if not (bundle / c["path"]).exists()]
            if missing:
                audio.extract_chunks(source, bundle, missing)
            _log("  기존 계획 재사용: 청크 %d개" % len(job["chunks"]))
            return job
        _log("  fingerprint/config 변경 감지, 계획을 다시 세운다")
        previous = job
    else:
        previous = None

    job = audio.create_job(
        source, bundle, bundle.name, url,
        chunk_max_secs=chunk_max_secs, overlap_secs=overlap_secs,
        language_codes=language_codes, chunk_target_secs=chunk_target_secs,
    )
    carried = _carry_chunk_progress(previous, job, bundle)
    if carried:
        _save_job(bundle, job)
        _log("  청크 %d개 (완료 기록 %d개 보존)" % (len(job["chunks"]), carried))
    else:
        _log("  청크 %d개" % len(job["chunks"]))
    return job


def _carry_chunk_progress(previous: dict[str, Any] | None, job: dict[str, Any],
                          bundle: Path) -> int:
    """경계가 그대로인 청크의 완료 기록을 새 계획으로 옮긴다.

    재계획은 설정이 바뀌었을 때만 돈다. 그런데 바뀐 설정이 청크 경계와 무관한
    것이면(예: 나중에 추가된 필드) 이미 끝낸 전사가 그대로 유효한데도 장부만
    `planned` 로 초기화돼 왔다. 그러면 `status` 가 0/N 을 보고하고, 사람은
    분석이 안 된 줄 알고 다시 돌린다.

    경계(start/end)와 전사 파일이 모두 그대로일 때만 옮긴다. 경계가 옮겨갔으면
    옛 전사는 시각이 어긋나므로 넘기지 않는다. 실제로 그 응답을 다시 써도
    되는지는 transcribe 단계의 `_reusable_raw` 가 응답 원문의 꼬리표로 다시
    판정하므로, 여기서 옮긴 기록이 잘못된 재사용을 만들지는 않는다.
    """
    if not previous:
        return 0
    by_bounds = {(float(c["start"]), float(c["end"])): c
                 for c in previous.get("chunks") or []}
    carried = 0
    for chunk in job["chunks"]:
        old = by_bounds.get((float(chunk["start"]), float(chunk["end"])))
        if not old or old.get("status") != "complete":
            continue
        if not (bundle / chunk["transcript_path"]).exists():
            continue
        chunk["status"] = "complete"
        chunk["attempts"] = old.get("attempts", chunk.get("attempts", 0))
        carried += 1
    if carried and carried == len(job["chunks"]):
        job["status"] = "complete"
    elif carried:
        job["status"] = "partial"
    return carried


def _pending_chunks(job: dict[str, Any], bundle: Path) -> list[dict[str, Any]]:
    pending = []
    for chunk in job["chunks"]:
        done = chunk["status"] == "complete" and (bundle / chunk["transcript_path"]).exists()
        if not done:
            pending.append(chunk)
    return pending


def _raw_path(bundle: Path, chunk: dict[str, Any]) -> Path:
    """청크 응답 원문 경로. transcript_path 와 같은 자리에 .raw.json 으로 둔다."""
    transcript = str(chunk["transcript_path"])
    stem = transcript[: -len(".json")] if transcript.endswith(".json") else transcript
    return bundle / (stem + ".raw.json")


def _raw_meta(job: dict[str, Any], chunk: dict[str, Any], langs: str) -> dict[str, Any]:
    """응답 원문에 함께 저장할 꼬리표. 나중에 재사용해도 되는지 판단할 근거다."""
    return {
        "requested_langs": langs,
        "fingerprint": job.get("input", {}).get("fingerprint"),
        "chunk_index": chunk["index"],
        "chunk_start": chunk["start"],
        "chunk_end": chunk["end"],
    }


# 번역문 가드 ------------------------------------------------------------------
#
# Gemini 는 소리가 흐릿하면 "받아적기" 대신 "알아듣고 다른 언어로 다시 쓰기" 로
# 미끄러진다 (실측: DECISIONS/claude.md 2026-08-31). 번역문은 단어 수도 많고
# 문장도 자연스러워 사람 눈에는 정상으로 보이지만 원문 근거로 쓸 수 없다.
#
# 판정은 **문자 종류**로 한다. 한국어를 특별 취급하지 않는다 — 일본어 영상이
# 영어로 번역돼 와도 같은 규칙으로 잡힌다. 근거 둘 다 이미 공짜로 가진 자료다.
#   1. 같은 시간대 원어 자막의 문자 종류와 전사의 문자 종류가 다르다
#   2. 자막이 없어도, 요청한 언어의 문자 종류와 전사가 다르다
# 임계값은 영어 용어가 섞인 한국어 강의를 오탐하지 않게 잡는다.

_TRANSLATION_MIN_CHARS = 40
"""이보다 짧은 표본은 근거로 쓰지 않는다."""

_TRANSLATION_CAPTION_MIN_CHARS = 20
"""자막 표본의 최소 길이. 실제 자막 파일은 수천 자라 넉넉히 통과한다."""

_TRANSLATION_DOMINANT_SHARE = 0.3
"""이 비율을 넘는 문자 종류가 그 글의 문자 체계다."""

_TRANSLATION_TRACE_SHARE = 0.05
"""기대한 문자가 이보다 적으면 그 언어를 받아적은 것이 아니다."""

# 언어 코드 앞자리 -> 그 언어가 쓰는 문자 종류. 여기 없는 언어는 요청 언어만
# 으로는 판정하지 않는다 (자막 근거가 있으면 그것으로 판정한다).
_LANGUAGE_SCRIPTS: dict[str, str] = {
    "ko": "hangul", "ja": "japanese", "zh": "han", "yue": "han",
    "ru": "cyrillic", "uk": "cyrillic", "bg": "cyrillic", "sr": "cyrillic",
    "be": "cyrillic", "mk": "cyrillic", "kk": "cyrillic", "ky": "cyrillic",
    "tg": "cyrillic", "mn": "cyrillic",
    "el": "greek", "he": "hebrew", "yi": "hebrew",
    "ar": "arabic", "fa": "arabic", "ur": "arabic", "ps": "arabic",
    "sd": "arabic", "ug": "arabic", "ku": "arabic",
    "hi": "devanagari", "mr": "devanagari", "ne": "devanagari",
    "sa": "devanagari",
    "bn": "bengali", "as": "bengali",
    "pa": "gurmukhi", "gu": "gujarati", "or": "oriya",
    "ta": "tamil", "te": "telugu", "kn": "kannada", "ml": "malayalam",
    "si": "sinhala", "dv": "thaana",
    "th": "thai", "lo": "lao", "bo": "tibetan", "my": "myanmar",
    "km": "khmer", "am": "ethiopic", "ti": "ethiopic",
    "ka": "georgian", "hy": "armenian",
    "en": "latin", "de": "latin", "fr": "latin", "es": "latin",
    "pt": "latin", "it": "latin", "nl": "latin", "pl": "latin",
    "tr": "latin", "id": "latin", "vi": "latin", "sv": "latin",
    "cs": "latin", "sk": "latin", "sl": "latin", "hr": "latin",
    "bs": "latin", "ro": "latin", "hu": "latin", "fi": "latin",
    "et": "latin", "lv": "latin", "lt": "latin", "da": "latin",
    "no": "latin", "nb": "latin", "nn": "latin", "is": "latin",
    "ga": "latin", "cy": "latin", "ca": "latin", "eu": "latin",
    "gl": "latin", "sq": "latin", "az": "latin", "uz": "latin",
    "tk": "latin", "ms": "latin", "tl": "latin", "fil": "latin",
    "jv": "latin", "su": "latin", "sw": "latin", "af": "latin",
    "zu": "latin", "xh": "latin", "yo": "latin", "ig": "latin",
    "ha": "latin", "so": "latin", "mt": "latin", "haw": "latin",
    "mi": "latin", "la": "latin", "eo": "latin",
}

# 유니코드 블록 -> 문자 종류. 시작 코드 오름차순으로 두고 이분 탐색한다.
# 언어를 늘려도 글자당 비교 횟수는 로그로만 는다 (긴 elif 사슬을 대신한다).
_SCRIPT_RANGES: tuple[tuple[int, int, str], ...] = (
    (0x0370, 0x03FF, "greek"),
    (0x0400, 0x04FF, "cyrillic"),
    (0x0530, 0x058F, "armenian"),
    (0x0590, 0x05FF, "hebrew"),
    (0x0600, 0x06FF, "arabic"),
    (0x0700, 0x074F, "syriac"),
    (0x0750, 0x077F, "arabic"),
    (0x0780, 0x07BF, "thaana"),
    (0x0900, 0x097F, "devanagari"),
    (0x0980, 0x09FF, "bengali"),
    (0x0A00, 0x0A7F, "gurmukhi"),
    (0x0A80, 0x0AFF, "gujarati"),
    (0x0B00, 0x0B7F, "oriya"),
    (0x0B80, 0x0BFF, "tamil"),
    (0x0C00, 0x0C7F, "telugu"),
    (0x0C80, 0x0CFF, "kannada"),
    (0x0D00, 0x0D7F, "malayalam"),
    (0x0D80, 0x0DFF, "sinhala"),
    (0x0E00, 0x0E7F, "thai"),
    (0x0E80, 0x0EFF, "lao"),
    (0x0F00, 0x0FFF, "tibetan"),
    (0x1000, 0x109F, "myanmar"),
    (0x10A0, 0x10FF, "georgian"),
    (0x1200, 0x139F, "ethiopic"),
    (0x1780, 0x17FF, "khmer"),
    (0x3040, 0x30FF, "japanese"),      # 히라가나·가타카나
    (0x3131, 0x318E, "hangul"),        # 호환 자모 (가나 범위와 겹치지 않는다)
    (0x4E00, 0x9FFF, "han"),           # 한자
    (0xAC00, 0xD7A3, "hangul"),        # 완성형 한글
    (0xFB50, 0xFDFF, "arabic"),
    (0xFE70, 0xFEFF, "arabic"),
)

_SCRIPT_STARTS: tuple[int, ...] = tuple(start for start, _, _ in _SCRIPT_RANGES)


def _script_counts(text: str) -> dict[str, int]:
    """글자를 문자 종류별로 센다. 숫자·기호·공백은 세지 않는다."""
    counts: dict[str, int] = {}
    for char in text:
        code = ord(char)
        if code < 0x80:                       # ASCII 는 표를 뒤질 것도 없다
            name = "latin" if char.isalpha() else None
        else:
            index = bisect_right(_SCRIPT_STARTS, code) - 1
            name = None
            if index >= 0:
                start, end, found = _SCRIPT_RANGES[index]
                if code <= end:
                    name = found
        if name is not None:
            counts[name] = counts.get(name, 0) + 1
    return counts


def _dominant_script(text: str) -> str | None:
    """그 글의 문자 체계. 어느 것도 뚜렷하지 않으면 None.

    일본어는 한자를 섞어 쓰므로 가나가 조금이라도 뚜렷하면 japanese 로 본다.
    그러지 않으면 한자 비중이 큰 일본어 문장이 중국어로 잡힌다.
    """
    counts = _script_counts(text)
    total = sum(counts.values())
    if not total:
        return None
    if counts.get("japanese", 0) / total >= _TRANSLATION_TRACE_SHARE:
        return "japanese"
    name, count = max(counts.items(), key=lambda item: item[1])
    return name if count / total >= _TRANSLATION_DOMINANT_SHARE else None


def _script_share(text: str, script: str) -> float:
    counts = _script_counts(text)
    total = sum(counts.values())
    if not total:
        return 0.0
    share = counts.get(script, 0)
    if script == "japanese":
        # 가나 없이 한자만 나온 구간도 일본어일 수 있다.
        share += counts.get("han", 0)
    return share / total


def _requested_script(langs: str) -> str | None:
    """요청한 언어들이 한 문자 체계로 모이면 그 이름."""
    scripts = {_LANGUAGE_SCRIPTS.get(code.strip().lower().split("-")[0])
               for code in langs.split(",") if code.strip()}
    scripts.discard(None)
    return scripts.pop() if len(scripts) == 1 else None


def _captions_are_original(language: str | None) -> bool:
    """그 자막이 영상의 원어 트랙인가.

    `-orig` 만 원어다. `ko` / `en` 같은 트랙은 YouTube 가 기계 번역한 것일 수
    있고, 실제로 영어 영상에 `ko` 를 요청하면 한국어 번역 자막이 내려온다.
    번역된 자막을 원어 근거로 쓰면 멀쩡한 전사를 번역문으로 오판해 막는다.
    """
    return bool(language) and str(language).endswith("-orig")


def _metadata_script(bundle: Path) -> str | None:
    """yt-dlp 가 말하는 이 영상의 원어. 모르면 None.

    두 가지만 본다. 둘 다 **소리에 대한 정보**다.

    1. `language` — 업로더가 붙였거나 YouTube 가 판정한 원어
    2. `automatic_captions` 의 `*-orig` 트랙 — YouTube 자체 음성 인식이 어느
       언어로 알아들었는가

    제목과 설명글의 문자는 **일부러 쓰지 않는다.** 한국어 강의에 영어 제목을
    다는 일이 흔하고(그 반대도 있다), 글자와 말이 어긋나면 멀쩡한 전사를
    번역문으로 오판해 막게 된다. 없던 실패를 만드는 근거는 쓰지 않는다.
    """
    path = bundle / "raw" / METADATA_NAME
    if not path.exists():
        return None
    try:
        payload = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    declared = payload.get("language")
    if isinstance(declared, str) and declared.strip():
        found = _requested_script(declared)
        if found is not None:
            return found
    for code in payload.get("auto_caption_langs") or []:
        if not isinstance(code, str):
            continue
        found = _requested_script(code[: -len("-orig")] if code.endswith("-orig") else code)
        if found is not None:
            return found
    return None


def _expected_script(*, captions: str, langs: str,
                     captions_language: str | None,
                     metadata_script: str | None = None) -> str | None:
    """이 구간의 전사가 어느 문자 체계여야 하는가. 모르면 None.

    근거를 센 것부터 본다. 원어 자막 > 사람이 지정한 언어 > 영상 메타데이터.
    메타데이터를 맨 뒤에 두는 이유는 앞의 둘이 이 영상에 직접 딸린 자료이고,
    메타데이터는 YouTube 의 판정이라 틀릴 여지가 조금 더 크기 때문이다.
    """
    if (_captions_are_original(captions_language)
            and len(captions) >= _TRANSLATION_CAPTION_MIN_CHARS):
        found = _dominant_script(captions)
        if found is not None:
            return found
    return _requested_script(langs) or metadata_script


def _looks_translated(transcript: str, *, captions: str, langs: str,
                      captions_language: str | None = None,
                      metadata_script: str | None = None) -> bool:
    """받아적기가 아니라 번역문으로 보이는가.

    기대하는 문자 체계를 정한 뒤, 전사에 그 문자가 사실상 없으면 번역문이다.
    """
    if len(transcript) < _TRANSLATION_MIN_CHARS:
        return False
    expected = _expected_script(captions=captions, langs=langs,
                                captions_language=captions_language,
                                metadata_script=metadata_script)
    if expected is None:
        return False
    return _script_share(transcript, expected) < _TRANSLATION_TRACE_SHARE


def _captions_evidence(bundle: Path) -> tuple[str, str | None]:
    """자막 본문과 그 언어. 언어를 모르면 근거로 쓰지 않는다."""
    path = bundle / "raw" / "captions.json"
    if not path.exists():
        return "", None
    try:
        payload = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return "", None
    cues = payload.get("cues", []) or []
    language = payload.get("language")
    if language is None:
        # `language` 가 없던 시절 파일. 그때는 ko-orig 만 받았다.
        source = str(payload.get("source", ""))
        language = source[len("youtube-"):] if source.startswith("youtube-") else None
    if payload.get("original") is False:
        # 폴백으로 받은 트랙. 번역일 수 있어 원어 근거로 쓰지 않는다.
        language = None
    return cues, language


def _captions_in_range(cues: list[dict[str, Any]], start: float, end: float) -> str:
    """그 구간과 겹치는 자막만 잇는다.

    영상 전체 자막과 청크 하나를 대조하면, 한국어 강의 중간의 영어 발표
    구간이나 음악 구간이 통째로 번역문으로 몰린다. 판단은 같은 시간대끼리
    한다.
    """
    parts = []
    for cue in cues:
        try:
            cue_start = float(cue.get("start", 0.0))
            cue_end = float(cue.get("end", cue_start))
        except (TypeError, ValueError):
            continue
        if cue_end >= start and cue_start <= end:
            parts.append(str(cue.get("text", "")))
    return " ".join(parts)


def _reusable_raw(bundle: Path, job: dict[str, Any], chunk: dict[str, Any],
                  langs: str) -> Path | None:
    """호출 없이 다시 파싱할 수 있는 저장된 응답.

    언어 설정뿐 아니라 입력 오디오와 청크 구간까지 같아야 쓴다. `--force` 로
    다시 받아 오디오 형식이 바뀌거나 `--chunk-max-secs` 를 고치면 경계가
    옮겨가는데, 그때 옛 응답을 그대로 쓰면 타임스탬프가 조용히 어긋난다.
    """
    path = _raw_path(bundle, chunk)
    if not path.exists():
        return None
    try:
        stored = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return None
    expected = _raw_meta(job, chunk, langs)
    if any(stored.get(key) != value for key, value in expected.items()):
        # 꼬리표가 없던 시절의 응답도 여기서 걸린다. 조용히 어긋난 결과를
        # 내느니 호출 한 번을 더 쓰는 편이 낫다. 원문은 그대로 남으므로
        # `transcribe.py --from-raw` 로 수동 복구할 수 있다.
        return None
    return path


def _is_daily_quota_error(error: BaseException) -> bool:
    """429 중에서도 '오늘 몫을 다 씀' 인지. 분당 한도 429 와 구분한다.

    서버는 429 본문에 `quotaId` 로 `GenerateRequestsPerDayPerProjectPerModel`
    같은 이름을 싣는다 (세부가 빠진 429 도 있다). 이름에 PerDay 가 있거나 본문이
    하루 한도를 말할 때만 일일 소진으로 본다. 근거가 없으면 장부를 건드리지
    않는다 — 분당 한도 429 로 하루를 통째로 막으면 안 된다.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, "status_code", None) or getattr(current, "code", None)
        text = str(current)
        if status == 429 or "RESOURCE_EXHAUSTED" in text:
            lowered = text.lower()
            if "perday" in lowered or "per day" in lowered or "per_day" in lowered:
                return True
        current = current.__cause__ or current.__context__
    return False


# 덮임 검증과 이어 받기 ------------------------------------------------------
#
# "API 가 완료라고 했다"는 완료의 근거가 아니다 (transcript_coverage docstring).
# 청크는 소리가 나는 구간을 단어가 덮었을 때만 완료다. 빠진 구멍이 있으면 실패로
# 버리지 않는다 — 첫 구멍 앞까지는 정상 결과로 두고, **구멍부터 청크 끝까지**를
# 새 청크로 계획에 끼워 같은 실행 안에서 이어 받는다. 구멍 뒤의 단어는 이어 받는
# 청크가 다시 받으므로 버린다. 그래야 청크들이 시각순 사슬로 남아 기존 겹침 병합
# (`speakers.reconcile_chunks`)을 그대로 쓴다. 이어 받은 청크는 `continues` 로
# 원래 청크를, `for_hole` 로 물어본 구멍을 가리킨다.


def _empty_tail_tolerant(chunk: dict[str, Any], produce) -> dict[str, Any]:
    """이어 받기 청크에서만 "단어 0개"를 정상 결과로 받아들인다.

    판정은 `_apply_coverage` 가 한다(같은 구멍을 두 번 물은 것이 된다). 원래
    청크의 빈 응답은 여전히 실패이므로 그대로 올려 보내 호출자의 복구 안내를 탄다.
    """
    try:
        return produce()
    except transcribe_mod.EmptyTranscriptionError:
        if chunk.get("continues") is None:
            raise
        return {"source": "gemini", "model": transcribe_mod.MODEL, "language_codes": None,
                "video_id": None, "words": []}


def _final_status(job: dict[str, Any]) -> str:
    """덮지 못한 구간이 남았으면 완료라고 하지 않는다 (CONTRACT §6)."""
    return "partial" if job.get("coverage_gaps") else "complete"


def _record_gap(job: dict[str, Any], chunk: dict[str, Any], hole: dict[str, Any],
                problem: str) -> None:
    job.setdefault("coverage_gaps", []).append(
        {"chunk_index": chunk["index"], "start": hole["start"], "end": hole["end"],
         "sound_secs": hole["sound_secs"], "unresolved": problem})
    _log("  경고: 청크 %d 의 %.1f~%.1f초(소리 %.0f초)에 단어가 없는데 메우지 못한다 — %s"
         % (chunk["index"], hole["start"], hole["end"], hole["sound_secs"], problem))


def _attach_continuation(bundle: Path, job: dict[str, Any], parent: dict[str, Any],
                         hole: dict[str, Any]) -> dict[str, Any] | None:
    """`hole` 부터 `parent` 끝까지를 새 청크로 계획한다. 못 하면 gap 으로 남긴다."""
    overlap = float(job.get("config", {}).get("overlap_secs") or audio.DEFAULT_OVERLAP_SECS)
    start = max(float(parent["start"]), float(hole["start"]) - overlap)
    end = float(parent["end"])
    root = int(parent.get("continues", parent["index"]))
    problem = None
    if end - start < coverage.MIN_CONTINUATION_SECS:
        problem = "남은 구간이 %.0f초로 너무 짧다" % (end - start)
    elif sum(1 for c in job["chunks"] if c.get("continues") == root) >= coverage.MAX_CONTINUATIONS:
        problem = "이어 받기 상한(%d회)에 도달했다" % coverage.MAX_CONTINUATIONS
    source = audio.source_audio(bundle)
    if problem is None and source is None:
        problem = "원본 오디오가 없어 구간을 잘라 낼 수 없다"
    if problem is not None:
        _record_gap(job, parent, hole, problem)
        return None
    index = max(int(chunk["index"]) for chunk in job["chunks"]) + 1
    chunk = {
        "index": index,
        "start": round(start, 6),
        "end": round(end, 6),
        "path": f"raw/audio/chunk-{index:03d}.mp3",
        "status": "planned",
        "attempts": 0,
        "transcript_path": f"raw/transcripts/chunk-{index:03d}.json",
        "error": None,
        "continues": root,
        "for_hole": [hole["start"], hole["end"]],
    }
    audio.extract_chunks(source, bundle, [chunk])
    job["chunks"].append(chunk)
    job["chunks"].sort(key=lambda item: (float(item["start"]), int(item["index"])))
    _log("  청크 %d: %.1f~%.1f초에 소리(%.0f초)는 있는데 단어가 없다. %.1f~%.1f초를 "
         "청크 %d 로 이어 받는다" % (parent["index"], hole["start"], hole["end"],
                                   hole["sound_secs"], start, end, index))
    return chunk


def _chunk_silences(bundle: Path, chunk: dict[str, Any]
                    ) -> tuple[list[tuple[float, float]] | None, list[tuple[float, float]] | None]:
    """청크 구간의 무음(절대, 청크 로컬). 원본 오디오가 없으면 (None, None).

    전사 검증의 근거는 이것 하나다: 응답 안 덩어리 고르기(`transcribe._split_misplaced`)
    와 덮임 판정(`transcript_coverage`)이 같은 측정을 쓴다.
    """
    start = float(chunk["start"])
    spans = coverage.silent_spans(audio.source_audio(bundle), start, float(chunk["end"]))
    if spans is None:
        return None, None
    return spans, [(a - start, b - start) for a, b in spans]


def _apply_coverage(bundle: Path, job: dict[str, Any], chunk: dict[str, Any],
                    result: dict[str, Any], caption_cues: list[dict[str, Any]],
                    silences: list[tuple[float, float]] | None
                    ) -> dict[str, Any] | None:
    """절대 시각 `result` 의 덮임을 판정해 기록한다. 이어 받을 청크를 돌려준다.

    빠진 구멍이 있으면 transcript 를 첫 구멍에서 자른다: 구멍 뒤 단어를 덜어 내고
    `chunk_end` 를 구멍 시작으로 고친다. 청크 병합은 `chunk_end` 를 다음 청크와의
    겹침 경계로 쓰므로, 요청 구간 끝을 그대로 두면 덮지도 않은 구간을 겹침으로
    오해한다.

    같은 구멍을 이미 이어 받기로 물었는데 또 비었으면(`for_hole` 과 겹침) 더 묻지
    않는다. 같은 답이 또 올 것이기 때문이다. 그렇다고 완료로 숨기지도 않는다 —
    말 없는 음악인지 빠진 말인지 가릴 근거가 없으니 `coverage_gaps` 로 남겨 사람이
    본다.
    """
    start, end = float(chunk["start"]), float(chunk["end"])
    report = coverage.assess(result["words"], chunk_start=start, chunk_end=end,
                             silences=silences, captions=caption_cues)
    result["coverage"] = report
    if report["verdict"] != "missing":
        return None
    root = int(chunk.get("continues", chunk["index"]))
    asked = [c["for_hole"] for c in job["chunks"]
             if c.get("continues") == root and c.get("for_hole")]

    def was_asked(hole: dict[str, Any]) -> bool:
        # 물어본 구멍 시작에서 거의 못 나아간 구멍이다. 조금이라도 메웠다면
        # (MIN_PROGRESS_SECS 이상) 남은 부분은 새 구멍이다.
        return any(hole["start"] < a + coverage.MIN_PROGRESS_SECS and hole["end"] > a
                   for a, _b in asked)

    fresh = None
    for hole in report["missing"]:
        if not was_asked(hole):
            fresh = hole
            break
        _record_gap(job, chunk, hole,
                    "두 번 물어도 단어가 없다(말 없는 음악·소음일 수도 있다)")
    if fresh is None:
        return None
    cut = float(fresh["start"])
    kept = [word for word in result["words"] if float(word["start"]) < cut]
    report["cut_at"] = round(cut, 3)
    report["dropped_after_cut"] = len(result["words"]) - len(kept)
    result["words"] = kept
    result["chunk_end"] = round(cut, 3)
    return _attach_continuation(bundle, job, chunk, fresh)


def _audit_completed_coverage(bundle: Path, job: dict[str, Any], langs: str,
                              caption_cues: list[dict[str, Any]]) -> bool:
    """덮임 판정이 없던 시절에 완료된 청크를 다시 확인한다. Gemini 호출 없음.

    저장된 응답 원문을 그대로 다시 읽을 수 있으면 청크를 다시 대기열에 넣는다 —
    본 경로가 호출 없이 다시 파싱하면서(망가진 꼬리 제거 포함) 판정한다. 원문을
    못 쓰면 저장된 transcript 로 판정만 한다. 무엇이든 바뀌었으면 True.
    """
    changed = False
    for chunk in list(job["chunks"]):
        path = bundle / chunk["transcript_path"]
        if chunk.get("status") != "complete" or not path.exists():
            continue
        try:
            transcript = _read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        if "coverage" in transcript:
            continue
        if _reusable_raw(bundle, job, chunk, langs) is not None:
            chunk["status"] = "planned"
            changed = True
            continue
        _apply_coverage(bundle, job, chunk, transcript, caption_cues,
                        _chunk_silences(bundle, chunk)[0])
        _write_json(path, transcript)
        changed = True
    return changed


def stage_transcribe(bundle: Path, job: dict[str, Any], *, ledger: Path, api_key: str,
                     daily_limit: int, rpm_limit: int | None,
                     request_interval: float, free_mode: bool = True,
                     transcriber=None, force: bool = False) -> dict[str, Any]:
    """청크별 Gemini 전사. 완료 청크도, 응답 원문이 남은 청크도 재호출하지 않는다.

    완료는 응답 상태가 아니라 덮임으로 판정한다. 끊긴 청크는 남은 꼬리를 새
    청크로 이어 받는다 (`_apply_coverage`).
    """
    caption_cues, captions_language = _captions_evidence(bundle)
    codes = job["config"]["language_codes"]
    langs = ",".join(codes) if codes else "auto"
    if _audit_completed_coverage(bundle, job, langs, caption_cues):
        _save_job(bundle, job)
    pending = _pending_chunks(job, bundle)
    if not pending:
        if force:
            # 조용히 아무것도 안 하면 사용자는 다시 받아쓴 줄 안다. 완료된
            # 청크를 여기서 재호출하지는 않는다 — 쿼터를 쓰는 결정은 사람이 한다.
            _log("  경고: --force 로는 이미 완료된 청크를 다시 전사하지 않는다. "
                 "정말 다시 받아쓰려면 plan 을 함께 돌려라 "
                 "(--stages plan,transcribe --force). 청크마다 Gemini 를 부른다.")
        _log("  전사 완료된 청크만 있음, 호출 없음")
        job["status"] = _final_status(job)
        _save_job(bundle, job)
        _release_chunks(bundle, job)
        return job

    metadata_script = _metadata_script(bundle)

    # 근거가 하나도 없으면 이 실행은 번역문을 잡지 못한다. 조용히 넘어가면
    # 사람은 검사를 통과한 줄 안다. 상태에도 남겨 나중에 확인할 수 있게 한다.
    all_captions = " ".join(str(cue.get("text", "")) for cue in caption_cues)
    guard_basis = _expected_script(captions=all_captions, langs=langs,
                                   captions_language=captions_language,
                                   metadata_script=metadata_script)
    job["translation_guard"] = "active" if guard_basis else "skipped"
    if guard_basis is None:
        _log("  경고: 원어 자막도, 지정 언어도, 영상 메타데이터도 없어 "
             "번역문 검사를 하지 않는다. --language 로 원어를 지정하면 검사한다")

    # 저장된 응답으로 되살릴 수 있는 청크는 쿼터 추정에서 뺀다.
    reusable = {} if force else {
        chunk["index"]: path
        for chunk in pending
        if (path := _reusable_raw(bundle, job, chunk, langs)) is not None
    }
    to_call = [chunk for chunk in pending if chunk["index"] not in reusable]
    if to_call:
        status_line = usage.preflight(ledger, api_key, len(to_call), daily_limit=daily_limit,
                                      rpm_limit=rpm_limit, free_mode=free_mode)
        _log(usage.format_status(status_line))

    job["status"] = "running"
    _save_job(bundle, job)
    calls_made = 0

    for chunk in pending:
        chunk_mp3 = bundle / chunk["path"]
        raw_path = _raw_path(bundle, chunk)
        stored = reusable.get(chunk["index"])
        silences_abs, silences_local = _chunk_silences(bundle, chunk)

        if stored is not None:
            try:
                result = _empty_tail_tolerant(
                    chunk, lambda: transcribe_mod.from_raw(stored, silences=silences_local))
            except Exception as error:
                safe_error = configuration.mask_secrets(str(error), api_key)
                chunk["status"] = "failed"
                chunk["error"] = safe_error[:500]
                job["status"] = "partial"
                _save_job(bundle, job)
                raise StageError(
                    "청크 %d: 저장된 응답으로 복구하지 못했습니다. 다시 호출하려면 "
                    "%s 를 삭제하고 재실행하세요. 원인: %s"
                    % (chunk["index"], raw_path, safe_error)
                ) from error
            _log("  청크 %d: 저장된 응답 재사용 (Gemini 호출 없음)" % chunk["index"])
        else:
            if not chunk_mp3.exists():
                raise StageError("청크 오디오가 없습니다: %s" % chunk_mp3)
            if calls_made:
                # 고정 간격으로 무조건 쉬면 분당 한도가 비어 있어도 기다린다.
                # 원장이 최근 1분 시도를 들고 있으므로 창이 찼을 때만 쉰다.
                delay = (usage.seconds_until_slot(ledger, api_key, rpm_limit=rpm_limit)
                         if rpm_limit else request_interval)
                if delay > 0:
                    _log("  분당 한도가 차 %.0f초 기다린다" % delay)
                    time.sleep(delay)
            if calls_made >= len(to_call):
                # 실행 중에 계획에 들어온 이어 받기 청크다. 처음 사전 점검은 이
                # 호출을 세지 않았으므로 한 번 더 점검한다.
                usage.preflight(ledger, api_key, 1, daily_limit=daily_limit,
                                rpm_limit=rpm_limit, free_mode=free_mode)
            chunk["attempts"] += 1
            chunk["status"] = "running"
            _save_job(bundle, job)  # 요청 직전 checkpoint
            usage.record_attempt(ledger, api_key)
            calls_made += 1
            def _count_extra(count: int) -> None:
                usage.record_attempt(ledger, api_key, count=count)

            try:
                result = _empty_tail_tolerant(chunk, lambda: (
                    transcriber(str(chunk_mp3), langs) if transcriber is not None
                    else transcribe_mod.transcribe(
                        str(chunk_mp3), langs, raw_path=raw_path,
                        meta=_raw_meta(job, chunk, langs), api_key=api_key,
                        on_extra_requests=_count_extra, silences=silences_local)))
            except Exception as error:
                safe_error = configuration.mask_secrets(str(error), api_key)
                chunk["status"] = "failed"
                chunk["error"] = safe_error[:500]
                job["status"] = "partial"
                _save_job(bundle, job)
                hint = ""
                if _is_daily_quota_error(error):
                    usage.mark_exhausted(ledger, api_key, daily_limit)
                    hint = (" Gemini 가 오늘 요청 한도를 다 썼다고 알렸다. 로컬 장부를 "
                            "한도(%d회)로 맞췄다. Pacific 자정에 초기화된 뒤 같은 명령을 "
                            "다시 실행하면 이어서 진행한다." % daily_limit)
                elif raw_path.exists():
                    hint = (" 응답 원문은 %s 에 남아 있으므로 재실행 시 호출 없이 "
                            "다시 시도한다." % raw_path)
                raise StageError(
                    "청크 %d 전사 실패. 완료된 청크는 보존된다. 같은 명령을 다시 "
                    "실행하면 이어서 진행한다.%s 원인: %s"
                    % (chunk["index"], hint, safe_error)
                ) from error

        text = " ".join(str(word.get("text", "")) for word in result["words"])
        in_range = _captions_in_range(caption_cues, float(chunk["start"]),
                                      float(chunk["end"]))
        if _looks_translated(text, captions=in_range, langs=langs,
                             captions_language=captions_language,
                             metadata_script=metadata_script):
            chunk["status"] = "failed"
            chunk["error"] = "번역문으로 보임"
            job["status"] = "partial"
            _save_job(bundle, job)
            raise StageError(
                "청크 %d 는 받아적기가 아니라 번역문으로 보인다 "
                "(전사 문자 체계 %s, 기대 %s). "
                "원문이 아니므로 근거로 쓸 수 없어 여기서 멈춘다 — 남은 청크의 "
                "호출을 아낀다. "
                "이어가려면 --language 로 원어를 지정하고 같은 명령을 다시 "
                "실행해라 (예: --language ko-KR). 언어를 바꾸면 config 가 달라져 "
                "이 영상의 청크를 전부 다시 부른다. 설정을 바꾸지 않고 다시 "
                "실행하면 저장된 응답을 그대로 다시 읽어 같은 판정이 나온다 "
                "(호출은 쓰지 않는다). 판정이 틀렸다면 그 언어를 --language 로 "
                "지정하거나 `python src/transcribe.py --from-raw %s <out.json>` "
                "로 호출 없이 수동 복구할 수 있다."
                % (chunk["index"], _dominant_script(text) or "불명",
                   _expected_script(captions=in_range, langs=langs,
                                    captions_language=captions_language,
                                    metadata_script=metadata_script) or "불명",
                   _raw_path(bundle, chunk))
            )

        offset = float(chunk["start"])
        for word in result["words"]:
            word["start"] = round(float(word["start"]) + offset, 3)
            word["end"] = round(float(word["end"]) + offset, 3)
        result.update({
            "video_id": job["video_id"],
            "chunk_index": chunk["index"],
            "chunk_start": chunk["start"],
            "chunk_end": chunk["end"],
        })
        if chunk.get("continues") is not None:
            result["continues"] = chunk["continues"]
        continuation = _apply_coverage(bundle, job, chunk, result, caption_cues,
                                       silences_abs)
        if continuation is not None:
            pending.append(continuation)
        _write_json(bundle / chunk["transcript_path"], result)
        chunk["status"] = "complete"
        chunk["error"] = None
        _save_job(bundle, job)
        repairs = len(result.get("timestamp_repairs", []))
        _log("  청크 %d: %d단어%s"
             % (chunk["index"], len(result["words"]),
                (", timestamp 보정 %d" % repairs) if repairs else ""))

    job["status"] = _final_status(job)
    _save_job(bundle, job)
    _release_chunks(bundle, job)
    return job


def _release_chunks(bundle: Path, job: dict[str, Any]) -> None:
    """모든 청크 전사가 끝나면 청크 오디오를 지운다.

    청크 오디오는 아직 전사하지 않은 청크를 Gemini 에 보낼 때만 쓴다. 저장된
    응답 원문을 다시 읽을 때도, assemble 이후 단계도 쓰지 않는다. 번들 용량의
    20~25% 를 차지한다.

    하나라도 남았으면 두고 본다 — 실패 후 이어 전사할 때 필요하다. 원본 오디오가
    없으면 청크가 유일한 오디오라 지우지 않는다 (`purge chunks` 와 같은 규칙).
    나중에 설정이 바뀌어 다시 전사해야 하면 `stage_plan` 이 원본에서 다시 뽑는다.
    """
    if _pending_chunks(job, bundle):
        return
    if audio.source_audio(bundle) is None:
        return
    folder = bundle / "raw" / "audio"
    if not folder.is_dir():
        return
    size_mb = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) / 1048576
    shutil.rmtree(folder, ignore_errors=True)
    _log("  전사가 끝나 청크 오디오를 지웠다 (%.1fMB 회수). 원본 오디오에서 다시 만들 수 있다"
         % size_mb)


def stage_assemble(bundle: Path, job: dict[str, Any]) -> dict[str, Any]:
    """청크 transcript 를 화자 정합해 하나로 잇는다. Gemini 호출 없음."""
    chunks = []
    for chunk in job["chunks"]:
        path = bundle / chunk["transcript_path"]
        if not path.exists():
            raise StageError(
                "청크 transcript 가 없습니다: %s. transcribe 단계를 먼저 실행하세요." % path)
        chunks.append(_read_json(path))

    # reconcile_chunks 가 transcript.json 형태를 그대로 돌려준다.
    # video_id 만 job 기준으로 확정한다.
    payload = speakers.reconcile_chunks(chunks,
                                        boundary_plan=boundaries.keep_plan(bundle, job))
    payload["video_id"] = job["video_id"]
    _write_json(bundle / "derived" / "transcript.json", payload)

    unresolved = sum(1 for w in payload["words"]
                     if w.get("speaker_status") == "unresolved")
    removed = payload.get("speaker_mapping", {}).get("duplicates_removed", 0)
    _log("  transcript %d단어, 화자 미확정 %d단어, overlap 중복 제거 %d"
         % (len(payload["words"]), unresolved, removed))
    stage_completeness(bundle, chunks, payload)
    return payload


def stage_completeness(bundle: Path, chunks: list[dict[str, Any]],
                       payload: dict[str, Any]) -> dict[str, Any]:
    """전사가 조용히 빠진 곳을 자막·청크 겹침으로 찾는다. Gemini 호출 없음.

    Gemini 는 `completed` 로 답하면서 청크의 앞이나 끝을 빠뜨린다. 판정과 근거는
    derived/coverage.json 에 남고, 경고는 에이전트에게 전달된다 (CONTRACT 17절).
    """
    cues, _language = _captions_evidence(bundle)
    result = completeness.check(chunks, payload["words"], cues or [],
                                video_id=payload.get("video_id"))
    _write_json(bundle / "derived" / "coverage.json", result)
    suspects = sum(1 for item in result["boundaries"] if item["suspect"])
    _log("  누락 점검: 구멍 %d곳, 청크 경계 의심 %d곳 (자막 %s)"
         % (len(result["holes"]), suspects, result["captions"]))
    return result


def stage_merge(bundle: Path) -> dict[str, Any]:
    """원어 YouTube 자막으로 누락 라틴 문자 용어를 복원한다. Gemini 호출 없음."""
    transcript = bundle / "derived" / "transcript.json"
    captions = bundle / "raw" / "captions.json"
    output = bundle / "derived" / "merged.json"
    if not transcript.exists():
        raise StageError("derived/transcript.json 이 없습니다. assemble 단계를 먼저 실행하세요.")
    if not captions.exists():
        _write_json(captions, {"source": "youtube", "language": None,
                               "video_id": bundle.name, "cues": []})
    merged = merge_mod.merge_files(transcript, captions, output)
    inserted = sum(1 for w in merged["words"] if w.get("origin") == "youtube")
    _log("  merged %d단어, youtube 삽입 %d" % (len(merged["words"]), inserted))
    return merged


def stage_render(bundle: Path, *, width: int) -> tuple[Path, Path]:
    """자막과 평문을 만든다. 단어 소실 0. Gemini 호출 없음."""
    source = bundle / "derived" / "merged.json"
    if not source.exists():
        source = bundle / "derived" / "transcript.json"
    if not source.exists():
        raise StageError("derived 전사가 없습니다. merge 또는 assemble 을 먼저 실행하세요.")
    srt, txt = render_mod.render(source, bundle / "derived" / "output", width)

    payload = _read_json(source)
    rendered = sum(len(cue.words) for cue in render_mod.build_cues(payload["words"], width))
    if rendered != len(payload["words"]):
        raise StageError("렌더 단어 소실: %d/%d" % (rendered, len(payload["words"])))
    _log("  %s, %s — %d단어 100%% 보존" % (srt.name, txt.name, rendered))
    return srt, txt


def stage_chapters(bundle: Path, *, url: str | None = None) -> dict[str, Any]:
    result = chapters.build(bundle, url=url)
    needs_titles = sum(1 for item in result["chapters"] if item["needs_title"])
    _log("  chapters %d개, host 제목 후보 %d개"
         % (len(result["chapters"]), needs_titles))
    return result


def ensure_video(bundle: Path, *, url: str | None = None) -> Path | None:
    """프레임을 뽑기 직전에만 영상을 확보한다. Gemini 호출 없음.

    기본 분석도 visual 단계가 포함되면 영상을 받는다. `--skip-video`를 사용했거나
    영상을 정리한 경우에는 프레임 요청 시점에 없는 것이 정상이다.
    URL 은 `job.json` 의 `input.source` 에 이미 있다 — 새 영속 설정을 만들지
    않는다. 이미 받아둔 영상은 그대로 쓰고 절대 지우지 않는다.
    """
    found = visual.source_video(bundle)
    if found is not None:
        return found
    if url is None:
        job_path = bundle / "job.json"
        if not job_path.exists():
            _log("  영상이 없고 job.json 도 없어 원본 URL 을 모른다. "
                 "fetch/plan 을 먼저 돌리거나 URL 을 직접 줘라")
            return None
        try:
            url = _read_json(job_path).get("input", {}).get("source")
        except (OSError, json.JSONDecodeError):
            url = None
        if not url:
            _log("  job.json 에 원본 URL 이 없다")
            return None
    _log("  영상이 없다. 프레임용으로 지금 받는다 (%s)" % url)
    raw = bundle / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    downloaded, error = _download(url, VIDEO_FORMAT, raw, "source_video",
                                  visual.VIDEO_NAMES)
    if downloaded is None:
        tail = error.strip().splitlines()
        _log("  경고: 영상 취득 실패 (%s)" % (tail[-1][:200] if tail else "원인 불명"))
        return None
    _log("  영상 %.1fMB (%s)" % (downloaded.stat().st_size / 1048576, downloaded.name))
    return visual.source_video(bundle)


def stage_visual(bundle: Path, *, at: list[float] | None = None,
                 max_frames: int = visual.DEFAULT_MAX_FRAMES,
                 url: str | None = None, acquire: bool = True,
                 keep_video: bool = False) -> dict[str, Any]:
    """화면 참조·복원 용어 시각의 프레임을 뽑는다 (CONTRACT 11절). Gemini 호출 없음.

    `acquire` 가 거짓이면 이미 받아둔 영상만 쓴다. `--skip-video` 로 껐는데
    여기서 곧바로 받아오면 그 옵션이 무의미해진다.

    프레임을 뽑고 나면 영상은 쓸 데가 없으므로 놓아준다 (`keep_video` 로 끈다).
    남는 것은 프레임 jpg 이고, 나중에 다른 시각이 필요하면 `ensure_video` 가
    `job.json` 의 원본 URL 로 다시 받는다.
    """
    # 전사가 없으면 visual.build 가 어차피 실패한다. 쓰지도 못할 영상을 먼저
    # 받아 버리지 않는다.
    if not any((bundle / "derived" / name).exists()
               for name in ("merged.json", "transcript.json")):
        raise StageError(
            "derived 전사가 없습니다. assemble/merge 단계를 먼저 실행하세요.")
    video_path = ensure_video(bundle, url=url) if acquire else visual.source_video(bundle)
    result = visual.build(bundle, at=at, max_frames=max_frames)
    if video_path is None and not result["frames"]:
        # 영상을 못 구한 것과 후보가 없던 것은 사용자가 할 일이 다르다.
        result["note"] = ("영상을 확보하지 못해 프레임을 뽑지 못했다. "
                          "후보 시각 %d개는 계산했다." % result["candidates_considered"])
        _write_json(bundle / "derived" / "frames.json", result)
    frames = result["frames"]
    if frames:
        ocr = sum(1 for frame in frames if frame.get("ocr_text"))
        _log("  프레임 %d장 / 후보 %d, OCR %d장"
             % (len(frames), result["candidates_considered"], ocr))
    else:
        _log("  프레임 0장 / 후보 %d — %s"
             % (result["candidates_considered"], result.get("note") or ""))
    if frames and not keep_video:
        released = _release_video(bundle)
        if released:
            _log("  영상 %s 를 지웠다 (%.1fMB 회수). 필요하면 원본 URL 로 다시 받는다"
                 % released)
    return result


def _release_video(bundle: Path) -> tuple[str, float] | None:
    """프레임을 다 뽑은 영상을 지운다. 다시 받을 수 없으면 두고 본다."""
    found = visual.source_video(bundle)
    if found is None:
        return None
    job_path = bundle / "job.json"
    source_url = None
    if job_path.exists():
        try:
            source_url = (_read_json(job_path).get("input") or {}).get("source")
        except (OSError, json.JSONDecodeError):
            source_url = None
    if not source_url:
        # 다시 받을 주소를 모르면 지우지 않는다. 되돌릴 수 없는 삭제다.
        return None
    size_mb = found.stat().st_size / 1048576
    found.unlink()
    return found.name, size_mb


def stage_index(bundle: Path) -> Path:
    """SQLite 색인을 만든다. Gemini 호출 없음."""
    index = context.build_index(bundle)
    _log("  %s" % index.name)
    return index


# ----------------------------------------------------------------------------- run

def run(url: str, *, bundle_root: Path = Path("data"),
        stages: tuple[str, ...] | None = None,
        chunk_max_secs: float | None = None,
        chunk_target_secs: float | None = None,
        overlap_secs: float = audio.DEFAULT_OVERLAP_SECS,
        language_codes: list[str] | None = None,
        width: int = DEFAULT_WIDTH, daily_limit: int = DEFAULT_DAILY_LIMIT,
        rpm_limit: int | None = DEFAULT_RPM_LIMIT,
        request_interval: float = DEFAULT_REQUEST_INTERVAL,
        ledger: Path | None = None, force: bool = False,
        video: bool = True, keep_video: bool = False,
        at: list[float] | None = None,
        max_frames: int = visual.DEFAULT_MAX_FRAMES,
        transcriber=None, api_key: str | None = None,
        allow_blocked_embed: bool = False,
        before_assemble=None) -> dict[str, Any]:
    """`before_assemble(bundle)` 은 assemble 직전에 부른다. MCP 백그라운드 등록이
    에이전트의 경계 검토를 기다리는 자리다 (mcp_server._await_boundaries)."""
    video_id = video_id_from_url(url)
    bundle = bundle_path(bundle_root, video_id)
    bundle.mkdir(parents=True, exist_ok=True)
    ledger = ledger or (Path(bundle_root) / "usage.json")
    summary: dict[str, Any] = {"video_id": video_id, "bundle": str(bundle), "stages": {}}
    selected = resolve_stages(stages)

    # 미디어를 받기도, Gemini 를 부르기도 전에 판정한다 (API 호출 수 절감이
    # 목적이다). `fetch` 단계가 선택되지 않았으면(예: 이미 받아둔 번들의
    # `transcribe`/`render`만 재실행) 여기서 새로 받을 미디어가 없으므로
    # 검사하지 않는다 — 그런 경로는 fetch가 이미 한 번 돌았을 때만 가능하고,
    # 그때 이미 이 검사를 통과했거나 사람이 강제한 것이다.
    if "fetch" in selected:
        block = _preflight_embed_block(bundle, url, allow_blocked_embed=allow_blocked_embed)
        if block is not None:
            summary.update(block)
            return summary

    job: dict[str, Any] | None = None

    # 번들 하나는 한 프로세스만 다룬다. 클라이언트가 여러 개 붙을 수 있어
    # (Claude Desktop, Gemini CLI, ...) 같은 영상을 동시에 등록하면 job.json 과
    # derived 산출물이 서로를 덮는다. 다른 작업이 쥐고 있으면 기다리지 않고
    # locking.BundleBusy 를 올린다 — 무엇이 도는 중인지 사람이 알아야 한다.
    with locking.bundle_lock(bundle, activity="register"):
        for stage in selected:
            _log("[%s]" % stage)
            if stage == "fetch":
                summary["stages"][stage] = stage_fetch(bundle, url, force=force, video=video)
            elif stage == "plan":
                plan_max, plan_target = _resolve_chunk_plan(bundle, chunk_max_secs,
                                                            chunk_target_secs)
                job = stage_plan(bundle, url, chunk_max_secs=plan_max,
                                 chunk_target_secs=plan_target,
                                 overlap_secs=overlap_secs, language_codes=language_codes,
                                 force=force)
                summary["stages"][stage] = {"chunks": len(job["chunks"])}
            elif stage == "transcribe":
                job = job if job is not None else _load_job(bundle)
                resolved_api_key = api_key or os.environ.get("GEMINI_API_KEY")
                if not resolved_api_key:
                    raise StageError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")
                job = stage_transcribe(bundle, job, ledger=ledger, api_key=resolved_api_key,
                                       daily_limit=daily_limit, rpm_limit=rpm_limit,
                                       request_interval=request_interval,
                                       transcriber=transcriber, force=force)
                summary["stages"][stage] = {"status": job["status"]}
                # 사용자에게 매번 말할 정보는 아니지만, 한도가 가까우면 에이전트가
                # 경고할 수 있도록 결과에 싣는다 (`warning` 이 있을 때만 전한다).
                summary["usage"] = usage.summary(ledger, resolved_api_key,
                                                 daily_limit=daily_limit)
            elif stage == "assemble":
                if before_assemble is not None:
                    before_assemble(bundle)
                job = job if job is not None else _load_job(bundle)
                payload = stage_assemble(bundle, job)
                summary["stages"][stage] = {"words": len(payload["words"])}
                coverage_path = bundle / "derived" / "coverage.json"
                if coverage_path.exists():
                    summary["coverage"] = completeness.summary(_read_json(coverage_path))
            elif stage == "merge":
                merged = stage_merge(bundle)
                summary["stages"][stage] = {
                    "words": len(merged["words"]),
                    "inserted": sum(1 for w in merged["words"] if w.get("origin") == "youtube"),
                }
            elif stage == "chapters":
                result = stage_chapters(bundle, url=url)
                summary["stages"][stage] = {
                    "chapters": len(result["chapters"]),
                    "needs_titles": sum(1 for item in result["chapters"] if item["needs_title"]),
                }
            elif stage == "render":
                srt, txt = stage_render(bundle, width=width)
                summary["stages"][stage] = {"srt": str(srt), "txt": str(txt)}
            elif stage == "visual":
                frames = stage_visual(bundle, at=at, max_frames=max_frames, url=url,
                                      acquire=video, keep_video=keep_video)
                summary["stages"][stage] = {
                    "frames": len(frames["frames"]),
                    "candidates": frames["candidates_considered"],
                }
            elif stage == "index":
                summary["stages"][stage] = {"index": str(stage_index(bundle))}
    return summary


def _guard_state(job: dict[str, Any], complete: int) -> str:
    """번역문 검사가 어느 상태인지. `null` 은 돌려주지 않는다.

    CONTRACT 4절은 판정하지 않았다는 사실을 남기라고 한다. 그런데 값을 쓰는
    곳이 transcribe 단계뿐이라, 그 단계를 아직 돌리지 않은 번들은 키가 없어서
    `null` 이 나갔다. 읽는 쪽에서 "검사하고 통과" 와 "검사 자체를 안 함" 이
    구분되지 않는다.

      active   검사했고 통과
      skipped  검사했으나 근거(원어 자막·요청 언어·메타데이터)가 없었다
      not-run  전사 단계를 아직 돌리지 않았다
      unknown  전사는 끝났는데 기록이 없다 (기록이 없던 시절의 번들)
    """
    recorded = job.get("translation_guard")
    if recorded in ("active", "skipped"):
        return recorded
    return "unknown" if complete else "not-run"


def status(bundle: Path, *, ledger: Path | None = None, api_key: str | None = None,
           daily_limit: int = DEFAULT_DAILY_LIMIT) -> dict[str, Any]:
    job_path = bundle / "job.json"
    info: dict[str, Any] = {"video_id": bundle.name, "bundle": str(bundle),
                            "exists": bundle.exists()}
    if job_path.exists():
        job = _read_json(job_path)
        info["status"] = job["status"]
        complete = sum(1 for c in job["chunks"] if c["status"] == "complete")
        # 장부와 별개로 전사 파일이 실제로 몇 개 있는지 센다. 존재 확인만 하므로
        # 응답 원문을 파싱하지 않는다 (원문은 청크당 700KB 급이다).
        on_disk = sum(1 for c in job["chunks"]
                      if c.get("transcript_path")
                      and (bundle / c["transcript_path"]).exists())
        info["chunks"] = {
            "total": len(job["chunks"]),
            "complete": complete,
            "transcripts_on_disk": on_disk,
            "failed": [c["index"] for c in job["chunks"] if c["status"] == "failed"],
        }
        # 둘이 어긋나면 장부만 초기화된 옛 번들이다. 그대로 0/N 을 보여 주면
        # 분석이 안 된 줄 알고 다시 돌린다. 무엇을 하면 되는지 함께 적는다.
        if on_disk > complete:
            info["chunks"]["note"] = (
                "전사 파일 %d개가 장부보다 앞서 있다. transcribe 를 다시 돌리면 "
                "저장된 응답으로 이어받는다(설정이 같으면 Gemini 호출 없음)." % on_disk
            )
        # 번역문 검사를 실제로 했는지. 로그는 흘러가므로 여기에 남는다.
        info["translation_guard"] = _guard_state(job, complete)
        # 청크 경계 검토 진행도. ready 는 에이전트가 지금 합칠 수 있는 경계다.
        info["boundaries"] = boundaries.overview(bundle, job)
    info["artifacts"] = {
        name: (bundle / rel).exists() for name, rel in (
            ("captions", "raw/captions.json"),
            ("transcript", "derived/transcript.json"),
            ("merged", "derived/merged.json"),
            ("chapters", "derived/chapters.json"),
            ("srt", "derived/output.srt"),
            ("txt", "derived/output.txt"),
            ("frames", "derived/frames.json"),
            ("index", "index.sqlite3"),
        )
    }
    # 자막은 선택 자료지만, 0 cue 가 "원래 없는 영상" 인지 "취득이 고장난 것"
    # 인지는 구분돼야 한다. yt-dlp 나 YouTube 가 바뀌면 조용히 후자가 된다.
    captions_path = bundle / "raw" / "captions.json"
    info["captions"] = None
    if captions_path.exists():
        try:
            payload = _read_json(captions_path)
        except (OSError, json.JSONDecodeError) as error:
            info["captions"] = {"cues": 0, "language": None, "original": False,
                                "failed": True, "error": str(error)[:200]}
        else:
            info["captions"] = {
                "cues": len(payload.get("cues", []) or []),
                "language": payload.get("language"),
                "original": bool(payload.get("original")),
                "failed": bool(payload.get("error")) or payload.get("language") is None,
                "error": payload.get("error"),
            }

    # 자막이 없어도 메타데이터가 원어를 알려주면 번역문 검사가 산다.
    info["metadata_script"] = _metadata_script(bundle)

    # 기본에서 빠진 단계의 산출물은 없는 것이 정상이다. 읽는 쪽이 그것을
    # 실패로 오인하지 않도록 이름을 함께 준다.
    info["optional_artifacts"] = [name for stage in OPTIONAL_STAGES
                                  for name in STAGE_ARTIFACTS.get(stage, ())]
    coverage_path = bundle / "derived" / "coverage.json"
    if coverage_path.exists():
        try:
            info["coverage"] = completeness.summary(_read_json(coverage_path))
        except (OSError, json.JSONDecodeError):
            info["coverage"] = {"error": "derived/coverage.json 을 읽지 못했다"}
    if ledger is not None and api_key:
        info["usage"] = usage.summary(ledger, api_key, daily_limit=daily_limit)
    return info


PURGE_SCOPES = ("chunks", "video", "derived", "raw", "all")


def purge(bundle: Path, *, scope: str = "derived", force: bool = False) -> list[str]:
    """raw 자료 삭제와 derived 재생성을 위한 명시적 삭제 (CONTRACT 12절).

    `chunks` 는 전사용 청크 오디오만 지운다. 청크는 원본 오디오에서 언제든
    다시 뽑을 수 있고(`stage_plan` 이 없으면 자동으로 다시 뽑는다), 전사가
    끝난 뒤에는 재개에도 쓰이지 않는다. bundle 용량의 20~25% 를 차지한다.

    `video` 는 프레임용 영상만 지운다. `visual` 이 끝나면 자동으로 지우지만,
    옛 bundle 이나 `keep_video` 로 남긴 것을 정리할 때 쓴다. 필요해지면
    `job.json` 의 원본 URL 로 다시 받는다.

    돌고 있는 작업이 있으면 지우지 않는다. 전사 중에 청크나 derived 가 사라지면
    그 실행이 죽고, 저장된 응답까지 지워졌다면 이미 쓴 할당량을 다시 써야 한다.
    `force` 는 그 판단을 사람이 뒤집을 때만 쓴다.
    """
    if scope not in PURGE_SCOPES:
        raise ValueError("scope 는 %s 여야 합니다." % " | ".join(PURGE_SCOPES))

    if force:
        owner = locking.owner_of(bundle)
        if owner is not None:
            _log("  경고: 작업이 도는 중인데 force 로 지운다 (%s, pid %s)"
                 % (owner.get("activity", "?"), owner.get("pid", "?")))
        return _purge_targets(bundle, scope)

    with locking.bundle_lock(bundle, activity="purge"):
        return _purge_targets(bundle, scope)


def _purge_targets(bundle: Path, scope: str) -> list[str]:
    removed: list[str] = []
    targets: list[Path] = []
    if scope == "chunks":
        # 원본이 없으면 청크가 이 bundle 의 유일한 오디오다. 지우면 되돌릴 수
        # 없으므로 거부한다.
        if audio.source_audio(bundle) is None:
            raise ValueError(
                "raw 에 원본 오디오가 없어 청크를 다시 만들 수 없습니다. "
                "청크가 이 bundle 의 유일한 오디오이므로 지우지 않습니다.")
        targets.append(bundle / "raw" / "audio")
    if scope == "video":
        found = visual.source_video(bundle)
        if found is not None:
            targets.append(found)
    if scope in {"derived", "all"}:
        targets += [bundle / "derived", bundle / "index.sqlite3"]
    if scope in {"raw", "all"}:
        # translations/ 는 raw 에서 재생성할 수 없다 (CONTRACT 16절). derived 범위에서는
        # 지우지 않고, raw·all 범위에서만 명시적으로 함께 지운다.
        targets += [bundle / "raw", bundle / "translations"]
    if scope == "all":
        targets.append(bundle / "job.json")
    for target in targets:
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(str(target))
        elif target.exists():
            target.unlink()
            removed.append(str(target))
    return removed


# ----------------------------------------------------------------------------- cli

def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="전체 또는 일부 단계 실행")
    run_cmd.add_argument("url")
    run_cmd.add_argument("--bundle-root", type=Path, default=Path("data"))
    run_cmd.add_argument("--stages", default=None,
                         help="쉼표 구분. 생략하면 기본(%s), all 이면 전체"
                              % ",".join(DEFAULT_STAGES))
    run_cmd.add_argument("--chunk-max-secs", type=float, default=None,
                         help="청크 최대 길이(초). 생략하면 기존 번들은 쓰던 값, 새 번들은 %d초"
                              % audio.DEFAULT_CHUNK_MAX_SECS)
    run_cmd.add_argument("--chunk-target-secs", type=float, default=None,
                         help="청크 기준 길이(초). 자투리는 나눠 붙인다. 생략하면 기존 번들은 "
                              "쓰던 값, 새 번들은 %d초" % audio.DEFAULT_CHUNK_TARGET_SECS)
    run_cmd.add_argument("--overlap-secs", type=float, default=audio.DEFAULT_OVERLAP_SECS)
    run_cmd.add_argument("--language", default=None, help="쉼표 구분. 생략하면 자동 감지")
    run_cmd.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    run_cmd.add_argument("--daily-limit", type=int, default=DEFAULT_DAILY_LIMIT)
    run_cmd.add_argument("--rpm-limit", type=int, default=DEFAULT_RPM_LIMIT)
    run_cmd.add_argument("--request-interval", type=float, default=DEFAULT_REQUEST_INTERVAL)
    run_cmd.add_argument("--force", action="store_true", help="캐시를 무시하고 다시 만든다")
    run_cmd.add_argument("--skip-video", action="store_true",
                         help="영상을 받지 않는다. 프레임이 필요해지면 그때 받는다")
    run_cmd.add_argument("--keep-video", action="store_true",
                         help="프레임을 뽑은 뒤에도 영상을 지우지 않는다")
    run_cmd.add_argument("--at", default=None, help="프레임을 뽑을 시각. 쉼표 구분 초")
    run_cmd.add_argument("--max-frames", type=int, default=visual.DEFAULT_MAX_FRAMES)
    run_cmd.add_argument("--allow-blocked-embed", action="store_true",
                         help="외부 재생이 막힌 영상도 파이프라인을 강행한다 "
                              "(뷰어 재생은 여전히 안 된다)")

    status_cmd = sub.add_parser("status", help="작업 상태와 로컬 사용량 추정")
    status_cmd.add_argument("video_id")
    status_cmd.add_argument("--bundle-root", type=Path, default=Path("data"))
    status_cmd.add_argument("--daily-limit", type=int, default=DEFAULT_DAILY_LIMIT)

    purge_cmd = sub.add_parser("purge", help="영상 자료 삭제")
    purge_cmd.add_argument("video_id")
    purge_cmd.add_argument("--bundle-root", type=Path, default=Path("data"))
    purge_cmd.add_argument("--scope", choices=list(PURGE_SCOPES), default="derived",
                           help="chunks 는 전사용 청크 오디오만 지운다 (원본 오디오에서 재생성 가능)")

    args = parser.parse_args()

    if args.command == "run":
        codes = None
        if args.language:
            codes = [s.strip() for s in args.language.split(",") if s.strip()]
        at = [float(s) for s in args.at.split(",") if s.strip()] if args.at else None
        summary = run(args.url, bundle_root=args.bundle_root,
                      stages=resolve_stages(args.stages),
                      chunk_max_secs=args.chunk_max_secs,
                      chunk_target_secs=args.chunk_target_secs,
                      overlap_secs=args.overlap_secs,
                      language_codes=codes, width=args.width, daily_limit=args.daily_limit,
                      rpm_limit=args.rpm_limit, request_interval=args.request_interval,
                      force=args.force, video=not args.skip_video,
                      keep_video=args.keep_video, at=at,
                      max_frames=args.max_frames,
                      allow_blocked_embed=args.allow_blocked_embed)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    elif args.command == "status":
        bundle = bundle_path(args.bundle_root, args.video_id)
        ledger = Path(args.bundle_root) / "usage.json"
        key = os.environ.get("GEMINI_API_KEY")
        print(json.dumps(
            status(bundle, ledger=ledger if key else None, api_key=key,
                   daily_limit=args.daily_limit), ensure_ascii=False, indent=1))
    elif args.command == "purge":
        removed = purge(bundle_path(args.bundle_root, args.video_id), scope=args.scope)
        print(json.dumps({"removed": removed}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
