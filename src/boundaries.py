"""청크 경계 검토: 겹침 구간의 두 전사를 에이전트가 읽고 하나로 합친다.

owner: claude

이웃한 두 청크는 같은 오디오(앞 청크의 끝 `overlap_secs`, 뒤 청크의 처음
`overlap_secs`)를 각자 받아적는다. 청크 가장자리는 맥락이 끊겨 덜 정확하고,
두 전사는 띄어쓰기·철자·들은 말이 갈린다. 철자와 시각이 같은 단어만 지우는
기계 대조(speakers.reconcile_chunks)는 갈린 곳을 둘 다 남겨서 "해주는 해 주는",
"강릉시, 광명시" 같은 중복을 만든다(실측: 경계 25곳 거의 전부).

그래서 갈린 곳을 판단은 앞뒤 문맥을 읽을 수 있는 에이전트가 한다. 여기서는
판단할 재료(패킷)를 만들고, 에이전트가 고른 결과를 검증해 저장할 뿐이다.

- 에이전트는 주로 두 전사의 단어 가운데서 고른다. 고른 단어는 시각과 화자 라벨이
  그대로 산다. 청크 끝에서는 두 전사 모두 단어를 빠뜨리거나 잘못 듣기도 해서, 고른
  단어의 철자를 고치거나(`A3=텍스트`, 시각 유지) 빠진 단어를 넣을(`+텍스트`, 이웃
  단어 사이 시각) 수 있다. 근거로 그 구간의 YouTube 자막을 함께 보여 준다.
- 결정은 두 청크 전사의 지문(fingerprint)에 묶인다. 전사가 바뀌면(재전사,
  덮임 게이트가 청크를 자름) 옛 결정은 쓰지 않고 다시 묻는다.
- 결정이 없는 경계는 기존 기계 대조로 합친다. 에이전트 없이(CLI) 돌려도
  결과가 깨지지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import locking
import speakers

FILE_NAME = "boundaries.json"
"""번들 루트에 둔다. 에이전트가 한 판단이라 derived 를 지우고 다시 만들어도 남아야 한다."""

CONTEXT_SECS = 30.0
"""겹침 앞뒤로 함께 보여 줄 문맥 길이. 한두 문장이 들어가는 정도."""

ORDER_TOLERANCE_SECS = 1.5
"""고른 단어의 시각이 이만큼까지는 거꾸로 가도 받아 준다. 두 청크의 시각은
같은 단어라도 0.75초 안팎 어긋나서(speakers.MAX_TIME_DELTA), 앞 청크 단어 다음에
뒤 청크 단어를 고르면 시각이 살짝 뒤로 갈 수 있다."""


MAX_NEW_WORDS = 12
"""경계 하나에 새로 넣을 수 있는 단어 수. 끝에서 빠진 몇 단어를 메우는 용도라
넉넉히 잡되, 겹침 구간을 통째로 새로 쓰지는 못하게 한다."""

_ID_TOKEN = re.compile(r"^([AB])(\d+)(?:=(.+))?$")


class BoundaryError(ValueError):
    """에이전트 응답이 패킷과 맞지 않는다. 메시지는 에이전트가 고쳐 다시 보낼 수 있게 쓴다."""


def _path(bundle: Path) -> Path:
    return bundle / FILE_NAME


def load(bundle: Path) -> dict[str, Any]:
    path = _path(bundle)
    if not path.exists():
        return {"decisions": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"decisions": {}}
    if not isinstance(data.get("decisions"), dict):
        data["decisions"] = {}
    return data


def _save(bundle: Path, data: dict[str, Any]) -> None:
    path = _path(bundle)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    locking.replace_file(tmp, path)


def _ordered(job: dict[str, Any]) -> list[dict[str, Any]]:
    # 시각순. 이어 받기 청크는 번호가 커도 원래 청크 바로 뒤에 온다.
    return sorted(job.get("chunks") or [],
                  key=lambda c: (float(c.get("start") or 0.0), int(c.get("index") or 0)))


def boundary_id(prev: dict[str, Any], nxt: dict[str, Any]) -> str:
    return "%d|%d" % (int(prev.get("index") or 0), int(nxt.get("index") or 0))


def _transcript(bundle: Path, chunk: dict[str, Any]) -> dict[str, Any] | None:
    if chunk.get("status") != "complete" or not chunk.get("transcript_path"):
        return None
    path = bundle / chunk["transcript_path"]
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def window(prev_t: dict[str, Any], next_t: dict[str, Any],
           prev: dict[str, Any], nxt: dict[str, Any]) -> tuple[float, float]:
    """두 전사가 함께 받아적은 시각 구간. 기계 대조와 같은 범위를 쓴다."""
    lo = next_t.get("chunk_start")
    hi = prev_t.get("chunk_end")
    lo = float(nxt["start"] if lo is None else lo)
    hi = float(prev["end"] if hi is None else hi)
    return lo - speakers.MAX_TIME_DELTA, hi + speakers.MAX_TIME_DELTA


def _words_between(words: list[dict[str, Any]], lo: float, hi: float) -> list[int]:
    return [i for i, w in enumerate(words) if lo <= float(w["start"]) < hi]


def _text(words: list[dict[str, Any]]) -> str:
    return " ".join(str(w.get("text", "")).strip() for w in words if str(w.get("text", "")).strip())


def _captions(bundle: Path, lo: float, hi: float) -> str:
    path = bundle / "raw" / "captions.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if payload.get("original") is False:
        return ""  # 번역 자막은 근거가 아니다 (merge.py 와 같은 규칙).
    cues = payload.get("cues") or []
    return " ".join(str(c.get("text", "")).strip() for c in cues
                    if float(c.get("end", 0)) > lo and float(c.get("start", 0)) < hi)


def build(bundle: Path, prev: dict[str, Any], nxt: dict[str, Any],
          prev_t: dict[str, Any], next_t: dict[str, Any],
          with_captions: bool = False) -> dict[str, Any]:
    lo, hi = window(prev_t, next_t, prev, nxt)
    pw, nw = prev_t.get("words") or [], next_t.get("words") or []
    a_idx, b_idx = _words_between(pw, lo, hi), _words_between(nw, lo, hi)
    a = [{"id": "A%d" % k, "text": pw[i]["text"], "start": round(float(pw[i]["start"]), 2)}
         for k, i in enumerate(a_idx)]
    b = [{"id": "B%d" % k, "text": nw[i]["text"], "start": round(float(nw[i]["start"]), 2)}
         for k, i in enumerate(b_idx)]
    before = [w for w in pw if lo - CONTEXT_SECS <= float(w["start"]) < lo]
    after = [w for w in nw if hi <= float(w["start"]) < hi + CONTEXT_SECS]
    basis = {"lo": round(lo, 3), "hi": round(hi, 3),
             "a": [(pw[i]["text"], round(float(pw[i]["start"]), 3)) for i in a_idx],
             "b": [(nw[i]["text"], round(float(nw[i]["start"]), 3)) for i in b_idx]}
    fingerprint = "sha256:" + hashlib.sha256(
        json.dumps(basis, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "boundary_id": boundary_id(prev, nxt),
        "fingerprint": fingerprint,
        "window": [round(lo, 2), round(hi, 2)],
        "context_before": _text(before),
        "A": a,
        "B": b,
        "context_after": _text(after),
        **({"captions": _captions(bundle, lo, hi)} if with_captions else {}),
        "_a_index": a_idx,
        "_b_index": b_idx,
        "_chunks": [int(prev["index"]), int(nxt["index"])],
    }


def _public(packet: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in packet.items() if not k.startswith("_")}


def _pairs(bundle: Path, job: dict[str, Any]):
    ordered = _ordered(job)
    for prev, nxt in zip(ordered, ordered[1:]):
        prev_t, next_t = _transcript(bundle, prev), _transcript(bundle, nxt)
        yield prev, nxt, prev_t, next_t


def _valid_decision(decisions: dict[str, Any], packet: dict[str, Any]) -> dict[str, Any] | None:
    decision = decisions.get(packet["boundary_id"])
    if decision and decision.get("fingerprint") == packet["fingerprint"]:
        return decision
    return None


def overview(bundle: Path, job: dict[str, Any]) -> dict[str, Any]:
    """경계 진행도. 결정이 낡았으면(전사가 바뀜) 검토 대기로 센다."""
    decisions = load(bundle)["decisions"]
    total = decided = ready = waiting = 0
    for prev, nxt, prev_t, next_t in _pairs(bundle, job):
        total += 1
        if prev_t is None or next_t is None:
            waiting += 1
            continue
        packet = build(bundle, prev, nxt, prev_t, next_t)
        if not packet["A"] and not packet["B"]:
            decided += 1  # 겹침에 단어가 없으면 합칠 것도 없다.
        elif _valid_decision(decisions, packet):
            decided += 1
        else:
            ready += 1
    return {"total": total, "decided": decided, "ready": ready, "waiting": waiting}


def next_packet(bundle: Path, job: dict[str, Any]) -> dict[str, Any] | None:
    decisions = load(bundle)["decisions"]
    for prev, nxt, prev_t, next_t in _pairs(bundle, job):
        if prev_t is None or next_t is None:
            continue
        packet = build(bundle, prev, nxt, prev_t, next_t, with_captions=True)
        if not packet["A"] and not packet["B"]:
            continue
        if _valid_decision(decisions, packet):
            continue
        return _public(packet)
    return None


INSTRUCTIONS = (
    "A는 앞 청크, B는 뒤 청크가 같은 오디오 구간을 각자 받아적은 것이다. 청크 가장자리"
    "(A의 끝, B의 처음)는 말이 잘려 빠지거나 틀리기 쉽다. context_before·context_after와 "
    "captions(YouTube 자막, 있으면)를 읽고, 실제로 말한 내용을 한 번씩만 담도록 A와 B의 단어 "
    "id를 말한 순서대로 골라 공백으로 이어 보낸다. 두 전사가 같은 말을 담은 부분은 한쪽만 "
    "고른다. 갈린 곳은 문맥에 맞는 쪽을 고른다. 화자가 실제로 반복한 말은 지우지 않는다. "
    "꼭 필요할 때만 고른 단어를 고치거나(A3=고친말) 빠진 단어를 넣는다(+넣을말, 한 단어씩). "
    "근거(문맥·자막) 없이 지어내지 않는다."
)


def _find_packet(bundle: Path, job: dict[str, Any], bid: str) -> dict[str, Any]:
    for prev, nxt, prev_t, next_t in _pairs(bundle, job):
        if boundary_id(prev, nxt) != bid:
            continue
        if prev_t is None or next_t is None:
            raise BoundaryError("경계 %s 의 두 청크가 아직 전사되지 않았습니다." % bid)
        return (build(bundle, prev, nxt, prev_t, next_t),
                prev_t.get("words") or [], next_t.get("words") or [])
    raise BoundaryError("경계 %s 가 없습니다. cueprecise_boundary 로 다시 받으세요." % bid)


def apply(bundle: Path, job: dict[str, Any], *, bid: str, fingerprint: str,
          pick: str) -> dict[str, Any]:
    """에이전트가 고른 단어 목록을 검증해 저장한다."""
    packet, prev_words, next_words = _find_packet(bundle, job, bid)
    if fingerprint != packet["fingerprint"]:
        raise BoundaryError("경계 %s 의 전사가 바뀌었습니다. cueprecise_boundary 로 다시 받으세요."
                            % bid)
    tokens = pick.split()
    if not tokens:
        raise BoundaryError("고른 단어가 없습니다. A·B 의 id 를 공백으로 이어 보내세요.")
    words = {"A": (packet["A"], packet["_a_index"]), "B": (packet["B"], packet["_b_index"])}
    seq: list[tuple[str, int | None, str | None]] = []  # (A|B|+, 패킷 번호, 고친/넣을 말)
    seen: set[tuple[str, int]] = set()
    last = float("-inf")
    for token in tokens:
        if token.startswith("+"):
            if not token[1:]:
                raise BoundaryError("넣을 말이 비었습니다: '+' 뒤에 단어를 붙이세요.")
            seq.append(("+", None, token[1:]))
            continue
        match = _ID_TOKEN.match(token.rstrip(",") if "=" not in token else token)
        side, k = (match.group(1), int(match.group(2))) if match else (None, -1)
        if side is None or k >= len(words[side][0]):
            raise BoundaryError("없는 id 입니다: %s. A0.. B0.. 와 A3=고친말, +넣을말 만 쓸 수 "
                                "있습니다." % token)
        if (side, k) in seen:
            raise BoundaryError("같은 id 를 두 번 골랐습니다: %s%d." % (side, k))
        start = float(words[side][0][k]["start"])
        if start < last - ORDER_TOLERANCE_SECS:
            raise BoundaryError("%s%d 가 앞 단어보다 %.1f초 앞섭니다. 말한 순서대로 고르세요."
                                % (side, k, last - start))
        seen.add((side, k))
        last = max(last, start)
        seq.append((side, k, match.group(3)))
    if sum(1 for s_, _, _ in seq if s_ == "+") > MAX_NEW_WORDS:
        raise BoundaryError("새로 넣는 단어는 경계 하나에 %d개까지입니다." % MAX_NEW_WORDS)
    if all(s_ == "+" for s_, _, _ in seq):
        raise BoundaryError("A·B 에서 고른 단어가 하나는 있어야 합니다.")

    source = {"A": prev_words, "B": next_words}
    lo, hi = packet["window"]

    def bounds(position: int) -> tuple[float, float]:
        side, k, _ = seq[position]
        word = source[side][words[side][1][k]]
        return float(word["start"]), float(word["end"])

    inserts: list[dict[str, Any]] = []
    position = 0
    while position < len(seq):
        if seq[position][0] != "+":
            position += 1
            continue
        run_end = position
        while run_end < len(seq) and seq[run_end][0] == "+":
            run_end += 1
        left_ref = next((p for p in range(position - 1, -1, -1) if seq[p][0] != "+"), None)
        right_ref = run_end if run_end < len(seq) else None
        left = bounds(left_ref)[1] if left_ref is not None else float(lo)
        right = bounds(right_ref)[0] if right_ref is not None else left + 0.3 * (run_end - position)
        right = max(right, left + 0.01 * (run_end - position))
        step = (right - left) / (run_end - position)
        ref = left_ref if left_ref is not None else right_ref
        for n, p_ in enumerate(range(position, run_end)):
            inserts.append({"text": seq[p_][2],
                            "start": round(left + step * n, 3),
                            "end": round(left + step * (n + 1), 3),
                            "speaker_from": [seq[ref][0], words[seq[ref][0]][1][seq[ref][1]]]})
        position = run_end

    picked = [(s_, words[s_][1][k], text) for s_, k, text in seq if s_ != "+"]
    display = [text if s_ == "+" else (text or words[s_][0][k]["text"]) for s_, k, text in seq]
    decision = {
        "fingerprint": packet["fingerprint"],
        "chunks": packet["_chunks"],
        "window": packet["window"],
        "a_presented": packet["_a_index"],
        "b_presented": packet["_b_index"],
        "keep_a": [i for s_, i, _ in picked if s_ == "A"],
        "keep_b": [i for s_, i, _ in picked if s_ == "B"],
        "edits": {"%s:%d" % (s_, i): text for s_, i, text in picked if text},
        "inserts": inserts,
        "pick": tokens,
        "text": " ".join(str(t) for t in display),
        "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    data = load(bundle)
    data["decisions"][bid] = decision
    _save(bundle, data)
    return decision


def keep_plan(bundle: Path, job: dict[str, Any]) -> dict[tuple[int, int], dict[str, Any]]:
    """assemble 이 쓸 결정. 지문이 지금 전사와 맞는 것만 넘긴다."""
    decisions = load(bundle)["decisions"]
    plan: dict[tuple[int, int], dict[str, Any]] = {}
    for prev, nxt, prev_t, next_t in _pairs(bundle, job):
        if prev_t is None or next_t is None:
            continue
        packet = build(bundle, prev, nxt, prev_t, next_t)
        decision = _valid_decision(decisions, packet)
        if decision is None:
            continue
        plan[(int(prev["index"]), int(nxt["index"]))] = {
            "a_presented": set(decision["a_presented"]),
            "b_presented": set(decision["b_presented"]),
            "keep_a": set(decision["keep_a"]),
            "keep_b": set(decision["keep_b"]),
            "edits": dict(decision.get("edits") or {}),
            "inserts": list(decision.get("inserts") or []),
        }
    return plan
