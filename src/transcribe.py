"""Gemini 전사 -> transcript.json (CONTRACT.md 2절 준수).

owner: claude

사용법:
    python src/transcribe.py <audio.mp3> <out.json> [language_codes]
    python src/transcribe.py --from-raw <raw.json> <out.json>

language_codes 는 콤마 구분. 생략하거나 "auto" 면 자동 감지로 호출한다.
    python src/transcribe.py a.mp3 data/t.json ko-KR
    python src/transcribe.py a.mp3 data/t.json ko-KR,en-US
    python src/transcribe.py a.mp3 data/t.json auto

호출 응답 원문은 파싱 전에 `<out>.raw.json` 으로 저장한다. 파싱이 실패해도
응답이 남으므로 `--from-raw` 로 API 호출 없이 다시 만들 수 있다.

전제: GEMINI_API_KEY 환경변수. 오디오 30분 이하 (무료 티어 호출당 상한).
`google-genai` 는 실제 호출 경로에서만 필요하다. 파싱·복구 경로는 SDK 없이
동작한다.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import warnings
from pathlib import Path
from typing import Any

MODEL = "gemini-3.5-transcribe"
API_VERSION = "v1beta"
"""전사 모델이 있는 API 경로. SDK 기본값(3.x 는 `v1`)에 맡기면 404 가 난다."""

# Gemini 는 긴 오디오에서 드물게 단어 하나의 offset 을 손상시킨다 (관측 사례:
# end_offset 1120.3 -> 120.3, 앞자리 누락). 단어 5,000개 중 1건 때문에 청크
# 전체를 버리면 이미 소모한 호출까지 날아간다. 이웃 단어로 복구하되, 손상이
# 아래 비율을 넘으면 응답 자체가 망가진 것으로 보고 기존처럼 중단한다.
MAX_REPAIR_RATIO = 0.005
MIN_REPAIR_ALLOWANCE = 3
FALLBACK_WORD_SECS = 0.5


class TranscriptionResultError(ValueError):
    """The API completed but did not return the contracted word annotations."""


class EmptyTranscriptionError(TranscriptionResultError):
    """응답에 word_info 가 하나도 없다.

    보통은 실패다. 하지만 잘린 전사의 꼬리를 이어 받는 청크에서는 "그 구간에
    말이 없었다"는 정상 결과일 수 있어 호출자가 구분할 수 있게 따로 둔다.
    """


TIMELINE_JUMP_SECS = 60.0
"""시각이 이만큼 넘게 튀면 다른 덩어리로 본다(`_split_misplaced`). 실측 겹쳐 말하기
맞장구는 최대 30.7초 일렀고, 고장은 모두 수백 초 이상 튀었다."""

def _offset(v: Any) -> float | None:
    """'12.34s' 또는 12.34 -> 12.34"""
    if v is None:
        return None
    match = re.fullmatch(r"(?:([0-9]+(?:\.[0-9]+)?)s?)", str(v).strip())
    return float(match.group(1)) if match else None


def _annotations(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """응답에서 word_info 를 순서대로 뽑는다. 검증·복구는 하지 않는다."""
    if not isinstance(raw, dict):
        raise TranscriptionResultError("Gemini 응답이 JSON 객체가 아닙니다.")
    entries: list[dict[str, Any]] = []
    for step in raw.get("steps") or []:
        for content in step.get("content") or []:
            for a in content.get("annotations") or []:
                if a.get("type") != "word_info":
                    continue
                text = (a.get("text") or "").strip()
                if not text:
                    continue
                entries.append({
                    "text": text,
                    "start": _offset(a.get("start_offset")),
                    "end": _offset(a.get("end_offset")),
                    "speaker": a.get("speaker"),
                })
    return entries


def _duration_cap(entries: list[dict[str, Any]]) -> float:
    """정상 단어들의 길이 분포(p99)로 복구 상한을 잡는다. 응답마다 자체 보정."""
    durations = sorted(
        entry["end"] - entry["start"]
        for entry in entries
        if entry["start"] is not None and entry["end"] is not None
        and entry["start"] >= 0 and entry["end"] >= entry["start"]
    )
    if not durations:
        return FALLBACK_WORD_SECS
    index = min(int(len(durations) * 0.99), len(durations) - 1)
    return max(durations[index], FALLBACK_WORD_SECS)


RANGE_SLACK_SECS = 5.0
"""오디오 길이를 이만큼 넘어서면 그 timestamp 는 응답 오류로 본다."""


def _repair(entries: list[dict[str, Any]], *, audio_secs: float | None = None
            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """계약을 어기는 timestamp 를 이웃 단어로 복구한다. 단어는 지우지 않는다.

    **단어가 시간순으로 온다고 가정하지 않는다.** 여러 사람이 말을 겹쳐 하면
    맞장구("네.", "음.")가 앞 단어보다 이른 시각에 오는 것이 정상이다. 실측
    54분 대담(`AMvF8VrTXWg`)에서 4,156단어 중 393건이 이런 겹침이었다. 이것을
    손상으로 처리하면 정상 응답이 통째로 거부된다.

    그래서 각 단어를 **그 단어만 놓고** 본다: offset 이 있는가, 음수가 아닌가,
    `end >= start` 인가, 오디오 길이 안에 있는가. 순서는 마지막에 start 로
    정렬해 맞춘다.

    범위 검사가 중요한 이유가 하나 더 있다. 실측에서 단어 하나가 `start`
    22,979초(오디오는 1,633초)로 왔다. 예전 구현은 그 값을 다음 단어의 기준으로
    삼았고, **그 뒤 3,602단어가 전부 "앞 단어보다 이르다"로 걸렸다.** 잘못된
    값 하나가 응답 전체를 손상으로 만들면 안 된다. 여기서는 이상치를 그 자리
    에서 고치고 기준으로 삼지 않는다.
    """
    cap = _duration_cap(entries)
    limit = (audio_secs + RANGE_SLACK_SECS) if audio_secs else None
    words: list[dict[str, Any]] = []
    repairs: list[dict[str, Any]] = []
    previous_end = 0.0

    def out_of_range(value: float | None) -> bool:
        return limit is not None and value is not None and value > limit

    for index, entry in enumerate(entries):
        start, end = entry["start"], entry["end"]
        repaired_fields: list[str] = []

        if start is None or start < 0 or out_of_range(start):
            original, start = start, previous_end
            repairs.append({"index": index, "text": entry["text"], "field": "start",
                            "from": original, "to": start})
            repaired_fields.append("start")

        if end is None or end < start or out_of_range(end):
            original = end
            end = round(start + cap, 3)
            repairs.append({"index": index, "text": entry["text"], "field": "end",
                            "from": original, "to": end})
            repaired_fields.append("end")

        word: dict[str, Any] = {"text": entry["text"], "start": start,
                                "end": end, "speaker": entry["speaker"]}
        if repaired_fields:
            word["timestamp_repaired"] = repaired_fields
        words.append(word)
        # 고친 값은 기준으로 삼지 않는다. 하나의 오류가 뒤를 오염시키지 않는다.
        if not repaired_fields:
            previous_end = max(previous_end, end)

    # 겹쳐 말한 구간을 시간순으로 돌려놓는다. 같은 시각이면 받은 순서를 지킨다.
    words.sort(key=lambda item: item["start"])
    return _drop_duplicates(words), repairs


def _drop_duplicates(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """같은 시각의 같은 말을 한 번만 남긴다.

    모델이 같은 구간을 두 번 뱉는 일이 있다. 실측 54분 대담(`AMvF8VrTXWg`)에서
    8,176단어 중 148단어(1.8%)가 그랬다 — timestamp 와 글자는 똑같고 화자
    라벨만 달랐다(`spk:3` 과 `spk:0`). 정렬하면 나란히 붙어 "일단 일단 어 어"
    처럼 읽힌다.

    같은 시각에 같은 글자가 두 번 나올 수는 없으므로 안전한 규칙이다. 화자가
    갈리는 것은 diarization 의 실수이고, 먼저 온 쪽을 남긴다.
    """
    kept: list[dict[str, Any]] = []
    seen: set[tuple[float, float, str]] = set()
    for word in words:
        key = (word["start"], word["end"], word["text"])
        if key in seen:
            continue
        seen.add(key)
        kept.append(word)
    return kept


def _sound_between(silences: list[tuple[float, float]], lo: float, hi: float) -> float:
    silent = sum(max(0.0, min(hi, b) - max(lo, a)) for a, b in silences)
    return (hi - lo) - silent


def _split_misplaced(entries: list[dict[str, Any]], audio_secs: float | None = None,
                     silences: list[tuple[float, float]] | None = None
                     ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """타임라인과 모순되는 단어 덩어리를 떼어 낸다. 시각은 청크 로컬이다.

    실측 네 유형, 모두 응답 상태는 `completed` 였다.
    - 끝에 깨진 토큰 하나(`ySV9CaDPTak`: 696.8초 다음 `が表示なし` 6.9초, end 없음).
    - 도중부터 시각이 10~20초를 맴돎(`ku6ae43f857`: 468초 이후 약 460단어).
    - 도중부터 남은 내용을 청크 전체에 늘어뜨림(`ku6ae43a834` 청크 1: 1,020초까지
      2,069단어 뒤에 574단어가 11~1,302초에 듬성듬성. 실제로는 마지막 282초 분량.
      `AMvF8VrTXWg` 청크 0 도 같다).
    - 앞쪽 일부만 엉뚱한 곳으로 튐(`ku6b1258c85` 청크 1: 9.6초 다음 30단어가
      1,000초대, 그 뒤 20.7초부터 정상).

    규칙은 하나다: **타임라인은 처음부터 이어진다.** 응답을 시각이 이어지는
    덩어리로 나누고(`TIMELINE_JUMP_SECS` 넘게 튀면 새 덩어리) 응답 순서대로 본다.
    받아들인 타임라인 끝보다 크게 **뒤로** 간 덩어리는 버린다. 크게 **앞으로**
    건너뛴 덩어리는 건너뛴 구간이 거의 조용할 때만 받아들인다(강의 휴식 같은
    정적) — 소리가 `transcript_coverage.MISSING_SOUND_SECS` 이상 난 구간을 건너뛰었다면
    시각이 틀린 것이다. 무음을 잴 수 없으면(`silences=None`) 앞으로 건너뛰기는 받아들인다.

    시각 자체가 크게 망가진 낱단어(end 없음, end 가 start 보다 한참 이름, 오디오
    밖)는 버린 덩어리가 있을 때만 함께 뗀다 — 재설정 경계의 증상이기 때문이다.
    버린 덩어리가 없으면 손대지 않아 `_repair` 와 `_check` 의 "전반적 손상이면
    중단" 규칙이 그대로 돈다. 겹쳐 말하기 맞장구(실측 최대 30.7초 이름)는 덩어리를
    나누지 않는다. 오디오 길이를 모르면 기준이 없으니 자르지 않는다.

    떼어 낸 단어는 호출자가 `misplaced_words` 로 남긴다. 그 구간은 덮임 판정
    (`transcript_coverage`)이 구멍으로 잡아 다시 받는다.
    """
    if not audio_secs or not entries:
        return entries, []
    limit = audio_secs + RANGE_SLACK_SECS
    jump = TIMELINE_JUMP_SECS

    def broken(entry: dict[str, Any]) -> bool:
        start, end = entry["start"], entry["end"]
        return (start is None or end is None or start < 0 or end > limit
                or end < start - jump)

    runs: list[list[Any]] = []   # [첫 index, 끝 index, lo, hi, 망가진 낱단어]
    for index, entry in enumerate(entries):
        start, end = entry["start"], entry["end"]
        if broken(entry):
            point = start if start is not None and 0 <= start <= limit else None
            runs.append([index, index, point, point, True])
            continue
        last = next((run for run in reversed(runs) if not run[4]), None)
        if last is not None and runs[-1] is last and abs(start - last[3]) <= jump:
            last[1] = index
            last[2] = min(last[2], start)
            last[3] = max(last[3], end)
        else:
            runs.append([index, index, start, end, False])

    from transcript_coverage import MISSING_SOUND_SECS  # 같은 근거, 같은 문턱

    reached = 0.0
    rejected: list[int] = []
    for position, run in enumerate(runs):
        lo, hi, is_broken = run[2], run[3], run[4]
        if is_broken:
            if lo is not None and lo < reached - jump:
                rejected.append(position)  # 타임라인과 모순되는 낱단어
            continue
        if lo < reached - jump:
            rejected.append(position)  # 뒤로 갔다
            continue
        if (lo > reached + jump and silences is not None
                and _sound_between(silences, reached, lo) >= MISSING_SOUND_SECS):
            rejected.append(position)  # 소리 나는 구간을 건너뛰었다
            continue
        reached = max(reached, hi)
    if not rejected:
        return entries, []
    drop = set(rejected) | {position for position, run in enumerate(runs) if run[4]}
    keep: list[dict[str, Any]] = []
    misplaced: list[dict[str, Any]] = []
    for position, run in enumerate(runs):
        (misplaced if position in drop else keep).extend(entries[run[0]:run[1] + 1])
    return keep, misplaced


def _check(words: list[dict[str, Any]], repairs: list[dict[str, Any]]) -> None:
    if not words:
        raise EmptyTranscriptionError(
            "Gemini 응답에 word_info가 없습니다. verbatim/word timestamp 설정과 "
            "오디오 내용을 확인하세요."
        )
    allowance = max(MIN_REPAIR_ALLOWANCE, int(len(words) * MAX_REPAIR_RATIO))
    if len(repairs) > allowance:
        sample = "; ".join(
            f"[{item['index']}] {item['text']!r} {item['field']}={item['from']}"
            for item in repairs[:5]
        )
        raise TranscriptionResultError(
            f"timestamp 이상이 {len(words)}단어 중 {len(repairs)}건으로 허용치"
            f"({allowance})를 넘었습니다. 응답 전체가 손상됐을 수 있습니다. "
            f"예: {sample}"
        )


def _extract_words(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """호환용. 단어 배열만 필요할 때 쓴다."""
    entries = _annotations(raw)
    words, repairs = _repair(entries)
    _check(words, repairs)
    return words


def parse_raw(raw: dict[str, Any], language_codes: list[str] | None = None,
              video_id: str | None = None, audio_secs: float | None = None,
              silences: list[tuple[float, float]] | None = None
              ) -> dict[str, Any]:
    """응답 원문 -> transcript.json 페이로드. API 를 호출하지 않는다.

    `audio_secs` 를 주면 그 길이를 벗어난 timestamp 를 오류로 보고 고친다.
    """
    status = raw.get("status") if isinstance(raw, dict) else None
    if status not in COMPLETED_STATUSES:
        # `incomplete`(출력 한도), `requires_continuation`(이어받기 미완),
        # `failed` 등은 앞부분만 담긴 응답이다. 그대로 쓰면 뒷부분이 조용히
        # 빠진 전사가 정상처럼 남는다.
        raise TranscriptionResultError(
            f"Gemini 응답 상태가 completed 가 아니라 {status!r} 입니다. 전사가 "
            "중간에 끊겼을 수 있어 쓰지 않습니다."
        )
    entries, misplaced = _split_misplaced(_annotations(raw), audio_secs, silences)
    words, repairs = _repair(entries, audio_secs=audio_secs)
    duplicates = len(entries) - len(words)
    _check(words, repairs)
    payload: dict[str, Any] = {
        "source": "gemini",
        "model": MODEL,
        "language_codes": language_codes,
        "video_id": video_id,
        "words": words,
    }
    if repairs:
        payload["timestamp_repairs"] = repairs
    if duplicates:
        payload["duplicate_words_removed"] = duplicates
    if misplaced:
        payload["misplaced_words"] = misplaced
    return payload


def _write_raw(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _audio_seconds(audio: str) -> float | None:
    """전사한 오디오의 길이. 못 재면 None (범위 검사를 건너뛴다)."""
    try:
        import audio as audio_mod

        return audio_mod.probe_duration(Path(audio))
    except Exception:
        return None


def from_raw(raw_path: Path, silences: list[tuple[float, float]] | None = None
             ) -> dict[str, Any]:
    """저장된 응답 원문으로 결과를 다시 만든다. Gemini 호출 0회.

    `silences` 는 청크 로컬 시각의 무음 구간이다(`_split_misplaced`)."""
    stored = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    start, end = stored.get("chunk_start"), stored.get("chunk_end")
    audio_secs = (float(end) - float(start)) if start is not None and end is not None else None
    return parse_raw(stored.get("response"), stored.get("language_codes"),
                     audio_secs=audio_secs, silences=silences)


def server_requests(raw: dict[str, Any]) -> int:
    """이 응답 하나를 만드느라 서버에 보낸 요청 수.

    google-genai 3.x 는 출력이 요청당 디코드 한도에 걸리면 같은 호출 안에서
    요청을 더 보내 이어받는다 (automatic continuation). 그때마다 오디오 입력이
    다시 과금되고 일일 요청 한도에서도 빠진다고 봐야 한다. SDK 가 이어받은
    요청의 id 를 `continuation_ids` 에 모아 두므로 그 길이가 곧 요청 수다.
    키가 없으면 (2.x 응답, 저장된 옛 원문) 한 번으로 본다.
    """
    ids = raw.get("continuation_ids") if isinstance(raw, dict) else None
    return max(1, len(ids)) if isinstance(ids, list) else 1


COMPLETED_STATUSES = (None, "completed")
"""이 상태의 응답만 전사 결과로 쓴다. `None` 은 상태 키가 없던 옛 원문이다."""


def request_raw(audio: str, langs: str | None, *,
                api_key: str | None = None,
                on_extra_requests=None) -> tuple[dict[str, Any], list[str] | None]:
    """Gemini 를 호출해 응답 원문을 그대로 돌려준다. 검증하지 않는다.

    `on_extra_requests(n)` 은 첫 요청 말고 서버에 더 보낸 요청이 있을 때
    불린다. 호출자는 첫 요청을 보내기 전에 1회를 이미 센다.
    """
    if not os.path.isfile(audio):
        raise FileNotFoundError(f"오디오 파일이 없습니다: {audio}")
    provider_key = api_key or os.environ.get("GEMINI_API_KEY")
    if not provider_key:
        raise EnvironmentError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    from google import genai  # SDK 는 실제 호출 경로에서만 필요하다.
    from google.genai import errors as genai_errors
    from google.genai import types as genai_types

    # SDK 는 기본으로 408·429·5xx·연결 오류에서 최대 4번 조용히 재시도한다
    # (요청 하나가 서버에서는 5번이 된다). 그러면 로컬 장부가 실제 요청 수보다
    # 적게 센다. 재시도를 끄고, 실패는 지금처럼 청크 실패로 올려 재실행으로
    # 이어 간다. 재실행은 장부에 다시 1회로 남는다.
    #
    # google-genai 3.x 는 Interactions 를 기본으로 `/v1` 에 보내는데, 그
    # 경로에는 `gemini-3.5-transcribe` 가 없어 404 가 난다 (2026-12-10 실호출:
    # "Model ... not found. If this model or capability is only available in
    # v1beta, set the API version to 'v1beta'"). 2.x 는 `/v1beta` 를 썼다.
    client = genai.Client(
        api_key=provider_key,
        http_options=genai_types.HttpOptions(
            api_version=API_VERSION,
            retry_options=genai_types.HttpRetryOptions(attempts=1)),
    )
    uploaded = client.files.upload(file=audio)
    codes = None
    try:
        # 화자 구분은 항상 켠다. `diarization_mode` 는 값이 "speaker" 하나뿐인
        # 선택 항목이라, 끄려면 이 줄을 빼는 것 말고는 방법이 없다. 켜는 비용은
        # 응답에 붙는 화자 라벨뿐이고, 라벨의 신뢰도는 speakers.py 가 청크 겹침
        # 대조로 따로 판정한다. 그래서 켜고 끄는 설정을 두지 않는다.
        cfg: dict = {"mode": {
            "type": "verbatim",
            "diarization_mode": "speaker",
            "timestamp_granularities": ["word"],
        }}
        if langs and langs.lower() != "auto":
            codes = [s.strip() for s in langs.split(",") if s.strip()]
            cfg["language_codes"] = codes

        try:
            interaction = client.interactions.create(
                model=MODEL,
                input=[{"type": "audio", "uri": uploaded.uri,
                        "mime_type": uploaded.mime_type or "audio/mpeg"}],
                generation_config={"transcription_config": cfg},
            )
        except genai_errors.ContinuationInterruptedError as error:
            # 이어받기 도중 실패: 끝난 요청들과 실패한 요청이 모두 서버에 갔다.
            if on_extra_requests is not None and error.continuation_ids:
                on_extra_requests(len(error.continuation_ids))
            raise
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception as error:  # 전사 결과는 살리되 서버 잔존 가능성을 알린다.
            warnings.warn(
                f"업로드 파일 정리에 실패했습니다 ({uploaded.name}): {error}",
                RuntimeWarning,
                stacklevel=2,
            )

    raw = json.loads(interaction.model_dump_json(exclude_none=True))
    extra = server_requests(raw) - 1
    if extra and on_extra_requests is not None:
        on_extra_requests(extra)
    return raw, codes


def transcribe(audio: str, langs: str | None, raw_path: Path | None = None,
               meta: dict[str, Any] | None = None,
               api_key: str | None = None,
               on_extra_requests=None,
               silences: list[tuple[float, float]] | None = None) -> dict:
    """`meta` 는 이 응답이 어느 입력에 대한 것인지 적어 두는 꼬리표다.

    저장된 응답을 나중에 재사용할 때, 그 사이 청크 경계나 입력 오디오가
    바뀌었으면 재사용하면 안 된다. 그 판단에 쓸 근거를 함께 남긴다.
    `on_extra_requests` 는 `request_raw` 를 본다.
    """
    raw, codes = request_raw(audio, langs, api_key=api_key,
                             on_extra_requests=on_extra_requests)
    if raw_path is not None:
        # 파싱 전에 저장한다. 파싱이 실패해도 소모한 호출이 날아가지 않는다.
        payload: dict[str, Any] = {"model": MODEL, "requested_langs": langs or "auto",
                                   "language_codes": codes, "response": raw}
        payload.update(meta or {})
        _write_raw(Path(raw_path), payload)
    return parse_raw(raw, codes, audio_secs=_audio_seconds(audio), silences=silences)


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--from-raw":
        if len(argv) < 3:
            print(__doc__)
            return 2
        out = argv[2]
        result = from_raw(Path(argv[1]))
    else:
        if len(argv) < 2:
            print(__doc__)
            return 2
        audio, out = argv[0], argv[1]
        langs = argv[2] if len(argv) > 2 else "auto"
        result = transcribe(audio, langs, raw_path=Path(out).with_suffix(".raw.json"))

    with io.open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    words = result["words"]
    latin = re.findall(r"[A-Za-z][A-Za-z\-]*",
                       " ".join(w["text"] for w in words))
    span = words[-1]["end"] if words else 0.0
    print(f"{out}: words={len(words)} span={span:.1f}s "
          f"latin={len(latin)} codes={result['language_codes']} "
          f"repairs={len(result.get('timestamp_repairs', []))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
