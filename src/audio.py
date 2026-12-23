"""Plan and extract overlap-safe MP3 chunks for long transcription jobs."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import runtime

DEFAULT_CHUNK_TARGET_SECS = 900.0
DEFAULT_CHUNK_MAX_SECS = 1200.0
"""청크는 15분 단위로 자르고, 남는 자투리는 따로 떼지 않고 청크들에 고루 나눠 붙인다.
다만 한 청크가 20분을 넘으면 개수를 하나 늘린다. 그래서 청크 수는
floor(길이/15분)에서 시작한다 (39분 영상은 13분 3개가 아니라 19.5분 2개, 60분은 15분 4개).

근거는 로컬 전사 41회다 (2026-12-22). 21분 이하 청크는 고장 0/13, 21~25분은
2/13, 25~30분은 4/15였다. 고장은 Gemini 가 `completed` 로 답하면서 도중부터
시각을 놓치는 것이다. 15분은 문서가 화자 구분+단어 시각을 함께 보장하는 길이다.
비용은 오디오 길이에 비례해서(초당 약 25토큰) 청크를 나눠도 거의 그대로이고,
늘어나는 것은 호출 수와 대기 시간뿐이다. 그래서 기준은 짧게 두고, 자투리 때문에
짧은 청크가 하나 더 생기는 것만 피한다. 남은 고장은 transcript_coverage 게이트가 잡는다.

이미 계획이 있는 번들은 이 값이 아니라 그 번들이 쓴 값을 계속 쓴다
(pipeline._resolve_chunk_plan). 기본값이 바뀌었다고 끝난 전사를 다시 사지 않게 하려는 것이다.
"""
DEFAULT_OVERLAP_SECS = 10.0

AUDIO_NAMES = ("source.m4a", "source.webm", "source.opus", "source.mp3")
"""전사 원본 오디오 후보. 받은 형식을 그대로 두므로 확장자가 여러 개다.

