# CONTRACT

**2026-09-17 개정.** 소유자가 claude 에게 이 파일의 수정 권한을 상시 위임했다.
claude 는 필요할 때 이 파일을 고치고, 고친 이유를 `DECISIONS/claude.md` 에 남긴다.
다른 에이전트는 여전히 수정하지 않는다.

**2026-08-30 개정.** codex 가 토큰 한도로 중단됐다. 프로젝트 소유자가 claude
에게 전권을 위임했고, 이 파일의 개정 권한도 함께 위임했다. 아래 소유권 표를
그에 맞춰 고친다. codex 가 복귀하면 소유자가 다시 나눈다.

## 1. 파일 소유권

| 파일 | 주인 | 다른 쪽 |
|---|---|---|
| `src/fetch_youtube.py` | claude | 읽기만 |
| `src/render.py` | claude | 읽기만 |
| `src/transcribe.py` | claude | 읽기만 |
| `src/merge.py` | claude | 읽기만 |
| `src/audio.py` | claude | 읽기만 |
| `src/usage.py` | claude | 읽기만 |
| `src/speakers.py` | claude | 읽기만 |
| `src/completeness.py` | claude | 읽기만 |
| `src/transcript_coverage.py` | claude | 읽기만 |
| `src/boundaries.py` | claude | 읽기만 |
| `CONTRACT.md` | 사람 | 읽기만 |
| `DECISIONS/codex.md` | codex | 읽기만 (codex 복귀 전까지 동결) |
| `DECISIONS/claude.md` | claude | 읽기만 |
| `tests/fixtures/**` | 사람 | 읽기만 |
| `tests/test_transcribe.py`, `tests/test_merge.py`, `tests/test_audio.py`, `tests/test_usage.py`, `tests/test_speakers.py`, `tests/test_completeness.py`, `tests/test_coverage.py`, `tests/test_boundaries.py` | claude | 읽기만 |
| `src/pipeline.py` | claude | 읽기만 |
| `src/context.py` | claude | 읽기만 |
| `src/visual.py` | claude | 읽기만 |
| `src/mcp_server.py` | claude | 읽기만 |
| `src/runtime.py` | codex | 읽기만 |
| `src/configuration.py` | codex | 읽기만 |
| `src/installer_support.py` | codex | 읽기만 |
| `src/cueprecise_cli.py` | codex | 읽기만 |
| `installer/**` | codex | 읽기만 |
| `tests/test_installer_support.py`, `tests/test_cli.py` | codex | 읽기만 |
| `tests/test_naming.py` | 사람 | 읽기만 |
| `src/chapters.py` | claude | 읽기만 |
| `src/summary.py` | claude | 읽기만 |
| `tests/test_fetch_youtube.py`, `tests/test_render.py`, `tests/test_pipeline.py`, `tests/test_context.py`, `tests/test_visual.py` | claude | 읽기만 |
| `tests/test_chapters.py`, `tests/test_summary.py`, `tests/test_mcp_server.py` | claude | 읽기만 |
| `src/locking.py` | claude | 읽기만 |
| `tests/test_locking.py` | claude | 읽기만 |
| `src/subtitle.py`, `src/viewer.py` | claude | 읽기만 |
| `tests/test_subtitle.py`, `tests/test_viewer.py` | claude | 읽기만 |

남의 파일은 고치지 않는다. 문제를 발견하면 자기 `DECISIONS` 파일에 적는다.

## 2. 데이터 계약

모든 단계는 JSON 파일로만 이어진다. 함수 시그니처를 공유하지 않는다.
시각 단위는 **초(float)**, 영상 시작 기준 절대값.

### captions.json — `fetch_youtube.py` 출력

```json
{
  "source": "youtube-ko-orig",
  "language": "ko-orig",
  "original": true,
  "video_id": "jcBDSLSeud4",
  "cues": [
    {"start": 207.68, "end": 209.42, "text": "했을까요? self"}
  ]
}
```

- `cues`는 `start` 오름차순.
- 롤링 중복이 제거된 상태여야 한다.
- 각 cue의 `start`는 **그 텍스트가 처음 등장한 블록의 start**를 쓴다.
- 자막 언어를 고정하지 않는다. 원어 자동자막(`.*-orig`)을 받으므로 한국어
  영상은 `ko-orig`, 영어 영상은 `en-orig`가 온다.
- `original`은 그 트랙이 **영상의 원어**인지를 뜻한다. `-orig`만 참이다.
  YouTube는 자동자막을 임의 언어로 기계 번역해 주므로, 영어 영상에 `ko`를
  요청하면 한국어 번역 자막이 내려온다. 번역된 트랙을 "원문이 무슨 언어인가"의
  근거로 쓰면 멀쩡한 전사를 번역문으로 오판한다.
- 원어 트랙이 없어 일반 자막으로 폴백할 때는 자동자막을 요청하지 않는다.
  사람이 올린 자막만 받고 `original`은 거짓이다.
- 여러 트랙이 받아지면 원어 트랙, 그다음 요청한 언어 순서로 고른다.
  파일 이름 순서로 고르면 번역 트랙이 뽑혀 `merge`가 없는 근거를 만들어낸다.

### metadata.json — yt-dlp 영상 정보 (추려서 저장)

`fetch` 단계가 미디어와 **같은 yt-dlp 호출**에 얹어 받는다. 왕복이 늘지 않는다.
소리·영상을 재사용해 그 호출이 돌지 않은 갈래에서는 받지 않는다(호출 0 보장).
자막 폴백이 도는 갈래에서는 이미 yt-dlp를 부르므로 없으면 같이 받는다.

원본 info.json은 580~730KB다. 언어 판정에 쓰는 것만 남겨 200바이트대로 줄인다.

```json
{
  "video_id": "jcBDSLSeud4",
  "title": "...",
  "channel": "MahlerLab",
  "language": "ko",
  "auto_caption_langs": ["ko-orig"],
  "subtitle_langs": [],
  "playable_in_embed": true
}
```

`language`와 `auto_caption_langs`만 번역문 판정의 근거로 쓴다. `title`과
`channel`은 사람이 번들을 알아보기 위한 것이고 판정에 쓰지 않는다.

`playable_in_embed`는 업로더가 외부 사이트(iframe) 재생을 껐는지다. yt-dlp가
주지 않으면 `null` — 판정 불가이고 차단하지 않는다. `register`/`subtitle`의
선행 검사(12·16절)가 이 필드만 본다. 뷰어 재생 가능 여부를 미디어를 받기
전에 공짜로 아는 유일한 근거다.

