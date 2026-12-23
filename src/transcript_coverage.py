"""청크 전사가 요청한 오디오를 덮었는지 판정한다. Gemini 호출 없음.

왜 필요한가 (DECISIONS/claude.md 2026-12-22): Gemini 전사는 응답 상태가
`completed` 이고 출력 토큰도 한도와 멀리 떨어져 있는데 받아적기를 멈추거나
(`ySV9CaDPTak`: 28분 중 696.8초에서 끝), 도중에 단어 시각이 0초 근처로
되돌아간다(`ku6ae43f857`: 480초 이후 단어 약 460개가 10~20초로 찍힘). 응답에는
잘림을 알리는 필드가 없다. 완료는 **결과가 무엇을 덮었는가**로 판정한다.

게이트는 하나다 — **소리가 나는데 단어가 없는 구간(구멍)이 길면 빠진 것이다.**

- 구멍은 시각순 단어 사이(청크 시작·끝 포함)의 공백이다. 구멍 안에서 실제로
  소리가 난 시간을 원본 오디오의 무음 검출로 잰다. 정적은 빠진 것이 아니다.
- 소리 난 시간이 `MISSING_SOUND_SECS` 이상이면 빠진 것으로 본다. 로컬 15개 영상
  40개 청크 실측: 정상 청크의 최댓값은 64초(발사 중계의 음악·환호), 실제 고장은
  218초와 986초였다. 짧은 누락(한두 문장)은 잡으려 하지 않는다 — 자막과 시각이
  몇 초씩 어긋나 오판이 생기고, 고장이 아니라 품질 문제다.
- 자막은 판정을 **되돌릴** 수만 있다. 자막이 있는 영상에서 구멍 안 자막 단어가
  `CAPTION_WORDS_FOR_SPEECH` 미만이면 음악·효과음으로 보고 빠진 것이 아니라고
  본다(긴 음악 구간에서 헛호출을 막는다). 자막만으로 빠졌다고 판정하지는 않는다.
- 시각이 거꾸로 간 꼬리는 여기서 판정하지 않는다. `transcribe` 가 떼어 내고,
  떼어 낸 자리는 그냥 구멍으로 남아 이 게이트가 잡는다.

복구는 `pipeline._apply_coverage` 가 한다: 첫 구멍에서 청크를 자르고 그 뒤를
새 청크로 이어 받는다. 같은 구멍을 두 번 물어 두 번 다 말이 없으면 더 묻지 않는다.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

MISSING_SOUND_SECS = 120.0
"""구멍 안에서 소리가 이만큼 이상 났는데 단어가 없으면 빠진 것이다."""

CAPTION_WORDS_FOR_SPEECH = 8
"""자막이 있는 영상에서 구멍 안 자막 단어가 이보다 적으면 말이 없던 구간으로 본다."""

MIN_HOLE_SECS = 3.0
"""단어 사이 공백이 이보다 짧으면 구멍으로 세지 않는다(숨, 말 사이)."""

SILENCE_NOISE_DB = -40
"""무음 검출 문턱. 실측에서 강의 휴식 구간 1,003초 중 969초가 이 아래였다."""

MIN_CONTINUATION_SECS = 30.0
"""이어 받을 구간이 이보다 짧으면 부르지 않는다."""

MIN_PROGRESS_SECS = 30.0
"""이어 받기가 물어본 구멍 시작에서 이만큼도 못 나아갔으면 같은 구멍을 또 비운 것이다."""

MAX_CONTINUATIONS = 4
"""원래 청크 하나에 붙일 수 있는 이어 받기 청크 수의 상한(호출 비용 상한)."""

_BRACKET_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|>>")
_SILENCE_START = re.compile(r"silence_start: (-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end: (-?[\d.]+)")


def silent_spans(source: Path | None, start: float, end: float
                 ) -> list[tuple[float, float]] | None:
    """[start, end] 안의 무음 구간(절대 시각). 잴 수 없으면 None.

    None 이면 판정은 구멍 전체를 소리로 본다 — 모르면 확인하는 쪽으로 기운다.
    """
    if source is None or end <= start:
        return None
    command = ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.3f}",
               "-t", f"{end - start:.3f}", "-vn", "-i", str(source),
               "-af", f"silencedetect=n={SILENCE_NOISE_DB}dB:d=1", "-f", "null", "-"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=600)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    starts = [float(value) for value in _SILENCE_START.findall(result.stderr)]
    ends = [float(value) for value in _SILENCE_END.findall(result.stderr)]
    spans = []
    for index, local_start in enumerate(starts):
        local_end = ends[index] if index < len(ends) else end - start
        spans.append((start + max(0.0, local_start), start + local_end))
    return spans


def _silent_within(spans: list[tuple[float, float]], lo: float, hi: float) -> float:
    return sum(max(0.0, min(hi, b) - max(lo, a)) for a, b in spans)


def _caption_words_between(captions: list[dict[str, Any]], lo: float, hi: float) -> int:
    count = 0
    for cue in captions:
        try:
            start = float(cue.get("start", 0.0))
        except (TypeError, ValueError):
            continue
        if lo <= start < hi:
            count += len(_BRACKET_RE.sub(" ", str(cue.get("text", ""))).split())
    return count


def find_holes(words: list[dict[str, Any]], *, chunk_start: float, chunk_end: float,
               silences: list[tuple[float, float]] | None,
               captions: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """단어 사이 공백마다 소리 난 시간과 자막 단어 수를 잰다. 시각순."""
    spans = sorted((float(w["start"]), float(w["end"])) for w in words
                   if w.get("start") is not None and w.get("end") is not None)
    holes = []
    reach = float(chunk_start)
    for start, end in spans + [(float(chunk_end), float(chunk_end))]:
        if start - reach >= MIN_HOLE_SECS:
            length = start - reach
            sound = length if silences is None else length - _silent_within(silences, reach, start)
            hole = {"start": round(reach, 3), "end": round(start, 3),
                    "sound_secs": round(sound, 1)}
            if captions:
                hole["caption_words"] = _caption_words_between(captions, reach, start)
            holes.append(hole)
        reach = max(reach, end)
    return holes


def is_missing(hole: dict[str, Any], has_captions: bool) -> bool:
    if hole["sound_secs"] < MISSING_SOUND_SECS:
        return False
    if has_captions and hole.get("caption_words", 0) < CAPTION_WORDS_FOR_SPEECH:
        return False  # 자막은 말이 없었다고 한다: 음악·효과음
    return True


def assess(words: list[dict[str, Any]], *, chunk_start: float, chunk_end: float,
           silences: list[tuple[float, float]] | None,
           captions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """청크 하나의 덮임 판정. 시각은 모두 절대 시각이다.

    반환값은 청크 transcript 의 `coverage` 로 저장한다. `missing` 은 빠진
    구멍들(시각순)이다.
    """
    captions = captions or []
    holes = find_holes(words, chunk_start=chunk_start, chunk_end=chunk_end,
                       silences=silences, captions=captions)
    missing = [hole for hole in holes if is_missing(hole, bool(captions))]
    return {
        "verdict": "missing" if missing else "complete",
        "missing": missing,
        "largest_hole_sound_secs": max((h["sound_secs"] for h in holes), default=0.0),
        "sound_measured": silences is not None,
    }
