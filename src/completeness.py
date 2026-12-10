"""전사가 조용히 빠진 곳을 찾는다. Gemini 호출 없음 (CONTRACT.md 17절).

owner: claude

Gemini 는 `status: completed` 로 답하면서 청크의 앞이나 끝을 빠뜨린다. 실측
(2026-12-10, 기존 원문 34개)에서 마지막 청크의 끝 약 28초가 비고, 다른 영상의
둘째 청크는 앞 약 10초가 비었다. 응답만 봐서는 알 수 없으므로, 이미 가진 두
근거로 판정한다.

1. **전사 구멍 (사용자에게 영향이 있는 것).** 이어 붙인 전사에서 단어가 없는
   구간이 `GAP_SECS` 이상인데, 같은 시간대 YouTube 자막에는 말이 있다. 자막이
   없으면 무음인지 누락인지 모르므로 판정하지 않는다.
2. **청크 경계 대조 (원인 진단).** 인접 청크는 끝과 앞이 겹친다. 겹침 구간에서
   한쪽은 단어가 있고 다른 쪽은 비었으면 빈 쪽이 잘린 것이다. 겹침 덕분에 실제
   전사에는 구멍이 안 남을 수 있으므로 경고하지 않고 기록만 한다. 겹침 길이를
   늘릴지 판단하는 근거다.
3. **화자 라벨 누락.** 화자 구분을 요청했는데 라벨 없이 연속으로 온 단어.

판정은 모두 이 모듈의 상수로 하고, 결과에 근거 수치를 함께 남긴다.
"""
from __future__ import annotations

import difflib
import re
from typing import Any

SCHEMA_VERSION = 1

GAP_SECS = 10.0
"""이보다 긴 무단어 구간만 본다. 겹침 길이(기본 10초)보다 길게 잘리면 실제 구멍이 된다."""

CAPTION_CHARS_PER_SEC = 1.5
"""구멍 구간의 자막이 초당 이만큼 이상의 글자를 가지면 '말이 있었다' 로 본다.
보통 발화는 초당 5글자 이상이다. 음악 표시만 있는 구간을 걸러 낼 만큼 낮게 잡는다."""

MIN_CAPTION_CHARS = 15
"""자막 근거로 쓰는 최소 글자 수."""

MIN_BOUNDARY_WORDS = 3
"""겹침 구간에서 한쪽이 비었다고 할 때, 다른 쪽에 있어야 하는 최소 단어 수."""

SPEAKER_RUN_WORDS = 20
"""화자 라벨 없이 이만큼 연속으로 온 단어가 있으면 보고한다."""

_CAPTION_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|♪|♫|\s+")
_SNIPPET_CHARS = 80


def _caption_chars(cue: dict[str, Any]) -> int:
    """[음악], (박수) 같은 표시와 공백을 뺀 글자 수."""
    return len(_CAPTION_NOISE.sub("", str(cue.get("text", ""))))


def _cue_bounds(cue: dict[str, Any]) -> tuple[float, float] | None:
    try:
        start = float(cue.get("start", 0.0))
        end = float(cue.get("end", start))
    except (TypeError, ValueError):
        return None
    return start, max(start, end)


def caption_evidence(cues: list[dict[str, Any]], start: float, end: float
                     ) -> tuple[int, str]:
    """[start, end] 안에서 시작한 자막의 글자 수와 앞부분 발췌.

    구간보다 먼저 시작한 자막은 세지 않는다. 로컬 검증(2026-12-10, 번들 23개)의
    오탐 2곳이 모두 그랬다: 구멍 앞에서 이미 전사된 말의 자막 큐가 뒤따르는
    무음·박수 위로 길게 늘어져 있었다. 구간 안에서 시작했지만 밖으로 이어지는
    자막은 구간에 걸친 시간 비율만큼만 센다.
    """
    chars = 0.0
    parts: list[str] = []
    for cue in cues:
        bounds = _cue_bounds(cue)
        if bounds is None:
            continue
        cue_start, cue_end = bounds
        if cue_start < start or cue_start >= end:
            continue
        overlap = min(end, cue_end) - cue_start
        if overlap <= 0:
            continue
        span = cue_end - cue_start
        fraction = 1.0 if span <= 0 else min(1.0, overlap / span)
        chars += _caption_chars(cue) * fraction
        text = str(cue.get("text", "")).strip()
        if text:
            parts.append(text)
    return int(round(chars)), " ".join(parts)[:_SNIPPET_CHARS]


