"""Prepare versioned runtimes shared by all local Agents."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any


class CapabilityRuntimeInstaller:
    """Install declared runtimes without importing or executing package plugins."""

    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.root = self.base_dir / "runtime" / "capabilities"
        self._threads: dict[tuple[str, str], threading.Thread] = {}
        self._thread_lock = threading.Lock()

    def prepare_all(
        self,
        *,
        package_id: str,
        content_dir: Path,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        runtimes = list(manifest.get("runtimes") or [])
        if not runtimes:
            return self._aggregate([])
        statuses = [
            self._prepare_one(package_id=package_id, content_dir=content_dir, declaration=item)
            for item in runtimes
        ]
        return self._aggregate(statuses)

    def remove_package(self, package_id: str) -> dict[str, Any]:
        """Remove every runtime owned by one capability package.

        Runtime directories are shared by local Agents, so this is only called
        when the shared package itself is uninstalled. An active preparation is
        rejected instead of racing the installer and silently recreating files
        after the uninstall returns.
        """
        package_id = str(package_id).strip()
        runtime_root = (self.root / package_id).resolve()
        shared_root = self.root.resolve()
        if runtime_root.parent != shared_root:
            raise RuntimeError("能力运行组件路径无效")

        with self._thread_lock:
            preparing = any(
                key[0] == package_id and thread.is_alive()
                for key, thread in self._threads.items()
            )
        if preparing or self._has_active_install_lock(runtime_root):
            raise RuntimeError("运行组件仍在安装中，请安装结束后再卸载能力包")

        removed = runtime_root.exists()
        if removed:
            try:
                shutil.rmtree(runtime_root)
            except OSError as exc:
                raise RuntimeError(f"共享运行组件清理失败：{exc}") from exc
        return {"removed": removed, "path": str(runtime_root)}

    @staticmethod
    def _has_active_install_lock(runtime_root: Path) -> bool:
        if not runtime_root.is_dir():
            return False
        for lock_path in runtime_root.glob(".*.install.lock"):
            try:
                if time.time() - lock_path.stat().st_mtime <= 3600:
                    return True
                lock_path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return True
        return False

    def start_prepare_all(
        self,
        *,
        package_id: str,
        content_dir: Path,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        runtimes = list(manifest.get("runtimes") or [])
        if not runtimes:
            return self._aggregate([])
        current = self.status_all(package_id=package_id, manifest=manifest)
        if current["state"] == "ready":
            return current
        runtime_key = (package_id, ",".join(
            f"{item.get('id')}:{item.get('version')}" for item in runtimes
        ))
        with self._thread_lock:
            active = self._threads.get(runtime_key)
            if active is not None and active.is_alive():
                return current
        for declaration in runtimes:
            runtime = self._runtime_dir(package_id, declaration)
            if self._read_status(package_id, declaration)["state"] != "ready":
                self._write_status(
                    runtime,
                    declaration,
                    state="preparing",
                    phase="queued",
                    progress=5,
                )
        thread = threading.Thread(
            target=self._prepare_in_background,
            kwargs={
                "runtime_key": runtime_key,
                "package_id": package_id,
                "content_dir": content_dir,
                "manifest": manifest,
            },
            name=f"capability-runtime-{package_id}",
            daemon=True,
        )
        with self._thread_lock:
            self._threads[runtime_key] = thread
            thread.start()
        return self.status_all(package_id=package_id, manifest=manifest)

    def _prepare_in_background(
        self,
        *,
        runtime_key: tuple[str, str],
        package_id: str,
        content_dir: Path,
        manifest: dict[str, Any],
    ) -> None:
        try:
            self.prepare_all(package_id=package_id, content_dir=content_dir, manifest=manifest)
        finally:
            with self._thread_lock:
                self._threads.pop(runtime_key, None)

    def status_all(
        self,
        *,
        package_id: str,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        statuses = [
            self._read_status(package_id, item)
            for item in list(manifest.get("runtimes") or [])
        ]
        return self._aggregate(statuses)

    def _prepare_one(
        self,
        *,
        package_id: str,
        content_dir: Path,
        declaration: dict[str, Any],
    ) -> dict[str, Any]:
        runtime = self._runtime_dir(package_id, declaration)
        current = self._read_status(package_id, declaration)
        if current["state"] == "ready":
            return current
        lock_path = runtime.parent / f".{runtime.name}.install.lock"
        runtime.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _RuntimeFileLock(lock_path):
                current = self._read_status(package_id, declaration)
                if current["state"] == "ready":
                    return current
                self._write_status(runtime, declaration, state="preparing", phase="copying", progress=20)
                source = (content_dir / str(declaration["source"])).resolve()
                if source != content_dir.resolve() and content_dir.resolve() not in source.parents:
                    raise RuntimeError("运行组件源目录越出了能力包")
                if not source.is_dir():
                    raise RuntimeError(f"能力包缺少运行组件目录: {declaration['source']}")
                runtime.mkdir(parents=True, exist_ok=True)
                self._copy_source(source, runtime)
                self._write_status(runtime, declaration, state="preparing", phase="installing", progress=45)
                self._install_node(runtime)
                self._write_status(runtime, declaration, state="preparing", phase="verifying", progress=90)
                if not self._probe_matches(runtime, declaration):
                    raise RuntimeError("运行组件安装完成后校验失败")
                self._write_status(runtime, declaration, state="ready", phase="ready", progress=100)
        except Exception as exc:
            runtime.mkdir(parents=True, exist_ok=True)
            self._write_status(
                runtime,
                declaration,
                state="needs_setup",
                phase="failed",
                progress=0,
                error=str(exc),
            )
        return self._read_status(package_id, declaration)

    @staticmethod
    def _copy_source(source: Path, runtime: Path) -> None:
        for source_path in source.rglob("*"):
            if not source_path.is_file():
                continue
            relative = source_path.relative_to(source)
            if relative.parts and relative.parts[0] == "node_modules":
                continue
            target = runtime / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or source_path.read_bytes() != target.read_bytes():
                shutil.copy2(source_path, target)

    @staticmethod
    def _install_node(runtime: Path) -> None:
        npm = shutil.which("npm") or shutil.which("npm.cmd")
        if not npm:
            raise RuntimeError("未找到 npm；请先安装或修复小美附带的 Node.js 运行环境")
        command = [npm, "ci" if (runtime / "package-lock.json").is_file() else "install"]
        command.extend(["--omit=dev", "--no-audit", "--no-fund"])
        completed = subprocess.run(
            command,
            cwd=runtime,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "npm 安装失败").strip()
            raise RuntimeError(detail[-2000:])

    def _read_status(self, package_id: str, declaration: dict[str, Any]) -> dict[str, Any]:
        runtime = self._runtime_dir(package_id, declaration)
        path = runtime / ".xiaomei-runtime.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        state = str(raw.get("state") or "not_prepared")
        if state != "ready" and self._probe_matches(runtime, declaration):
            state = "ready"
            raw.update({"phase": "ready", "progress": 100, "error": ""})
        if state == "ready" and not self._probe_matches(runtime, declaration):
            state = "needs_setup"
            raw["error"] = "运行组件文件不完整，请继续安装"
        return {
            "id": str(declaration.get("id") or ""),
            "kind": str(declaration.get("kind") or ""),
            "version": str(declaration.get("version") or ""),
            "state": state,
            "phase": str(raw.get("phase") or ""),
            "progress": int(raw.get("progress") or 0),
            "error": str(raw.get("error") or ""),
            "path": str(runtime),
        }

    def _runtime_dir(self, package_id: str, declaration: dict[str, Any]) -> Path:
        runtime_id = str(declaration.get("id") or "runtime")
        version = str(declaration.get("version") or "unknown")
        return self.root / package_id / f"{runtime_id}-{version}"

    @staticmethod
    def _probe_matches(runtime: Path, declaration: dict[str, Any]) -> bool:
        probe = runtime / str(declaration.get("probe") or "")
        if not probe.is_file():
            return False
        if probe.suffix.lower() != ".json":
            return True
        try:
            raw = json.loads(probe.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return str(raw.get("version") or "") == str(declaration.get("version") or "")

    @staticmethod
    def _write_status(
        runtime: Path,
        declaration: dict[str, Any],
        *,
        state: str,
        phase: str,
        progress: int,
        error: str = "",
    ) -> None:
        payload = {
            "id": declaration.get("id"),
            "kind": declaration.get("kind"),
            "version": declaration.get("version"),
            "state": state,
            "phase": phase,
            "progress": progress,
            "error": error,
            "updated_at": time.time(),
        }
        runtime.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=".runtime.", suffix=".json", dir=runtime)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, runtime / ".xiaomei-runtime.json")
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _aggregate(statuses: list[dict[str, Any]]) -> dict[str, Any]:
        if not statuses:
            return {"state": "ready", "phase": "ready", "progress": 100, "error": "", "items": []}
        states = {item["state"] for item in statuses}
        if "preparing" in states:
            state = "preparing"
        elif states == {"ready"}:
            state = "ready"
        else:
            state = "needs_setup"
        errors = [item["error"] for item in statuses if item.get("error")]
        return {
            "state": state,
            "phase": next((item["phase"] for item in statuses if item["state"] != "ready"), "ready"),
            "progress": round(sum(item["progress"] for item in statuses) / len(statuses)),
            "error": errors[0] if errors else "",
            "items": statuses,
        }


class _RuntimeFileLock:
    def __init__(self, path: Path, *, timeout: float = 1860.0) -> None:
        self.path = path
        self.timeout = timeout
        self.owned = False

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(handle)
                self.owned = True
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 3600:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise RuntimeError("运行组件正在由另一个 Agent 准备，请稍后重试")
                time.sleep(0.2)

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if self.owned:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