### transcript.json — `transcribe.py` 출력

```json
{
  "source": "gemini",
  "model": "gemini-3.5-transcribe",
  "language_codes": ["ko-KR"],
  "video_id": "jcBDSLSeud4",
  "words": [
    {"text": "했을까요?", "start": 207.6, "end": 208.1, "speaker": "spk:0"}
  ]
}
```

- `language_codes`가 `null`이면 자동 감지로 호출했다는 뜻.
- `speaker`는 `null` 가능.

### merged.json — `merge.py` 출력

`transcript.json`과 동일한 `words` 구조에 `origin` 필드를 더한다.

```json
{
  "source": "merged",
  "words": [
    {"text": "self", "start": 208.3, "end": 208.6,
     "speaker": "spk:0", "origin": "youtube"}
  ]
}
```

- `origin`은 `"gemini"` 또는 `"youtube"`.
- 기본 골격은 gemini. youtube는 빈 구간을 메우는 용도로만 들어간다.
  gemini 단어는 고치지 않는다. 삽입만 한다.
- 삽입은 두 조건을 **모두** 만족할 때만 한다.
  1. 앞 단어 `end`와 다음 단어 `start` 간격 > 1.5초
  2. 그 다음 단어가 한국어 조사로 시작 (`의` `와` `과` `을` `를` `라는`
     `이라는` `라고` `이라고`)
- 따라서 **한국어가 아닌 영상에서는 `youtube_words_inserted`가 항상 0이다.**
  코드가 그렇게 정해져 있다. 이 단계는 Gemini가 영어 용어를 한글 음차로
  뭉개는 현상을 되돌리는 장치이므로, 대상 언어가 아닌 영상에서 0이 나오는
  것은 실패가 아니라 조건 미충족이다.
- **다른 언어로 넓힐지는 결정하지 않았다.** 영어 영상 1편 실측에서는 자막이
  보탤 것이 없었으나(`DECISIONS/claude.md` 2026-08-31) n=1이라 일반화하지
  않는다. 넓히려면 표본을 더 모은 뒤 정한다.
- 영어 영상에서도 자막은 계속 받는다. 4절 번역문 가드, 언어 판정, 보관에
  쓴다. 다만 `merged.json` 본문에는 들어가지 않는다.

## 3. render.py 입력 규약

`words` 배열을 가진 JSON이면 무엇이든 받는다. `transcript.json`과
`merged.json` 둘 다 동일하게 처리된다. `origin` 필드는 무시해도 된다.

출력 규칙:

- 큐 분할 조건 (하나라도 걸리면 자른다)
  - 화자 변경
  - 앞 단어 `end`와 다음 단어 `start` 간격 > 0.65초
  - 큐 길이 > 7.0초
  - 줄바꿈했을 때 최대 줄 수 초과
- 줄 폭: 인자로 받는다. 한국어 20, 영어 42.
- 최대 2줄.
- **넘치는 텍스트는 다음 큐로 넘긴다. 잘라 버리지 않는다.**

마지막 항목이 핵심이다. 초기 비교 기준으로 사용한 전사 도구는
`format.py:108`에서 `return lines[:MAX_LINES_PER_CUE]`로 초과분을 버려
23분 영상 텍스트의 97%를 소실시킨다. 같은 실수를 반복하지 않는다.

## 4. 검증 기준

`tests/fixtures/`의 샘플로 확인한다. 영상 `jcBDSLSeud4` 기준:

| 항목 | 기대값 |
|---|---|
| YouTube srt 원본 자막 줄 | 1800 |
| 롤링 중복 제거 후 | 603 |
| 제거 후 단어 수 | 2752 |
| 반복 길이 3회인 구간 | 597건 |
| Gemini 단어 수 | 2856 ~ 2898 |
| 렌더 결과 단어 보존율 | 100% (소실 0) |
| 정상 전사의 한글 비율 | 99% 이상 |

### 원본 오디오 음질을 낮추지 않는다

`AUDIO_FORMAT`은 최고 음질을 받는다. 청크를 16kHz 모노 64k로 다시 인코딩하므로
원본 음질이 무관해 보이지만, 실측 결과 **원본 음질이 모델의 응답 안정성 자체를
바꾼다.** `jcBDSLSeud4` A/B (2026-08-31):

| 음질 | 실행 | 한국어 전사 성공 |
|---|---|---|
| opus 103k (16.8MB) | 3회 | 3/3 |
| opus 65k (10.95MB) | 1회 | 0/1 — 영어 번역문 |
| opus 46k (7.76MB) | 3회 | 0/3 — 번역문 1, 빈 응답 2 |

절감액(58분 기준 42.6MB → 20.3MB)이 커도 채택하지 않는다. 전사가 실패하면
남는 것이 없다.

### 번역문을 결과로 받아들이지 않는다

Gemini는 조건에 따라 받아적기 대신 번역문을 돌려준다. 번역문은 단어 수도 많고
문장도 자연스러워 사람 눈에 정상으로 보이지만 **원문이 아니므로 근거로 쓸 수
없다.** `transcribe` 단계는 청크마다 이것을 판정하고, 걸리면 그 자리에서
멈춘다 — 남은 청크의 호출을 아낀다.

판정은 이미 받아둔 자료로만 한다. 추가 호출을 쓰지 않는다.

근거는 센 것부터 본다. 앞의 것이 있으면 뒤는 보지 않는다.

1. 같은 시간대의 **원어 자막**(`original: true`)이 어느 문자 체계 30% 이상인데
   전사가 그 문자 5% 미만이면 번역문으로 본다.
2. 자막이 없어도 **요청한 언어**가 있으면 그 언어의 문자로 판정한다.
3. 둘 다 없으면 **영상 메타데이터**(`raw/metadata.json`)를 본다. `language`
   필드와 `auto_caption_langs`(yt-dlp `automatic_captions` 에서 `*-orig` 트랙만
   추린 것)만 쓴다 — 둘 다 소리에 대한
   정보다. **제목·설명글의 문자는 쓰지 않는다.** 한국어 강의에 영어 제목을
   다는 일이 흔해, 글자와 말이 어긋나면 멀쩡한 전사를 막게 된다.

- 대조는 **청크의 시간 범위와 겹치는 자막**으로 한다. 영상 전체 자막과
  대조하면 한국어 강의 중간의 영어 발표 구간이 통째로 걸린다.