def _spoken(cues: list[dict[str, Any]], start: float, end: float) -> tuple[bool, int, str]:
    chars, snippet = caption_evidence(cues, start, end)
    needed = max(MIN_CAPTION_CHARS, CAPTION_CHARS_PER_SEC * (end - start))
    return chars >= needed, chars, snippet


def _span(word: dict[str, Any]) -> tuple[float, float]:
    """단어가 차지하는 시간. 시작보다 끝이 이른 단어가 실측에 있어 둘 중 큰 쪽을 끝으로 본다."""
    start = float(word["start"])
    return start, max(start, float(word["end"]))


def find_holes(words: list[dict[str, Any]], cues: list[dict[str, Any]], *,
               start: float, end: float) -> list[dict[str, Any]]:
    """[start, end] 안에서 단어가 없고 자막에는 말이 있는 구간.

    겹쳐 말하기 때문에 단어는 시간순이 아닐 수 있다. 시작 순으로 정렬한 뒤 지금까지
    덮은 끝 시각(최댓값)을 들고 가며 빈 곳을 찾는다.
    """
    holes: list[dict[str, Any]] = []
    covered = start
    spans = sorted((_span(word) for word in words), key=lambda item: item[0])
    for word_start, word_end in spans + [(end, end)]:
        if word_start - covered >= GAP_SECS:
            spoken, chars, snippet = _spoken(cues, covered, word_start)
            if spoken:
                holes.append({
                    "start": round(covered, 3),
                    "end": round(word_start, 3),
                    "secs": round(word_start - covered, 1),
                    "caption_chars": chars,
                    "caption_text": snippet,
                })
        covered = max(covered, word_end)
    return holes


def _in_window(words: list[dict[str, Any]], low: float, high: float) -> list[dict[str, Any]]:
    return [word for word in words if low <= float(word["start"]) < high]


def _chunk_report(chunk: dict[str, Any], cues: list[dict[str, Any]]) -> dict[str, Any]:
    words = chunk.get("words") or []
    chunk_start = float(chunk.get("chunk_start", 0.0))
    chunk_end = float(chunk.get("chunk_end", chunk_start))
    report: dict[str, Any] = {
        "chunk_index": chunk.get("chunk_index"),
        "start": chunk_start,
        "end": chunk_end,
        "words": len(words),
    }
    if words:
        spans = [_span(word) for word in words]
        first = min(item[0] for item in spans)
        last = max(item[1] for item in spans)
    else:
        first = last = chunk_start
    report["head_gap"] = round(max(0.0, first - chunk_start), 1)
    report["tail_gap"] = round(max(0.0, chunk_end - last), 1)
    # 앞·끝 빈 곳에 자막상 말이 있었으면 그만큼이 잘린 것이다.
    for side, (low, high) in (("head", (chunk_start, first)), ("tail", (last, chunk_end))):
        cut = 0.0
        if high - low >= GAP_SECS and cues:
            spoken, _chars, _snippet = _spoken(cues, low, high)
            if spoken:
                cut = high - low
        report[f"{side}_cut"] = round(cut, 1)

    missing = 0
    run = longest = 0
    for word in words:
        if word.get("speaker") in (None, ""):
            missing += 1
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    report["missing_speaker_words"] = missing
    report["longest_missing_speaker_run"] = longest
    return report


