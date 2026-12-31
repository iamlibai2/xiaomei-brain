from __future__ import annotations

import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from xiaomei_brain.body.perception.stt import STT
from xiaomei_brain.cli.install import _is_cached
from xiaomei_brain.runtime_services import catalog


@pytest.fixture
def caches(tmp_path, monkeypatch):
    paths = (tmp_path / "master", tmp_path / "legacy", tmp_path / "hf")
    spec = replace(
        catalog.get_model_spec("stt", "sensevoice-small"),
        cache_candidates=tuple(map(str, paths)),
        expected_size_bytes=10,
    )
    monkeypatch.setattr(catalog, "MODEL_SPECS", (spec,))
    monkeypatch.setattr(STT, "_loaded", False)
    monkeypatch.setattr(STT, "_model", None)
    return paths


def _populate(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "model.pt").write_bytes(b"0123456789")
    for name in ("config.yaml", "configuration.json", "am.mvn", "chn_jpn_yue_eng_ko_spectok.bpe.model"):
        (path / name).write_bytes(b"data")


def test_sensevoice_model_load_is_single_flight(monkeypatch, caches) -> None:
    _populate(caches[0])
    _populate(caches[1])
    calls = 0
    calls_lock = threading.Lock()

    def fake_auto_model(**_kwargs):
        nonlocal calls
        assert _kwargs["model"] == _kwargs["model_path"] == str(caches[0])
        assert _kwargs["disable_update"] is True
        with calls_lock:
            calls += 1
        time.sleep(0.05)
        return object()

    monkeypatch.setitem(
        sys.modules,
        "funasr",
        SimpleNamespace(AutoModel=fake_auto_model),
    )
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def load() -> None:
        try:
            barrier.wait()
            STT()._ensure_model()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=load) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert calls == 1
    assert STT._loaded is True
    assert STT._model is not None


def test_sensevoice_cache_resolution(caches) -> None:
    current, old, hf = caches
    spec = catalog.get_model_spec("stt", "sensevoice-small")
    current.mkdir()
    (current / "model.pt").write_bytes(b"0123456789")
    assert not catalog.cached_model_path(spec)
    assert not _is_cached({"ms_id": spec.source})
    snapshot = hf / "snapshots" / "abc"
    _populate(snapshot)
    assert catalog.cached_model_path(spec) == str(snapshot)
    _populate(old)
    assert catalog.cached_model_path(spec) == str(old)
    assert _is_cached({"ms_id": spec.source})


def test_sensevoice_missing_model_never_downloads(caches, monkeypatch) -> None:
    def unexpected_load(**_kwargs):
        pytest.fail("Must not call FunASR without a usable local directory")

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=unexpected_load))
    with pytest.raises(FileNotFoundError, match="本机 AI 能力"):
        STT()._ensure_model()
    assert not STT._loaded
    _populate(caches[0])
    with pytest.raises(FileNotFoundError, match="本机 AI 能力"):
        STT(model=str(caches[1]))._ensure_model()