- 셋 다 없으면 판정하지 않는다. 이때는 **판정하지 않았다는 사실을 남긴다** —
  `job.json`의 `translation_guard`가 `"skipped"`가 되고 `status`가 그대로
  보고한다. 조용히 통과시키면 사람은 검사를 통과한 줄 안다.
- 임계값은 영어 용어가 섞인 한국어 강의를 오탐하지 않게 잡는다. 정상 전사는
  한글 99%대, 번역문 사례는 0%였다.

멈춘 뒤의 복구는 `--language`로 원어를 지정한 재실행이다. **언어를 바꾸면
config가 달라져 그 영상의 청크를 전부 다시 부른다.** 언어가 뒤섞인 결과나
어긋난 타임스탬프를 조용히 만드는 것보다 낫다는 판단이다. 설정을 바꾸지 않은
재실행은 저장된 응답을 다시 읽어 같은 판정을 내며 호출을 쓰지 않는다.

## 5. 협업 규약

원격: `https://github.com/Nattentia/cueprecise`

### 작업 공간 분리

같은 클론에서 둘이 동시에 작업하면 브랜치를 나눠도 워킹 트리에서
서로 덮어쓴다. 각자 자기 클론이나 worktree 를 쓴다.

2026-08-31 현재 codex 는 복귀하지 않았고 그 클론은 지웠다. claude 단독으로
작업한다. 다시 나눌 때는 소유자가 이 절과 1절 소유권 표를 고친다.

### 브랜치

- `main` 에 직접 커밋하지 않는다.
- 자기 접두사 브랜치를 판다: `claude/<주제>`, `codex/<주제>`
- 푸시 후 PR 을 연다. 사람이 검토하고 머지한다.

```
git switch -c codex/fetch-youtube
git add src/fetch_youtube.py
git commit -m "feat: youtube ko-orig 자막 취득 및 롤링 중복 제거"
git push -u origin codex/fetch-youtube
gh pr create --fill
```

### 커밋

- 자기 소유 파일만 담는다.
- 한 커밋에 한 가지 변경.
- 작업을 마치면 `DECISIONS/<자기이름>.md`에 append: 날짜 / 무엇을 / 왜.

### 상대 작업 확인

머지된 결과는 `git pull` 로 받는다. 진행 중인 것은 PR 에서 본다.

```
git pull origin main
gh pr list
```

## 6. 확장 호환성 규칙

이 절 이후는 장기 영상과 영속 컨텍스트를 위한 **추가 계약**이다. 2~4절의
기존 JSON 필드와 단일 파일 실행 경로는 그대로 유지한다.

- 기존 필드를 삭제하거나 의미를 바꾸지 않는다. 새 필드는 optional로 추가한다.
- 모든 시간은 영상 시작 기준 절대 초(float)다.
- raw 산출물은 수정하지 않는다. 보정·병합·요약은 derived 산출물로 쓴다.
- 각 단계는 같은 입력 fingerprint와 설정이면 재실행해도 같은 checkpoint를
  안전하게 재사용해야 한다.
- 부분 실패를 성공으로 숨기지 않는다. 완료된 청크와 실패 원인을 manifest에 남긴다.
- 새 writer가 만든 파일은 구 reader가 모르는 필드를 무시해도 기존 기능이 동작해야 한다.
- 호환 불가능한 변경은 `schema_version`을 올리고 별도 migration을 제공하기 전에는 금지한다.
- 설치형 진입점 `cueprecise run|status|purge`는 기존 `python src/pipeline.py`와 같은 CLI
  계약을 제공한다. `cueprecise-mcp`는 기존 `python src/mcp_server.py`와 같은 stdio MCP
  계약을 제공한다.
- 기존 `python src/*.py` 단일 파일 실행 경로는 설치형 진입점과 함께 유지한다.

## 7. job.json — 장기 작업 manifest

`audio.py`가 계획을 만들고 `pipeline.py`가 상태를 갱신한다.

```json
{
  "schema_version": 1,
  "video_id": "jcBDSLSeud4",
  "input": {
    "source": "https://www.youtube.com/watch?v=jcBDSLSeud4",
    "fingerprint": "sha256:..."
  },
  "config": {
    "chunk_max_secs": 1790.0,
    "overlap_secs": 10.0,
    "language_codes": null
  },
  "status": "partial",
  "chunks": [
    {
      "index": 0,
      "start": 0.0,
      "end": 1410.0,
      "path": "raw/audio/chunk-000.mp3",
      "status": "complete",
      "attempts": 1,
      "transcript_path": "raw/transcripts/chunk-000.json",
      "error": null
    }
  ]
}
```

- `status`: `planned | running | partial | complete | failed`.
- 청크 길이는 언제나 전체 길이를 균등하게 나눈 값이다. 청크 수는
  `config.chunk_target_secs`(기본 900초)가 있으면 `floor(total_secs / chunk_target_secs)`,
  없으면(옛 번들) `ceil(total_secs / chunk_max_secs)`에서 시작한다. 겹침을 더한 실제
  길이가 `chunk_max_secs`(기본 1200초)를 넘으면 하나씩 늘린다. 곧 15분 단위로 자르되
  자투리는 새 청크로 떼지 않고 나눠 붙인다(39분 영상은 19.5분 2개, 60분은 15분 4개).
  근거: 로컬 전사 41회에서 21분 이하 청크는 고장 0/13, 21~25분 2/13, 25~30분 4/15.
- 각 청크는 검증 후에도 `chunk_max_secs`를 넘으면 안 된다.
- `chunk_target_secs`는 값이 있을 때만 `config`에 적는다. 옛 `config`와 같아야
  재등록이 계획을 다시 세우지 않기 때문이다.
- 등록할 때 값을 명시하지 않으면, 이미 `job.json`이 있는 번들은 그 번들의
  `chunk_max_secs`와 `chunk_target_secs`를 이어 쓰고, 새 번들만 현재 기본값을 쓴다.
  상한만 명시하면 기준 길이 없이 그 상한으로만 나눈다.
