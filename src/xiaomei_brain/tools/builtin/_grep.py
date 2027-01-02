"""Workspace grep: bounded traversal and a cancellable ripgrep or Python matcher."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterator

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SEARCH_FILES = 10_000
TIMEOUT_SECONDS = 30.0
_SKIP_DIRS = {
    ".venv", "venv", "node_modules", "site-packages", ".git", "__pycache__",
    ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox",
}


def _rg_executable() -> str | None:
    name = "rg.exe" if os.name == "nt" else "rg"
    bundled = Path(sys.executable).parent.parent / "ripgrep" / name
    if bundled.is_file():
        return str(bundled)
    # Only trust absolute PATH entries, never an rg placed in the search directory.
    for entry in os.get_exec_path():
        if os.path.isabs(entry):
            candidate = os.path.join(entry, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _files(root: Path, patterns: list[str], protected: tuple[Path, ...], check: Callable[[], None]) -> Iterator[Path]:
    if root.is_file():
        if root.stat().st_size <= MAX_FILE_BYTES:
            yield root
        return

    # Only an explicitly named directory opts back into dependency trees.
    globs = [Path(p).parts for p in patterns]
    globs = [("**", *parts) if len(parts) == 1 else parts for parts in globs]
    blocked = {p for p in protected if p.is_relative_to(root)}
    stack = [(root, set(globs))]
    while stack:
        directory, active = stack.pop()
        check()
        with os.scandir(directory) as entries:
            for entry in entries:
                check()
                path = directory / entry.name
                if path in blocked or entry.is_symlink():
                    continue
                info = entry.stat(follow_symlinks=False)
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    children = set()
                    for parts in active:
                        if parts[0] == "**" and entry.name.casefold() not in _SKIP_DIRS:
                            children.add(parts)
                        rest = parts[1:] if parts[0] == "**" else parts
                        if (len(rest) > 1 and fnmatch.fnmatch(entry.name, rest[0])
                                and (entry.name.casefold() not in _SKIP_DIRS
                                     or entry.name.casefold() == rest[0].casefold())):
                            children.add(rest[1:])
                    if children:
                        stack.append((path, children))
                elif stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE_BYTES:
                    if any(parts[:-1] in ((), ("**",)) and fnmatch.fnmatch(entry.name, parts[-1])
                           for parts in active):
                        yield path


def _batches(paths: Iterator[Path]) -> Iterator[list[Path]]:
    # Bound both Windows command-line length and the volume of matching lines.
    batch = []
    size = 0
    for path in paths:
        length = len(str(path).encode("utf-16-le")) // 2 + 3
        if batch and (size + length > 22000 or len(batch) >= 128):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += length
    if batch:
        yield batch


def _run(args: list[str], check: Callable[[], None], data: bytes | None = None):
    check()
    with subprocess.Popen(
        args, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        try:
            while True:
                check()
                try:
                    output, errors = proc.communicate(data, timeout=0.1)
                    check()
                    return proc.returncode, output, errors
                except subprocess.TimeoutExpired:
                    data = None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def is_binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    sample = data[:4096]
    controls = sum(byte < 9 or 13 < byte < 32 for byte in sample)
    return controls > len(sample) * 0.1


def _python_worker() -> None:
    """Isolated so even one pathological Python regex can be interrupted."""
    pattern, ignore_case, paths, max_lines = json.load(sys.stdin.buffer)
    regex = re.compile(pattern, re.I if ignore_case else 0)
    for path in paths:
        raw = Path(path).read_bytes()
        if is_binary(raw):
            continue
        count = 0
        prefix = os.fsencode(path) + b"\0"
        for number, line in enumerate(raw.decode("utf-8-sig", "replace").splitlines(), 1):
            if regex.search(line):
                count += 1
                if max_lines:
                    sys.stdout.buffer.write(prefix + f"{number}:\n".encode())
                    if count >= max_lines:
                        break
        if count and not max_lines:
            sys.stdout.buffer.write(prefix + f"{count}\n".encode())


def _parse(output: bytes, with_lines: bool) -> Iterator[tuple[Path, int]]:
    # --null delimits the filename even if it contains a colon or newline.
    offset = 0
    while offset < len(output):
        end = output.index(b"\0", offset)
        newline = output.index(b"\n", end)
        number = output[end + 1:newline]
        if with_lines:
            number = number.partition(b":")[0]
        yield Path(os.fsdecode(output[offset:end])), int(number)
        offset = newline + 1


def search(
    root: Path, patterns: list[str], pattern: str, ignore_case: bool, mode: str,
    limit: int, context: int, *, protected: tuple[Path, ...], display: Callable[[Path], str],
    cancel: Callable[[], bool] | None,
) -> dict:
    deadline = time.monotonic() + TIMEOUT_SECONDS

    def check():
        if cancel and cancel():
            raise InterruptedError("grep cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"grep timed out after {TIMEOUT_SECONDS:g}s; narrow path or glob")

    check()
    rg = _rg_executable()
    counts: dict[Path, int] = {}
    matches = []
    seen = 0
    truncated = False
    with_lines = mode == "content"
    for batch in _batches(_files(root, patterns, protected, check)):
        if seen + len(batch) > MAX_SEARCH_FILES:
            batch = batch[:MAX_SEARCH_FILES - seen]
            truncated = True
        if not batch:
            break
        seen += len(batch)
        max_lines = limit + 1 - len(matches) if with_lines else 0
        paths = [str(p) for p in batch]
        if rg:
            args = [rg, "--no-config", "--no-ignore", "--no-follow", "--color=never",
                    "--null", "--with-filename", "--no-heading", "--crlf"]
            if ignore_case:
                args.append("--ignore-case")
            if with_lines:
                # Only request positions. Re-read lines of the selected hits for context.
                args.extend(["--line-number", "--max-columns=1", f"--max-count={max_lines}"])
            else:
                args.append("--count")
            try:
                code, output, _ = _run([*args, "-e", pattern, "--", *paths], check)
            except (TimeoutError, InterruptedError):
                raise
            except (OSError, ValueError):
                rg = None
            else:
                if code not in (0, 1):  # e.g. lookaround or backreferences
                    rg = None
        if not rg:
            data = json.dumps([pattern, ignore_case, paths, max_lines]).encode()
            code, output, errors = _run([sys.executable, "-I", "-S", __file__], check, data)
            if code:
                return {"error": "Error: grep failed: " + errors.decode("utf-8", "replace")[-320:]}

        last_path = None
        binary = False
        for path, number in _parse(output, with_lines):
            check()
            if path != last_path:
                # rg searches explicitly named binary files too. Check hits only.
                raw = path.read_bytes() if rg or with_lines else b""
                binary = bool(rg) and is_binary(raw)
                last_path = path
                if with_lines and not binary:
                    lines = raw.decode("utf-8-sig", "replace").splitlines()
                    label = display(path)
            if binary:
                continue
            if not with_lines:
                counts[path] = number
                continue
            if len(matches) >= limit:
                truncated = True
                break
            if number > len(lines):
                return {"error": "Error: file changed during grep"}
            counts[path] = counts.get(path, 0) + 1
            matches.append({
                "path": label, "line": number, "content": lines[number - 1],
                "before": lines[max(0, number - 1 - context):number - 1],
                "after": lines[number:number + context],
            })
        if truncated or (mode == "files_with_matches" and len(counts) > limit):
            break

    result = {
        "matched_files": len(counts), "total_matches": sum(counts.values()),
        "truncated": truncated or (not with_lines and len(counts) > limit),
    }
    if with_lines:
        result["matches"] = matches
    else:
        selected = {}
        for path, count in list(counts.items())[:limit]:
            check()
            selected[display(path)] = count
        if mode == "files_with_matches":
            result["files"] = list(selected)
        else:
            result["counts"] = selected
    return result


if __name__ == "__main__":
    _python_worker()
