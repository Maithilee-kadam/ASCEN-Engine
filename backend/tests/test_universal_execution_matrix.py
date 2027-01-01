"""Data-driven regression matrix for universal code generation guidance,
execution result interpretation, CLI arguments, file I/O, service detection,
narrative sync on rerun, and real-Docker execution across all available runtimes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.agent.coding_classifier import classify_coding_request
from app.api.code_execution import _attach_or_update_message_artifact
from app.database.models import Conversation, Message, User
from app.sandbox.code_execution_service import CodeExecutionService, format_execution_summary
from app.sandbox.docker_runner import docker_runner
from app.sandbox.execution_interpreter import (
    classify_program_kind,
    interpret_execution_result,
)


def _run(coro):
    return asyncio.run(coro)


def _local_images() -> set[str]:
    avail = docker_runner.detect_availability()
    if not avail.get("available"):
        pytest.skip(f"Docker unavailable: {avail.get('reason')}")
    return docker_runner.list_local_images() or set()


def _mk_user_and_conv(db_session, email: str = "matrix_exec@example.com"):
    u = User(email=email, full_name="Matrix Tester", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    c = Conversation(user_id=u.id, title="Matrix Chat")
    db_session.add(c)
    db_session.commit()
    return u, c


# ---------------------------------------------------------------------------
# 1. Universal Code Generation Classifier Matrix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prompt,expected_lang,expect_snippet_rule", [
    ("Write a Python program to check prime numbers", "python", False),
    ("Write only the function in JavaScript to reverse a string without main boilerplate", "javascript", True),
    ("Create a Dart script for binary search", "dart", False),
    ("Write an R script to compute mean and median", "r", False),
    ("Write a Bash shell script to count lines in a file", "bash", False),
    ("Just a helper function in C++ to compute gcd", "cpp", True),
    ("Implement quicksort algorithm in Go", "go", False),
])
def test_classifier_language_and_snippet_vs_program_guidance(prompt, expected_lang, expect_snippet_rule):
    intent = classify_coding_request(prompt)
    assert expected_lang in intent.languages, f"{prompt} -> {intent.languages}"
    if expect_snippet_rule:
        assert "do NOT add unnecessary main()/input()/print()" in intent.prompt_hint
    else:
        assert "runnable end-to-end" in intent.prompt_hint


# ---------------------------------------------------------------------------
# 2. Execution Result Interpretation Unit Matrix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", [
    # (name, kwargs, expected_outcome_kind, expected_tone)
    ("output_produced", dict(status="passed", stdout="42\n", stderr="", files={"main.py": "print(42)"}), "output_produced", "success"),
    ("function_only_no_output", dict(status="passed", stdout="", stderr="", files={"main.py": "def add(a, b):\n    return a + b\n"}), "snippet_not_standalone", "info"),
    ("missing_output_warning", dict(status="passed", stdout="", stderr="", files={"main.py": "if False:\n    print('hi')\n"}), "warning_missing_output", "warning"),
    ("cli_args_missing_warning", dict(status="passed", stdout="", stderr="", cli_args=[], files={"main.py": "import sys\nif len(sys.argv) > 1:\n    print(sys.argv[1])\n"}), "warning_missing_output", "warning"),
    ("expected_mismatch", dict(status="passed", stdout="99\n", stderr="", expected_output="42", files={"main.py": "print(99)"}), "expected_mismatch", "warning"),
    ("output_truncated", dict(status="passed", stdout="A" * 100, stderr="", stdout_truncated=True, files={"main.py": "print('A'*99999)"}), "output_truncated", "warning"),
    ("files_created", dict(status="passed", stdout="", stderr="", output_files=[{"name": "out.txt", "size_bytes": 5, "is_text": True, "preview": "hello", "preview_truncated": False}], files={"main.py": "open('out.txt','w').write('hello')"}), "files_created", "success"),
    ("input_failure", dict(status="failed", stdout="", stderr="EOFError: EOF when reading a line", needs_stdin=True, stdin_data="", exit_code=1, files={"main.py": "x = input()"}), "input_failure", "warning"),
    ("compile_error", dict(status="compile_error", compile_status="failed", stdout="", stderr="", compile_stderr="error: bad type", exit_code=1, files={"main.c": "int main(){}"}), "compile_error", "error"),
    ("runtime_error", dict(status="failed", stdout="", stderr="ZeroDivisionError", exit_code=1, files={"main.py": "1/0"}), "runtime_error", "error"),
    ("timeout", dict(status="timeout", stdout="", stderr="", timed_out=True, files={"main.py": "while True: pass"}), "timeout", "warning"),
    ("service_detected", dict(status="service_detected", stdout="", stderr="", files={"server.js": "const http=require('http'); http.createServer(()=>{}).listen(3000);"}), "service_detected", "info"),
    ("blocked_runtime", dict(status="blocked", stdout="", stderr="", error_message="Missing image", files={"Main.kt": "fun main(){}"}), "blocked", "warning"),
])
def test_execution_interpretation_matrix(case):
    name, overrides, expected_kind, expected_tone = case
    kwargs: dict[str, Any] = dict(
        language_id="python",
        language_label="Python",
        status="passed",
        compile_status="not_applicable",
        stdout="",
        stderr="",
        compile_stderr="",
        exit_code=0,
        duration_ms=100,
        stdout_truncated=False,
        stderr_truncated=False,
        timed_out=False,
        needs_stdin=False,
        stdin_data=None,
        cli_args=[],
        expected_output=None,
        files={},
        output_files=[],
    )
    kwargs.update(overrides)
    out = interpret_execution_result(**kwargs)
    assert out["outcome_kind"] == expected_kind, f"{name}: got {out}"
    assert out["tone"] == expected_tone, f"{name}: got {out}"


def test_rerun_synchronizes_message_narrative_content(db_session):
    u, conv = _mk_user_and_conv(db_session, "narr@example.com")
    old_art = {"type": "code_execution", "execution_id": "e1", "status": "passed", "interpretation_summary": "OLD RUN 2209 ms"}
    new_art = {"type": "code_execution", "execution_id": "e2", "status": "passed", "interpretation_summary": "NEW RUN 677 ms"}
    msg = Message(conversation_id=conv.id, role="assistant", content="OLD RUN 2209 ms", artifacts=[old_art], status="completed")
    db_session.add(msg)
    db_session.commit()

    updated = _attach_or_update_message_artifact(
        db_session, user_id=u.id, message_id=msg.id, artifact=new_art, replace_execution_id="e1"
    )
    db_session.refresh(msg)
    assert updated == "NEW RUN 677 ms"
    assert msg.content == "NEW RUN 677 ms"
    assert msg.artifacts[0]["execution_id"] == "e2"


# ---------------------------------------------------------------------------
# 3. Data-Driven Real Docker Matrix (all available scenarios)
# ---------------------------------------------------------------------------

MATRIX_CASES = [
    # Algorithms / DSA / Math / Strings / Arrays / OOP
    ("py_binary_search", "python", "python:3.12-slim",
     "def bsearch(arr, t):\n    lo, hi = 0, len(arr) - 1\n    while lo <= hi:\n        m = (lo + hi) // 2\n        if arr[m] == t: return m\n        if arr[m] < t: lo = m + 1\n        else: hi = m - 1\n    return -1\nprint(bsearch([1,3,5,7,9,11], 7))\n",
     {}, "output_produced", "3"),
    ("py_oop", "python", "python:3.12-slim",
     "class Animal:\n    def speak(self): return '...'\nclass Dog(Animal):\n    def speak(self): return 'woof'\nprint(Dog().speak())\n",
     {}, "output_produced", "woof"),
    ("py_function_only", "python", "python:3.12-slim",
     "def square(n):\n    return n * n\n",
     {}, "snippet_not_standalone", ""),
    ("py_missing_output", "python", "python:3.12-slim",
     "flag = False\nif flag:\n    print('never')\n",
     {}, "warning_missing_output", ""),
    ("py_expected_mismatch", "python", "python:3.12-slim",
     "print(10)\n",
     {"expected_output": "42"}, "expected_mismatch", "10"),
    ("py_cli_args", "python", "python:3.12-slim",
     "import sys\nprint('ARGS:' + ','.join(sys.argv[1:]))\n",
     {"cli_args": ["alpha", "42"]}, "output_produced", "ARGS:alpha,42"),
    ("py_file_io", "python", "python:3.12-slim",
     "with open('report.txt', 'w') as f:\n    f.write('FILE_IO_OK')\n",
     {}, "files_created", ""),
    ("py_service_detected", "python", "python:3.12-slim",
     "from http.server import HTTPServer, BaseHTTPRequestHandler\nHTTPServer(('0.0.0.0', 8080), BaseHTTPRequestHandler).serve_forever()\n",
     {}, "service_detected", ""),
    ("js_array_ops", "javascript", "node:20-alpine",
     "const res = [1,2,3,4].map(x => x * x).reduce((a, b) => a + b, 0);\nconsole.log('SUM_SQ=' + res);\n",
     {}, "output_produced", "SUM_SQ=30"),
    ("js_cli_args", "javascript", "node:20-alpine",
     "console.log('JS_ARGS:' + process.argv.slice(2).join('|'));\n",
     {"cli_args": ["foo", "bar"]}, "output_produced", "JS_ARGS:foo|bar"),
    ("js_file_io", "javascript", "node:20-alpine",
     "const fs = require('fs');\nfs.writeFileSync('note.json', JSON.stringify({ok: true}));\n",
     {}, "files_created", ""),
    ("js_service_detected", "javascript", "node:20-alpine",
     "const http = require('http');\nhttp.createServer((q,r)=>r.end('hi')).listen(3000);\n",
     {}, "service_detected", ""),
    ("java_oop", "java", "maven:3.9-eclipse-temurin-17",
     "class Shape { String name() { return \"circle\"; } }\npublic class Main { public static void main(String[] a) { System.out.println(new Shape().name()); } }\n",
     {}, "output_produced", "circle"),
    ("java_cli_args", "java", "maven:3.9-eclipse-temurin-17",
     "public class Main { public static void main(String[] args) { System.out.println(\"JARG:\" + String.join(\",\", args)); } }\n",
     {"cli_args": ["one", "two"]}, "output_produced", "JARG:one,two"),
    ("c_math_and_file", "c", "gcc:14",
     "#include <stdio.h>\nint main(){ FILE *f=fopen(\"c_out.txt\",\"w\"); fprintf(f,\"C_FILE_OK\"); fclose(f); return 0; }\n",
     {}, "files_created", ""),
    ("cpp_vector_sort", "cpp", "gcc:14",
     "#include <iostream>\n#include <vector>\n#include <algorithm>\nint main(){ std::vector<int> v={5,1,4,2}; std::sort(v.begin(), v.end()); for(int x:v) std::cout<<x<<\" \"; }\n",
     {}, "output_produced", "1 2 4 5"),
    ("sql_ddl_only_no_output", "sql", "python:3.12-slim",
     "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);\nINSERT INTO items (name) VALUES ('a');\n",
     {}, "output_produced", "INSERT OK"),
    ("sql_select_table", "sql", "python:3.12-slim",
     "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);\nINSERT INTO items (name) VALUES ('alpha');\nSELECT id, name FROM items;\n",
     {}, "output_produced", "alpha"),
    ("go_service_detected", "go", "golang:1.22-alpine",
     "package main\nimport \"net/http\"\nfunc main(){ http.ListenAndServe(\":8080\", nil) }\n",
     {}, "service_detected", ""),
    ("kotlin_blocked_honest", "kotlin", "zenika/kotlin:1.9-jdk17",
     "fun main() { println(\"hi\") }\n",
     {}, "blocked", ""),
]


@pytest.mark.parametrize("name,lang,img,code,opts,expected_outcome,expected_sub", MATRIX_CASES)
def test_real_docker_universal_matrix(db_session, tmp_path: Path, monkeypatch, name, lang, img, code, opts, expected_outcome, expected_sub):
    local = _local_images()
    if expected_outcome != "blocked" and img not in local:
        pytest.skip(f"Image '{img}' not present locally")

    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    u, conv = _mk_user_and_conv(db_session, f"{name}@example.com")
    svc = CodeExecutionService()

    res = _run(svc.execute(
        db_session,
        user_id=u.id,
        language=lang,
        code=code,
        conversation_id=conv.id,
        defer_if_stdin_required=False,
        **opts,
    ))
    assert res["outcome_kind"] == expected_outcome, f"{name}: {res}"
    if expected_sub:
        assert expected_sub in (res["stdout"] or ""), f"{name}: stdout={res['stdout']!r}"
    if expected_outcome == "files_created":
        assert len(res["output_files"]) >= 1, f"{name}: expected output_files in {res}"
        assert any(f["preview"] for f in res["output_files"])
    if expected_outcome == "service_detected":
        assert res["service_info"] and res["service_info"]["preview_supported"] is True
    # Summary helper stays aligned with structured interpretation
    assert format_execution_summary(res) == res["interpretation_summary"]


@pytest.mark.parametrize("lang,code,expected_snippet", [
    # Python
    ("python", "def helper(x):\n    return x * 2\n", True),
    ("python", "def helper(x):\n    print(x)\n", True),  # print inside body only!
    ("python", "class Box:\n    def __init__(self, v): self.v = v\n", True),
    ("python", "def helper(x):\n    return x * 2\nprint(helper(5))\n", False),
    ("python", "with open('out.txt', 'w') as f:\n    f.write('ok')\n", False),
    # Java
    ("java", "class Helper { int add(int a, int b) { return a + b; } }", True),
    ("java", "public class Util { static boolean check(int x) { System.out.println(x); return x > 0; } }", True),
    ("java", "public class Main { public static void main(String[] args) { System.out.println(1); } }", False),
    # C / C++
    ("c", "int square(int n) { return n * n; }", True),
    ("c", "#include <stdio.h>\nint main() { printf(\"hi\"); return 0; }", False),
    ("cpp", "class Point { public: int x, y; };", True),
    ("cpp", "int solve(int n) { return n + 1; }", True),
    ("cpp", "#include <iostream>\nint main() { std::cout << 1; return 0; }", False),
    # JavaScript / TypeScript
    ("javascript", "function add(a, b) {\n  return a + b;\n}\n", True),
    ("javascript", "const show = (x) => {\n  console.log(x);\n};\n", True),  # log inside body only!
    ("javascript", "class User {\n  constructor(name) { this.name = name; }\n}\n", True),
    ("javascript", "function add(a, b) { return a + b; }\nconsole.log(add(2, 3));\n", False),
    ("javascript", "const fs = require('fs');\nfs.writeFileSync('a.txt', 'ok');\n", False),
    ("typescript", "export function double(n: number): number {\n  return n * 2;\n}\n", True),
    ("typescript", "const x: number = 4;\nconsole.log(x * 2);\n", False),
    # Other ecosystems
    ("go", "package util\nfunc Add(a, b int) int { return a + b }", True),
    ("go", "package main\nimport \"fmt\"\nfunc main() { fmt.Println(1) }", False),
    ("rust", "pub fn sq(n: i32) -> i32 { n * n }", True),
    ("rust", "fn main() { println!(\"ok\"); }", False),
    ("php", "<?php\nfunction greet($n) { return 'hi ' . $n; }\n", True),
    ("php", "<?php\necho 'hello';\n", False),
    ("ruby", "def add(a, b)\n  a + b\nend\n", True),
    ("ruby", "def add(a, b)\n  a + b\nend\nputs add(1, 2)\n", False),
    ("csharp", "public class MathUtil { public int Add(int a, int b) => a + b; }", True),
    ("csharp", "public class Program { public static void Main() { Console.WriteLine(1); } }", False),
    ("csharp", "Console.WriteLine(42);", False),
    ("dart", "int add(int a, int b) => a + b;", True),
    ("dart", "void main() { print(42); }", False),
    ("bash", "greet() {\n  echo \"hi\"\n}\n", True),
    ("bash", "echo \"hello\"\n", False),
    ("r", "add <- function(a, b) {\n  a + b\n}\n", True),
    ("r", "cat(42, '\\n')\n", False),
    ("sql", "CREATE TABLE t (id INT);", False),
])
def test_universal_snippet_classification_across_languages(lang, code, expected_snippet):
    from app.sandbox.execution_interpreter import is_non_runnable_snippet
    assert is_non_runnable_snippet(lang, {"src": code}) is expected_snippet, f"{lang}: {code!r}"