- 첫 청크 외에는 앞 청크와 `overlap_secs`만큼 겹칠 수 있다.
- `path`와 `transcript_path`는 knowledge bundle 루트 기준 상대 경로다.
- 실제 API 요청 직전에 `attempts`를 증가시킨다.
- 완료 checkpoint가 fingerprint/config와 일치하면 API를 다시 호출하지 않는다.
- **청크 완료는 응답 상태가 아니라 덮임으로 판정한다.** Gemini 는 `completed`
  응답으로 받아적기를 멈추거나 단어 시각을 망가뜨린다(실측: 로컬 40개 청크 중 6개).
  검증 근거는 **원본 오디오의 무음 검출 하나**다(`transcript_coverage.silent_spans`).
  두 단계가 같은 측정을 쓴다:
  1. 응답 안 덩어리 고르기(`transcribe._split_misplaced`, §8).
  2. 덮임 게이트(`transcript_coverage.assess`): 단어 사이 구멍에서 소리가 난 시간이
     `MISSING_SOUND_SECS`(120초) 이상이면 빠진 것이다. 자막은 판정을 되돌리기만 한다
     (구멍 안 자막 단어가 8개 미만이면 음악으로 본다). 결과는 청크 transcript 의
     `coverage`(`verdict`, `missing`, `largest_hole_sound_secs`, `sound_measured`,
     잘랐으면 `cut_at`, `dropped_after_cut`)로 남는다.
- 빠진 구멍이 있으면 첫 구멍에서 청크를 자른다: 구멍 뒤 단어를 덜어 내고 transcript 의
  `chunk_end` 를 구멍 시작으로 고친 뒤, 구멍부터 원래 청크 끝까지를 새 청크로 계획에
  덧붙여 같은 실행 안에서 이어 받는다. 청크들은 시각순 사슬로 남는다. 이어 받기
  청크는 optional `continues`(원래 청크 `index`)와 `for_hole`([시작, 끝])을 갖고,
  `index` 는 기존 최댓값 + 1이다. `chunks` 는 `start` 순으로 둔다. 번호는 이름표일 뿐
  시각 순서가 아니다 — 청크를 잇는 쪽은 `chunk_start` 로 정렬한다.
- 같은 구멍을 이어 받기로 물었는데 `MIN_PROGRESS_SECS` 도 못 나아갔으면 더 묻지 않는다.
  원래 청크 하나에 이어 받기는 `MAX_CONTINUATIONS`(4)회까지다. 메우지 못한 구멍은
  optional `coverage_gaps` 에 남기고 job `status` 를 `partial` 로 둔다. 완료로 숨기지 않는다.
- 이어 받기 청크에서만 단어 0개를 결과로 받는다(그 구멍은 위 규칙으로 gap 이 된다).
  원래 청크의 빈 응답은 여전히 실패다.
- 원본 오디오가 없어 무음을 못 재면 구멍 전체를 소리로 본다(확인하는 쪽으로 기운다).
- `coverage` 가 없는 완료 청크(이 규칙 이전에 만든 번들)는 다음 `transcribe` 에서 다시
  판정한다. 저장된 응답을 다시 읽을 수 있으면 호출 없이 다시 파싱하고, 빠진 구멍이
  있을 때만 Gemini 를 부른다.

## 8. transcript 확장 — 청크와 화자

2절의 `transcript.json`/`merged.json` word 구조에 아래 필드를 optional로 추가한다.

```json
{
  "text": "안녕하세요",
  "start": 0.9,
  "end": 1.6,
  "speaker": "spk:0",
  "speaker_raw": "spk:0",
  "speaker_global": "speaker:0",
  "speaker_status": "inferred",
  "speaker_evidence": "overlap"
}
```

- `speaker`는 기존 reader 호환을 위해 유지하며, global이 확정되면 그 표시값을 쓴다.
- `speaker_raw`는 API가 해당 호출에서 준 값을 절대 덮어쓰지 않는다.
- `speaker_status`: `confirmed | inferred | unresolved`.
- `speaker_evidence`: `overlap | source-name | voice-embedding | manual | null`.
- 청크 transcript 최상위에는 `chunk_index`, `chunk_start`, `chunk_end`를 optional로 둔다.
- 저장되는 word timestamp는 언제나 절대 시각이다.
- **단어가 시간순으로 온다고 가정하지 않는다.** 여러 사람이 겹쳐 말하면 맞장구가
  앞 단어보다 이른 시각으로 온다(실측 54분 대담에서 4,156단어 중 393건). 유효성은
  단어 하나하나를 놓고 본다: offset 존재, 음수 아님, `end >= start`, 오디오 길이
  안. 순서는 저장 직전 start 로 정렬해 맞춘다.
- **고친 값은 다음 단어의 기준으로 삼지 않는다.** 잘못된 값 하나가 뒤를 오염시키면
  안 된다(실측: `start=22,979s` 한 단어 때문에 뒤 3,602단어가 전부 손상으로 걸렸다).
- **타임라인은 처음부터 이어진다.** 응답을 시각이 이어지는 덩어리로 나눠(60초 넘게
  튀면 새 덩어리) 응답 순서대로 본다. 받아들인 타임라인보다 크게 뒤로 간 덩어리와,
  소리가 120초 이상 나는 구간을 건너뛰어 앞으로 간 덩어리는 시각이 틀린 것이다. 이런
  덩어리가 있으면 시각이 크게 망가진 낱단어(end 없음, end ≪ start, 오디오 밖)도 함께
  떼어 `misplaced_words` 에 남긴다. 실측 유형: 끝에 깨진 토큰(`が表示なし` 6.9초),
  10~20초를 맴돎, 남은 내용을 청크 전체에 늘어뜨림, 앞쪽 일부가 1,000초대로 튐.
  떼어 낸 자리는 §7 덮임 게이트가 구멍으로 잡는다. 떼어 낼 덩어리가 없으면 손대지
  않아 "전반적 손상이면 중단" 규칙이 그대로 돈다. 오디오 길이를 모르면 자르지 않는다.
- 같은 시각의 같은 글자는 한 번만 남긴다. 모델이 같은 구간을 두 번 뱉는 일이 있다
  (실측 8,176단어 중 148단어). 지운 개수는 `duplicate_words_removed`로 남긴다.
- `captions.json`의 `video_id`는 번들 이름으로 고정한다. 파일 이름에서 뽑으면
  통합 취득의 `media.<format_id>.<lang>.srt` 때문에 `media.251-2`가 들어가 `merge`가
  멈춘다.
- overlap 병합은 원문과 raw speaker를 보존하고, 중복 제거 내역을 derived metadata에 남긴다.
- 근거가 약하면 화자를 임의 확정하지 않고 `unresolved`로 둔다.

## 9. 로컬 Gemini 사용량 원장

