"""백그라운드 등록 중 자식 프로세스가 MCP 서버의 stdin 을 물려받지 않는지 본다.

Windows 에서는 메인 스레드가 stdin 파이프를 읽고 있는 동안 그 파이프를 물려받은
자식(yt-dlp, ffmpeg)이 시작 단계에서 멈춘다 (2026-12-23 실측: 다운로드가 끝나지 않음).
파이프라인이 띄우는 프로세스는 모두 stdin=subprocess.DEVNULL 을 넘겨야 한다.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

SRC = Path(__file__).parents[1] / "src"
PIPELINE_MODULES = ("audio", "chapters", "fetch_youtube", "pipeline",
                    "transcript_coverage", "visual")


class ChildStdinTests(unittest.TestCase):
    def test_every_pipeline_child_gets_an_empty_stdin(self) -> None:
        missing = []
        for name in PIPELINE_MODULES:
            tree = ast.parse((SRC / f"{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"run", "Popen", "check_output", "call"}
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "subprocess"
                        and not any(k.arg in {"stdin", "input"} for k in node.keywords)):
                    missing.append(f"{name}.py:{node.lineno}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
