from __future__ import annotations

import json

from xiaomei_brain.capability_packages.runtime import CapabilityRuntimeInstaller


def _manifest() -> dict:
    return {
        "runtimes": [{
            "id": "remotion",
            "kind": "node",
            "version": "4.0.514",
            "source": "resources/remotion-renderer",
            "probe": "node_modules/remotion/package.json",
        }],
    }


def test_node_runtime_is_prepared_once_and_shared(tmp_path, monkeypatch):
    content = tmp_path / "package/content/resources/remotion-renderer"
    content.mkdir(parents=True)
    (content / "package.json").write_text('{"name":"runtime"}', encoding="utf-8")
    calls: list[str] = []

    def fake_install(runtime):
        calls.append(str(runtime))
        probe = runtime / "node_modules/remotion/package.json"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text('{"version":"4.0.514"}', encoding="utf-8")

    monkeypatch.setattr(CapabilityRuntimeInstaller, "_install_node", staticmethod(fake_install))
    installer = CapabilityRuntimeInstaller(tmp_path / "host")

    first = installer.prepare_all(
        package_id="xiaomei.video-production",
        content_dir=tmp_path / "package/content",
        manifest=_manifest(),
    )
    second = installer.prepare_all(
        package_id="xiaomei.video-production",
        content_dir=tmp_path / "package/content",
        manifest=_manifest(),
    )

    expected = (
        tmp_path / "host/runtime/capabilities/xiaomei.video-production/remotion-4.0.514"
    ).resolve()
    assert first["state"] == "ready"
    assert second["state"] == "ready"
    assert calls == [str(expected)]
    assert json.loads((expected / ".xiaomei-runtime.json").read_text(encoding="utf-8"))["state"] == "ready"


def test_failed_runtime_can_be_prepared_again(tmp_path, monkeypatch):
    content = tmp_path / "package/content/resources/remotion-renderer"
    content.mkdir(parents=True)
    (content / "package.json").write_text('{"name":"runtime"}', encoding="utf-8")
    attempts = 0

    def install(runtime):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("network unavailable")
        probe = runtime / "node_modules/remotion/package.json"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text('{"version":"4.0.514"}', encoding="utf-8")

    monkeypatch.setattr(CapabilityRuntimeInstaller, "_install_node", staticmethod(install))
    installer = CapabilityRuntimeInstaller(tmp_path / "host")

    failed = installer.prepare_all(
        package_id="xiaomei.video-production",
        content_dir=tmp_path / "package/content",
        manifest=_manifest(),
    )
    recovered = installer.prepare_all(
        package_id="xiaomei.video-production",
        content_dir=tmp_path / "package/content",
        manifest=_manifest(),
    )

    assert failed["state"] == "needs_setup"
    assert "network unavailable" in failed["error"]
    assert recovered["state"] == "ready"
    assert attempts == 2