`usage.py`가 API 키 hash별·Pacific 날짜별 요청 시도 횟수를 로컬에 저장한다.
원문 API 키는 절대 저장하지 않는다.

작업 전과 실제 요청 후 다음을 표시한다.

```text
오늘 로컬 기록: 7회
이번 작업 예상: 3회
작업 후 예상: 10회
설정된 일일 한도: 25회
예상 잔여: 15회
초기화: Pacific midnight
정확도: local estimate
```

- 일일/RPM 한도는 설정값이며 모델 한도로 하드코딩하지 않는다.
- 카운터는 실제 요청 직전에 증가한다. API 실패와 429도 시도 횟수에 포함한다.
- google-genai 의 자동 재시도는 끈다(`HttpRetryOptions(attempts=1)`). 켜 두면 요청
  하나가 서버에서는 최대 5번이 되는데 장부에는 1번만 남는다.
- SDK 가 긴 출력을 이어받으려고 요청을 더 보내면(automatic continuation,
  응답의 `continuation_ids`), 첫 요청 말고 나간 수만큼 응답을 받은 뒤 더 센다.
  이어받기 중간에 실패해도 이미 나간 요청을 센다.
- 응답 `status` 가 `completed` 가 아니면(`incomplete`, `requires_continuation`,
  `failed` 등) 끊긴 전사로 보고 쓰지 않는다. 상태 키가 없는 옛 원문은 그대로 쓴다.
- checkpoint 재사용, render, merge, YouTube 작업은 Gemini 호출로 세지 않는다.
- 원장은 file lock과 atomic replace로 갱신한다.
- 예상 잔여를 넘으면 무료 모드에서는 batch 시작 전에 중단한다.
- 429를 받으면 새 청크 호출을 중단하고 manifest에 원인을 기록한다. 본문이 일일
  한도(`PerDay`)를 말하면 장부를 설정 한도까지 올리고 `exhausted` 를 남겨, Pacific
  자정까지 사전 점검이 막도록 한다. 분당 한도 429 는 장부를 건드리지 않는다.
- `cueprecise_register`(전사를 돌린 경우)와 `cueprecise_status` 결과에 `usage` 를
  싣는다: `day`, `attempts`, `daily_limit`, `remaining`, `resets_at`, `accuracy`,
  소진 시 `exhausted`. 남은 요청이 한도의 20% 이하이거나 0이면 `warning` 문장을
  붙인다. 에이전트는 `warning` 이 있을 때만 사용자에게 알린다.
- 로컬 수치는 추정치이며 AI Studio의 서버 수치가 최종 권위다.

## 10. knowledge bundle과 검색 계약

영상 하나의 영속 자료는 다음 구조를 기본으로 한다.

```text
data/<video_id>/
  job.json
  raw/
    captions.json
    metadata.json
    audio/
    transcripts/
    frames/
  derived/
    transcript.json
    merged.json
    chapters.json
    frames.json
    output.srt        선택 (render)
    output.txt        선택 (render)
  index.sqlite3       transcript/chapter/frame 색인 + 요약
  translations/
    <lang>.json       호스트 번역 자막 (16절)
```

- 위 구조는 **가능한 산출물의 전체 목록**이다. "선택"으로 표시한 것은 기본
  실행에서 만들지 않고, 요청이 있을 때 해당 단계만 돌려 만든다. 기능과 검증
  기준은 그대로다 — SRT/TXT의 단어 보존율 100%는 언제 만들든 지켜야 한다.
- 기본 실행은 **요약과 후속 원문 검색에 필요한 자료를 모두 만든다.** 그 판단
  기준은 "이 파일을 읽는 코드가 있는가"다. `output.srt`/`output.txt`를 읽는
  코드는 없다. 근거 검색은 `merged.json`과 `index.sqlite3`가 한다.

- `context.py`는 SQLite에 transcript span, chapter, entity/term, speaker, frame을 색인한다.
- 요약은 파일로 만들지 않고 `index.sqlite3`의 `metadata` 테이블에 둔다.
  형식과 보관 규칙은 14절이 정한다.
- 각 검색 결과는 최소 `video_id`, `start`, `end`, `text`, `source_path`,
  `source_kind`, `confidence`를 반환한다.
- 답변은 검색된 transcript/frame 근거와 timestamp를 포함한다.
- 새 대화에서는 대화 기록이 아니라 `video_id`의 bundle과 index에서 복원한다.
- 근거가 없거나 약하면 추측하지 않고 evidence 부족을 반환한다.
- 입력/config fingerprint가 달라지면 잘못된 cache를 재사용하지 않는다.
- raw 삭제는 명시적 별도 명령으로만 가능하다. derived는 raw에서 재생성 가능해야 한다.

## 11. frames.json — 시각 자료 색인

```json
{
  "schema_version": 1,
  "video_id": "jcBDSLSeud4",
  "frames": [
    {
      "timestamp": 208.0,
      "path": "raw/frames/000208000.jpg",
      "reason": "screen-reference",
      "ocr_text": "self supervised learning",
      "confidence": 0.82
    }
  ]
}
```

- 균일 전체 프레임 추출을 기본값으로 하지 않는다.
- transcript의 화면 참조, 코드/표/도식 후보, 사용자 요청 시각을 우선한다.
- OCR 텍스트는 transcript를 조용히 덮어쓰지 않고 독립 provenance로 저장한다.

## 12. pipeline과 MCP 완료 조건

`pipeline.py`는 각 단계를 독립적으로 재실행할 수 있게 조정하고 JSON 파일로만
연결한다. MCP 도구 이름은 `cueprecise_` 접두사를 쓴다.

`mcp_server.py` 는 스펙 `2026-07-28`(악수 없이 요청마다 판을 싣는 방식)과 그
이전 악수 방식을 **둘 다 받는다.** `handle()` 은 요청 사이에 아무 상태도 두지
않는 순수 함수로 유지한다. 이것이 신식의 전제이고, 세션을 두는 순간 깨진다.
`server/discover` 는 지원 판과 정체를 알리고, `initialize` 는 그대로 받는다.
`_meta` 에 우리가 모르는 판이 실려 오면 `-32022` 와 지원 목록으로 거절하되,
판이 실려 있지 않으면 따지지 않는다. 구식 요청에는 그 자리가 없기 때문이다.

`mcp_server.py`는 최소 다음 동작을 제공한다.