def _boundary_report(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    low = float(current.get("chunk_start", 0.0))
    high = float(previous.get("chunk_end", low))
    before = _in_window(previous.get("words") or [], low, high)
    after = _in_window(current.get("words") or [], low, high)
    text_before = [str(word.get("text", "")) for word in before]
    text_after = [str(word.get("text", "")) for word in after]
    similarity = (difflib.SequenceMatcher(None, text_before, text_after).ratio()
                  if before and after else None)
    suspect = None
    if not before and len(after) >= MIN_BOUNDARY_WORDS:
        suspect = "tail_cut"  # 앞 청크의 끝이 잘렸다
    elif not after and len(before) >= MIN_BOUNDARY_WORDS:
        suspect = "head_cut"  # 뒤 청크의 앞이 잘렸다
    return {
        "after_chunk": previous.get("chunk_index"),
        "window": [round(low, 3), round(high, 3)],
        "words_before": len(before),
        "words_after": len(after),
        "similarity": None if similarity is None else round(similarity, 2),
        "suspect": suspect,
    }


def _clock(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def check(chunks: list[dict[str, Any]], words: list[dict[str, Any]],
          cues: list[dict[str, Any]], *, video_id: str | None = None) -> dict[str, Any]:
    """청크 transcript 들과 이어 붙인 단어로 누락을 판정한다.

    `chunks` 는 청크 transcript(`chunk_start`/`chunk_end` 와 절대 시각 단어),
    `words` 는 화자 정합·겹침 중복 제거를 마친 전체 단어, `cues` 는 YouTube 자막이다.
    """
    ordered = sorted(chunks, key=lambda chunk: int(chunk.get("chunk_index", 0)))
    start = float(ordered[0].get("chunk_start", 0.0)) if ordered else 0.0
    end = float(ordered[-1].get("chunk_end", start)) if ordered else 0.0
    cues = list(cues or [])

    holes = find_holes(words, cues, start=start, end=end) if cues else []
    chunk_reports = [_chunk_report(chunk, cues) for chunk in ordered]
    boundaries = [_boundary_report(ordered[i - 1], ordered[i])
                  for i in range(1, len(ordered))]

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "video_id": video_id,
        "captions": "available" if cues else "none",
        "thresholds": {
            "gap_secs": GAP_SECS,
            "caption_chars_per_sec": CAPTION_CHARS_PER_SEC,
            "min_boundary_words": MIN_BOUNDARY_WORDS,
            "speaker_run_words": SPEAKER_RUN_WORDS,
        },
        "holes": holes,
        "chunks": chunk_reports,
        "boundaries": boundaries,
    }

    notes: list[str] = []
    if holes:
        listed = ", ".join(f"{_clock(hole['start'])}~{_clock(hole['end'])}({hole['secs']:.0f}초)"
                           for hole in holes[:5])
        more = f" 외 {len(holes) - 5}곳" if len(holes) > 5 else ""
        notes.append(
            f"전사에서 빠진 것으로 보이는 구간이 {len(holes)}곳 있다: {listed}{more}. 자막에는 "
            "말이 있지만 전사 근거가 없다. 그 시간대를 근거로 답할 때는 이를 밝혀라.")
    speakerless = [item for item in chunk_reports
                   if item["longest_missing_speaker_run"] >= SPEAKER_RUN_WORDS]
    if speakerless:
        listed = ", ".join(f"청크 {item['chunk_index']}({item['missing_speaker_words']}단어)"
                           for item in speakerless)
        notes.append(f"화자 라벨 없이 온 단어가 많다: {listed}. 그 구간의 화자 구분은 믿지 마라.")
    if notes:
        result["warning"] = " ".join(notes)
    return result


def summary(result: dict[str, Any]) -> dict[str, Any]:
    """MCP 결과에 싣는 짧은 요약. 전체는 derived/coverage.json 에 있다."""
    brief: dict[str, Any] = {
        "captions": result.get("captions"),
        "holes": len(result.get("holes") or []),
        "boundary_suspects": sum(1 for item in result.get("boundaries") or []
                                 if item.get("suspect")),
    }
    if result.get("warning"):
        brief["warning"] = result["warning"]
    return brief