`source.mp3` 는 맨 뒤다. 예전 bundle 이 그 이름을 쓰므로 계속 인식하되,
새로 받을 때는 변환 없이 원본 형식을 쓴다. `source.mp4` 는 프레임용 영상이라
여기 없다.
"""


def source_audio(bundle: Path) -> Path | None:
    """bundle 의 원본 오디오. 없으면 None."""
    for name in AUDIO_NAMES:
        candidate = bundle / "raw" / name
        if candidate.exists():
            return candidate
    return None


def probe_duration(path: Path) -> float:
    command = [
        runtime.tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]
    result = subprocess.run(command, check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    try:
        duration = float(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError(f"ffprobe duration을 읽지 못했습니다: {result.stdout!r}") from error
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"오디오 길이는 양수여야 합니다: {duration}")
    return duration


def plan_chunks(
    total_secs: float,
    chunk_max_secs: float = DEFAULT_CHUNK_MAX_SECS,
    overlap_secs: float = DEFAULT_OVERLAP_SECS,
    target_secs: float | None = DEFAULT_CHUNK_TARGET_SECS,
) -> list[dict[str, Any]]:
    """청크 경계를 정한다. 길이는 언제나 전체를 균등하게 나눈 값이다.

    `target_secs` 가 있으면 floor(total/target) 개에서 시작한다. 자투리를 새 청크로
    떼지 않고 나눠 붙이므로 청크는 기준보다 길어지는 쪽으로 움직인다. 없으면
    (옛 번들) ceil(total/max) 개에서 시작한다. 어느 쪽이든 실제 길이(겹침 포함)가
    `chunk_max_secs` 를 넘으면 하나씩 늘린다.
    """
    if not math.isfinite(total_secs) or total_secs <= 0:
        raise ValueError("total_secs는 양수여야 합니다.")
    if not math.isfinite(chunk_max_secs) or chunk_max_secs <= 0:
        raise ValueError("chunk_max_secs는 양수여야 합니다.")
    if not math.isfinite(overlap_secs) or overlap_secs < 0:
        raise ValueError("overlap_secs는 0 이상이어야 합니다.")
    if overlap_secs >= chunk_max_secs:
        raise ValueError("overlap_secs는 chunk_max_secs보다 작아야 합니다.")
    if target_secs is not None and (not math.isfinite(target_secs) or target_secs <= 0
                                    or target_secs > chunk_max_secs):
        raise ValueError("target_secs는 0보다 크고 chunk_max_secs 이하여야 합니다.")

    if target_secs is None:
        count = max(1, math.ceil(total_secs / chunk_max_secs))
    else:
        count = max(1, math.floor(total_secs / target_secs))
    # 겹침을 더한 실제 길이가 상한을 넘으면 하나씩 늘린다.
    while total_secs / count + (overlap_secs if count > 1 else 0.0) > chunk_max_secs:
        count += 1

    core_secs = total_secs / count
    chunks: list[dict[str, Any]] = []
    for index in range(count):
        core_start = index * core_secs
        start = core_start if index == 0 else max(0.0, core_start - overlap_secs)
        end = total_secs if index == count - 1 else (index + 1) * core_secs
        if end - start > chunk_max_secs + 1e-6:
            raise AssertionError("계획된 청크가 chunk_max_secs를 초과했습니다.")
        chunks.append({
            "index": index,
            "start": round(start, 6),
            "end": round(end, 6),
            "path": f"raw/audio/chunk-{index:03d}.mp3",
            "status": "planned",
            "attempts": 0,
            "transcript_path": f"raw/transcripts/chunk-{index:03d}.json",
            "error": None,
        })
    return chunks


def file_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return f"sha256:{digest.hexdigest()}"


def extract_chunks(input_path: Path, bundle_root: Path, chunks: list[dict[str, Any]]) -> None:
    for chunk in chunks:
        output = bundle_root / str(chunk["path"])
        output.parent.mkdir(parents=True, exist_ok=True)
        duration = float(chunk["end"]) - float(chunk["start"])
        command = [
            runtime.tool("ffmpeg"), "-v", "error", "-y", "-ss", str(chunk["start"]),
            "-i", str(input_path), "-t", str(duration), "-vn", "-ac", "1",
            "-ar", "16000", "-b:a", "64k", str(output),
        ]
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def create_job(
    input_path: Path,
    bundle_root: Path,
    video_id: str,
    source: str,
    *,
    chunk_max_secs: float = DEFAULT_CHUNK_MAX_SECS,
    overlap_secs: float = DEFAULT_OVERLAP_SECS,
    language_codes: list[str] | None = None,
    chunk_target_secs: float | None = None,
) -> dict[str, Any]:
    duration = probe_duration(input_path)
    chunks = plan_chunks(duration, chunk_max_secs, overlap_secs, chunk_target_secs)
    extract_chunks(input_path, bundle_root, chunks)
    job = {
        "schema_version": 1,
        "video_id": video_id,
        "input": {"source": source, "fingerprint": file_fingerprint(input_path)},
        "config": {
            "chunk_max_secs": chunk_max_secs,
            "overlap_secs": overlap_secs,
            "language_codes": language_codes,
        },
        "status": "planned",
        "chunks": chunks,
    }
    if chunk_target_secs is not None:
        # 옛 번들의 config 에는 이 키가 없다. 없을 때 넣지 않아야 옛 config 와
        # 그대로 같아서 재등록이 계획을 다시 세우지 않는다.
        job["config"]["chunk_target_secs"] = chunk_target_secs
    _atomic_json(bundle_root / "job.json", job)
    return job


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--video-id", required=True)
    parser.add_argument("--source")
    parser.add_argument("--chunk-max-secs", type=float, default=DEFAULT_CHUNK_MAX_SECS)
    parser.add_argument("--chunk-target-secs", type=float, default=DEFAULT_CHUNK_TARGET_SECS)
    parser.add_argument("--overlap-secs", type=float, default=DEFAULT_OVERLAP_SECS)
    args = parser.parse_args()
    job = create_job(
        args.input, args.bundle, args.video_id, args.source or str(args.input),
        chunk_max_secs=args.chunk_max_secs, overlap_secs=args.overlap_secs,
        chunk_target_secs=args.chunk_target_secs,
    )
    print(f"{args.bundle / 'job.json'}: {len(job['chunks'])} chunks")


if __name__ == "__main__":
    main()