- 영상 등록/분석 시작
- 작업 상태와 로컬 Gemini 사용량 추정 조회
- 영상 개요와 timestamp 목차 조회
- 내용 질의 및 근거 span/frame 반환
- 특정 내용/시각의 자막과 프레임 조회
- derived 재생성 및 명시적 영상 자료 삭제
- 번역 자막 작업 패킷 조회와 호스트 번역 저장 (16절)
- 청크 경계 검토 패킷 조회와 호스트 결정 저장 (`cueprecise_boundary`, `cueprecise_set_boundary`)

**등록은 전사가 필요하면 백그라운드로 돈다.** 도구 호출은 요청 하나에 응답 하나라서,
등록이 전사 내내 응답을 붙잡으면 호스트가 그 사이에 아무것도 못 한다. 그래서
`cueprecise_register` 는 전사 단계가 들어 있으면 작업 스레드를 띄우고 바로 응답한다
(`wait: true` 면 예전처럼 끝까지 기다린다). 이것이 `handle()` 무상태 원칙의 유일한
예외다. 실행 상태(`state`, `stage`, `error`)만 프로세스 메모리에 두고, 프로세스가 끝나면
사라진다. 진행 자체는 `job.json` 에 있으므로 다시 등록하면 이어받는다. 같은 번들에
작업이 돌고 있으면 두 번째 등록은 새로 시작하지 않고 `already_running` 을 돌려준다.

**청크 경계 검토.** 이웃한 두 청크의 겹침 구간은 두 전사가 갈린다. 철자·시각이 같은 단어만
지우는 기계 대조는 갈린 곳을 둘 다 남긴다(실측: 경계 25곳 거의 전부, "해주는 해 주는",
"강릉시, 광명시"). 갈린 곳은 호스트 에이전트가 앞뒤 문맥을 읽고 판단한다.

- 두 청크가 다 끝난 경계부터 패킷이 나온다. 패킷은 겹침의 두 전사(A=앞 청크, B=뒤 청크,
  단어 id 포함)와 앞뒤 30초 문맥이다. 호스트는 등록 직후부터 패킷을 받아 전사가 도는
  사이에 처리한다. 준비된 경계가 없으면 `cueprecise_boundary` 가 최대 `wait_secs` 기다린다.
- 호스트는 A·B 의 단어 id 를 말한 순서대로 골라 보낸다. 새 단어를 지어내거나 철자를
  고치지 않는다. 그래야 단어별 시각과 화자 라벨이 산다. 없는 id, 중복 id, 1.5초 넘게
  거꾸로 가는 순서는 거절한다.
- 결정은 번들 루트 `boundaries.json` 에 두 전사의 지문과 함께 남는다. 전사가 바뀌면 그
  결정은 쓰지 않고 다시 묻는다. assemble 은 결정이 있는 경계에서 고른 단어만 남기고,
  없는 경계는 기계 대조로 합친다. 화자 정합은 어느 쪽이든 겹침 전체로 먼저 한다.
- 백그라운드 등록은 호스트가 이번 실행에서 경계 검토를 시작했을 때만, assemble 직전에
  남은 경계를 최대 300초 기다린다. 아무도 검토하지 않으면 기다리지 않는다.
- assemble 이 지난 뒤 결정이 들어오면 assemble·merge·chapters·index 를 다시 돌린다
  (Gemini 호출 없음). `status.boundaries` 는 `total / decided / ready / waiting` 을 보인다.

최종 acceptance:

- 30분 이하와 초과 영상 모두 처리한다.
- 청크 실패 후 완료 청크를 재호출하지 않고 재개한다.
- 영어 용어 provenance와 화자 raw/global/unresolved를 확인할 수 있다.
- SRT/TXT 단어 보존율 100%다. 기본 실행이 그 파일을 만들지 않아도 `render`를
  돌리면 보존율은 지켜져야 한다.
- 프로세스와 대화가 끝난 뒤에도 bundle+SQLite로 후속 질의가 가능하다.
- 필수 답변에는 source와 timestamp가 있다.
- 전사가 번역문이면 성공으로 처리하지 않는다 (4절).

기본 실행과 선택 단계:

- 단계 목록은 "실행할 수 있는 단계"(`STAGES`)와 "생략하면 도는
  단계"(`DEFAULT_STAGES`)를 구분한다. 둘을 한 상수로 겸하면 기본을 바꿀 때마다
  호출부마다 예외가 생긴다.
- 명시적 단계 선택은 기본 목록이 아니라 항상 전체 목록에서 검증한다. 기본에서
  빠진 단계도 이름을 대면 돌아야 한다.
- `status`는 선택 산출물의 부재를 실패로 보이게 하지 않는다.
- 사용자가 영상 취득을 껐으면(`--skip-video`) 뒤의 단계가 그것을 되돌려
  받아오지 않는다. 프레임이 필요한데 영상이 없으면 그때 받아오되, 끄라는
  지시가 있었으면 받지 않는다.
- 네트워크를 쓰기 전에 그 결과를 쓸 수 있는지 먼저 확인한다. 전사가 없는
  bundle에서 프레임을 요청하면 영상을 받기 전에 실패해야 한다.
- 업로더가 외부 사이트 재생을 끈 영상(`playable_in_embed: false`)은 미디어를
  받기 전에 `--skip-download --dump-json`으로 몇 초짜리 메타데이터만 받아
  판정하고, 등록 자체를 하지 않는다 — Gemini 호출·다운로드·전사가 전부 0이다.
  `fetch`가 선택 단계에 없으면(이미 받아둔 번들의 `transcribe`/`render` 등
  일부 재실행) 새로 받을 미디어가 없으므로 검사하지 않는다. 전사가 이미 끝난
  번들도 검사하지 않는다(이미 쓴 비용, 남은 단계는 Gemini도 다운로드도 안
  쓴다). `cueprecise_register`의 `allow_blocked_embed`(CLI
  `--allow-blocked-embed`)를 주면 강제로 진행한다 — 뷰어 재생 없이
  분석·정리만 원하는 경우다. 판정 불가(`null`)는 차단하지 않는다.

## 13. chapters.json — 챕터 색인

`chapters.py` 출력. `derived/chapters.json`.

```json
{
  "schema_version": 1,
  "video_id": "87DyyMV0kCY",
  "transcript_fingerprint": "sha256:0929b5...",
  "generation": {
    "boundaries": "local",
    "titles": "youtube+local-keywords",
    "quality": "provisional"
  },
  "chapters": [
    {
      "id": "chapter-01",
      "start": 10.8,
      "end": 262.8,
      "title": "지하 게시판이 생긴 경위",
      "title_source": "local-keywords",
      "keywords": ["ai", "task", "security"],
      "excerpts": ["When we give AI agents these difficult tasks, ..."],
      "needs_title": true
    }
  ]
}
```

