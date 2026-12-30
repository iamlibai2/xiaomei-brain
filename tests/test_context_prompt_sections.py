from __future__ import annotations

from types import SimpleNamespace

from xiaomei_brain.consciousness.workspace import inject_consciousness_v3 as module
from xiaomei_brain.agent import render_execution_context as execution_module


def test_disabled_prompt_section_is_not_rendered(monkeypatch):
    monkeypatch.setattr(module, "_render_header", lambda _si: ["HEADER"])
    monkeypatch.setattr(module, "_render_being", lambda _si: ["BEING"])
    monkeypatch.setattr(module, "_render_cornerstone", lambda _si: ["CORNERSTONE"])
    monkeypatch.setattr(module, "_render_essence", lambda _si: ["ESSENCE"])
    monkeypatch.setattr(module, "_render_body", lambda _si: ["BODY"])
    monkeypatch.setattr(module, "_render_observed", lambda _si: ["OBSERVED"])
    monkeypatch.setattr(module, "_render_dag_summaries", lambda _si: ["DAG"])
    si = SimpleNamespace(
        _context_config=SimpleNamespace(prompt_sections={"body": False}),
    )

    rendered = module._assemble_flow(si)

    assert "HEADER" in rendered
    assert "BEING" in rendered
    assert "BODY" not in rendered
    assert "OBSERVED" in rendered


def test_prompt_sections_default_to_enabled(monkeypatch):
    monkeypatch.setattr(module, "_render_header", lambda _si: ["HEADER"])
    monkeypatch.setattr(module, "_render_being", lambda _si: ["BEING"])
    monkeypatch.setattr(module, "_render_cornerstone", lambda _si: ["CORNERSTONE"])
    monkeypatch.setattr(module, "_render_essence", lambda _si: ["ESSENCE"])
    monkeypatch.setattr(module, "_render_body", lambda _si: ["BODY"])
    monkeypatch.setattr(module, "_render_observed", lambda _si: ["OBSERVED"])
    monkeypatch.setattr(module, "_render_dag_summaries", lambda _si: ["DAG"])

    rendered = module._assemble_flow(SimpleNamespace())

    assert "BODY" in rendered


def test_execution_prompt_sections_use_same_policy():
    agent = SimpleNamespace(
        _living_cfg=SimpleNamespace(
            context=SimpleNamespace(
                prompt_sections={"project": False, "assignment": True},
            ),
        ),
    )
    rendered: list[str] = []

    execution_module._append_section(agent, rendered, "project", "PROJECT")
    execution_module._append_section(agent, rendered, "assignment", "ASSIGNMENT")

    assert rendered == ["ASSIGNMENT"]


def test_work_review_is_in_system_context_without_a_user_reminder():
    from xiaomei_brain.llm.prompt_analysis import analyze_prompt_trace

    agent = SimpleNamespace()
    request = "把这批货的结算单发给我。"
    rendered = execution_module.render_execution_context(agent, request)
    messages = execution_module.append_system_context(
        [{"role": "user", "content": request}], rendered,
    )

    assert messages[0]["role"] == "system"
    assert messages[0]["content"].count("<工作复核>") == 1
    assert "交付前应独立复核" in messages[0]["content"]
    assert messages[1:] == [{"role": "user", "content": request}]
    sections = analyze_prompt_trace({"request": {"messages": messages}})["sections"]
    assert any(s["key"] == "工作复核" and s["symbol"] == "render_execution_context" for s in sections)