- `id`는 `chapter-01` 형식으로 1부터 센다. 요약이 이 값으로 챕터를 가리키므로
  번호를 다시 매기면 요약의 참조가 끊긴다.
- 챕터 사이에 겹침도 빈틈도 없다. 앞 챕터의 `end`가 다음 챕터의 `start`다.
  첫 챕터는 첫 발화에서 시작하므로 영상 머리의 무음은 어느 챕터에도 안 든다.
- 경계 길이는 목표 300초, 최소 120초, 최대 480초. 문장 끝을 찾아 자른다.
- **`title`은 100자를 넘지 않는다.** 넘겨 받으면 거절한다. 상한이 없던 때
  제목이 172자(4문장+이모지)까지 늘어난 적이 있다.
- `title_source`는 제목의 출처다. `youtube`(영상이 단 챕터), `local-keywords`
  (키워드 나열), `host-llm`(호스트가 지음).
- `needs_title`이 참이면 제목이 키워드 나열이라는 뜻이다. 호스트가
  `cueprecise_set_chapter_titles`로 제목을 넣는다. **그때 경계는 바뀌지 않는다** —
  제목만 갈아끼운다. 경계가 함께 흔들리면 요약의 시각 인용이 어긋난다.
- `transcript_fingerprint`는 이 챕터를 만든 전사의 지문이다. 전사가 바뀌면
  챕터를 다시 만든다.
- `generation.quality`는 `provisional`(제목이 아직 키워드) 또는
  `enhanced`(호스트가 제목을 하나라도 지음). `generation.titles`는
  `youtube+local-keywords` 또는 `host-llm+fallback`.

## 14. 요약

**요약은 파일이 아니다.** `index.sqlite3`의 `metadata` 테이블에 `summary`
키로 둔다. 번들에 파일을 하나 더 만들지 않기 위해서다. 10절의 산출물 목록에
요약이 없는 이유가 이것이다.

### 보관의 절대 규칙

색인은 재생성할 때 통째로 갈아엎는다. 그러므로 `build_index`는 **교체하기
전에 기존 요약을 읽어 새 색인으로 옮긴다.** 이 이관을 빼면 색인을 다시 만들
때마다 요약이 사라진다.

**요약은 전사에서 다시 만들어낼 수 없는 유일한 자료다.** 전사·자막·챕터·
프레임은 모두 raw에서 재생성되지만, 호스트가 쓴 요약 문장은 재생성되지
않는다. 이 규칙을 지우는 변경은 데이터 손실이다.

### 형식

마크다운이고, **첫 줄이 지문 주석이다.**

```text
<!-- cueprecise-summary: {"chapters_fingerprint":"sha256:...","generation":"local-extractive","schema_version":1,"transcript_fingerprint":"sha256:...","video_id":"87DyyMV0kCY"} -->

# 영상 제목

## 한눈에 보기

...

## 핵심 내용

- 요점 [00:03:27]

## 챕터별 정리

### 1. 챕터 제목 [00:00:11]

- 항목

## 주요 용어

- **용어**: 뜻 [00:12:16]
```

- 주석은 `<!-- cueprecise-summary:` 로 시작하고 ` -->` 로 끝난다. JSON은 키 정렬,
  공백 없음.
- **지문 두 개가 요약의 신선도를 판정한다.** `transcript_fingerprint`가 현재
  전사와 다르거나 `chapters_fingerprint`가 현재 챕터와 다르면 그 요약은 낡은
  것이다. 이 줄을 없애면 전사를 새로 떠도 옛 요약이 새것인 척 나온다.
- `generation`은 `local-extractive`(코드가 전사에서 뽑음) 또는
  `host-llm`(호스트가 씀). `local-extractive`면 `needs_host_summary`가 참이고
  호스트가 `cueprecise_set_summary`로 한 번 개선할 수 있다.
- 모든 인용에 `[시:분:초]`를 붙인다. 근거 없는 문장을 쓰지 않는다.

### 상한

넘치면 자르는 것이 아니라 거절한다.

| 항목 | 상한 |
|---|---|
| 한눈에 보기 | 1600자 |
| 핵심 내용 | 12개, 각 600자 |
| 챕터별 항목 | 챕터당 3개, 각 600자 |
| 주요 용어 | 20개, 용어 100자 / 뜻 600자 |

### 호환

파일로 보관하던 시절의 `derived/summary.md`는 읽기만 지원한다. 새로 만들지
않는다.

## 15. 이름 — CuePrecise

2026-09-01 에 이름을 CuePrecise 로 바꿨고, 2026-09-03 에 옛 이름 호환 표면을
전부 걷어냈다. 옛 이름은 저장소 어디에도 남기지 않는다. 아래는 이름과 설치
표면에 대한 규칙이다.

### 고정된 것

- **이름은 하나다.** 실행 명령은 `cueprecise`, `cueprecise-mcp`. MCP 도구
  접두사는 `cueprecise_`. 설정 항목 이름은 `cueprecise`. 별칭은 두지 않는다.
- **요약 표식.** `summary.py` 의 `META_PREFIX` 는 `<!-- cueprecise-summary:` 다
  (14절). 사용자에게 보이지 않는 내부 표식이다. 바꾸면 이미 저장된 요약을
  읽지 못하므로, 바꿀 때는 기존 번들의 `summary.md` 와 색인
  `metadata.summary` 를 함께 고쳐야 한다.
- **데이터 폴더.** `~/.cueprecise/data`. 판정은
  `configuration.default_bundle_root()` 하나가 한다.

### Claude Desktop 설정

- 항목 이름은 `cueprecise` 다. `configuration.SERVER_KEY` 가 유일한 진실이다.
- 재설치는 이미 등록된 항목의 `--bundle-root` 와 환경변수를 물려받는다.
  키를 새로 주지 않아도 저장돼 있던 `GEMINI_API_KEY` 가 사라지면 안 된다.
- 같은 서버 항목이 둘 남으면 안 된다. 같은 서버가 두 번 뜬다.
- **우리가 만든 항목만 만진다.** `configuration.is_managed_server()` 가
  판정한다. 다른 MCP 서버 설정은 읽지도 지우지도 덮어쓰지도 않는다.
  이름만 같고 우리 것이 아닌 항목은 건드리지 않는다.
- 설정을 바꾸기 전에 항상 백업 파일을 만든다.

### 버전

- 버전이 박힌 네 곳 — `pyproject.toml`, `README.md`, `README.ko.md`,
  `installer/mcpb/manifest.json` — 은 항상 같아야 한다.
  `installer/release_version.py` 가 목록의 유일한 진실이고
  `tests/test_release_version.py` 가 검사한다. 릴리스 워크플로는 이 검사를
  통과해야 빌드를 시작한다.

## 16. 번역 자막과 뷰어

영어 강연을 한국어 자막으로 보게 한다. 전사는 기존 Gemini 경로를 쓰고,
번역은 호스트 에이전트가 MCP 도구로 한다. 서버는 Gemini 외 LLM 을 부르지 않는다.

### 보관

- `translations/<lang>.json` 은 derived 가 아니다. raw 에서 재생성할 수 없으므로
  `purge --scope derived` 가 지우지 않는다. `raw`·`all` 만 지운다.
- 번역은 문장 키(시작·끝·원문 해시)에 붙는다. 전사나 병합이 바뀌어도 키가 같은
  문장의 번역은 유지한다. 키를 잃은 번역은 지우지 않고 숨긴다.
- 전사가 바뀌면(`sentences_fingerprint` 불일치) 다음 `cueprecise_subtitle`이
  상태를 새 문장 목록에 맞춘다(재기준). 거절하지 않는다. 키를 잃은 줄과, 구성원이
  사라졌거나 더는 연속하지 않는 병합 묶음(머리+구성원)은 `orphaned_lines`로 옮긴다.
  새 전사에서 처음 보이는 의심·후보만 근거 목록 끝에 새 번호로 덧붙이고 기존
  S/C 번호는 바꾸지 않는다. 한 일은 `rebases`에 남긴다. 뷰어는 재기준 전에도
  무효가 된 병합 묶음을 내보내지 않는다.
- 쓰기는 파일 잠금 안에서 원자적으로 한다. 번들 잠금(`BundleBusy`)을 쓰지 않는다.

### 흐름

1. 교차 대조: Gemini 전사·유튜브 자막·슬라이드 OCR 이 어긋나는 곳을 의심 목록으로 만든다.
2. 용어 확정: 교정은 의심 목록의 근거 번호가 있을 때만 받는다.
3. 번역: 장면 단위 묶음. 줄 단위 텍스트로 주고받는다. 자막 넘김은 원문 숨 지점과 짝짓는다.
4. 기계 검사: 누락·한국어·숫자·용어·읽기 속도·넘김 짝.
5. 재검토: 검사에 걸린 문장만 앞뒤 문맥과 함께. 같은 문장이 두 번 걸리면 표시만 남기고 진행한다.

### 도구

- `cueprecise_subtitle`, `cueprecise_set_subtitle` 두 개만 둔다.
- 서버 상태를 요청 사이에 두지 않는다. 다음 묶음은 번역 파일에서 매번 계산한다.
- 자막의 유일한 산출 용도는 뷰어 재생이다. `cueprecise_subtitle`은 등록과
  같은 임베드 판정을 쓴다: `playable_in_embed: false`인 영상에서 자막 작업을
  **새로** 시작하면 기본으로 거절한다(`allow_blocked_embed`로 강행 가능).
  이미 시작한 작업(`translations/<lang>.json`이 이미 있음)은 이미 쓴 비용이므로
  막지 않고 `embed_notice`만 결과에 붙인다.

### 뷰어

- MCP 프로세스 안의 HTTP 서버가 `127.0.0.1` 에만 연다.
- `video_id` 는 `[A-Za-z0-9_-]{11}` 만 받는다. 번역·전사 읽기 외 파일은 내주지 않는다.
- 뷰어는 읽기만 한다. 번역이 없는 문장은 영어로 보인다.

## 17. coverage.json — 전사 누락 점검

Gemini 는 `status: completed` 로 답하면서 청크의 앞이나 끝을 빠뜨린다(2026-12-10 실측:
마지막 청크 끝 약 28초, 둘째 청크 앞 약 10초). `assemble` 이 청크를 이어 붙인 직후
`completeness.check` 가 Gemini 호출 없이 판정하고 `derived/coverage.json` 에 쓴다.

- `holes`: 이어 붙인 전사에서 단어가 없는 구간이 `GAP_SECS`(10초) 이상이고, 같은 시간대
  YouTube 자막에 말이 있는 곳(괄호 표시·♪·공백을 뺀 글자가 초당 1.5자 이상, 최소 15자).
  자막은 그 구간 안에서 시작한 큐만 센다. 먼저 시작해 무음 위로 늘어진 큐는 근거가 아니다.
  `start`, `end`, `secs`, `caption_chars`, `caption_text`(앞 80자). 자막이 없으면 판정하지
  않고 `captions: "none"` 으로 둔다. 단어는 시작 순으로 보고, 덮은 끝 시각은 최댓값을
  들고 간다(겹쳐 말하기, 시작보다 끝이 이른 단어 때문).
- `chunks`: 청크마다 `head_gap`/`tail_gap`(청크 경계와 첫·마지막 단어 사이), 그 빈 곳에
  자막상 말이 있었으면 `head_cut`/`tail_cut`(초), `missing_speaker_words`,
  `longest_missing_speaker_run`.
- `boundaries`: 인접 청크의 겹침 구간 `[다음 청크 시작, 앞 청크 끝]` 에서 양쪽 단어 수,
  단어열 일치도(`difflib`), 한쪽이 0이고 다른 쪽이 3단어 이상이면 `suspect`
  (`tail_cut`: 앞 청크 끝이 잘림, `head_cut`: 뒤 청크 앞이 잘림). 겹침이 메웠다면 실제
  구멍은 없으므로 경고하지 않는다. 겹침 길이를 정하는 근거로 기록만 한다.
- `warning`: 구멍이 있거나, 화자 라벨 없는 단어가 20개 이상 연속인 청크가 있으면 붙는다.
  `cueprecise_register`(assemble 을 돌린 경우)와 `cueprecise_status` 가 `coverage` 요약
  (`captions`, `holes`, `boundary_suspects`, `warning`)을 싣는다. 에이전트는 `warning` 을
  사용자에게 알리고, 그 시간대를 근거로 답할 때 밝힌다.
- 판정은 전사를 지우거나 고치지 않는다. 다시 전사할지는 사람이나 에이전트가 정한다.
