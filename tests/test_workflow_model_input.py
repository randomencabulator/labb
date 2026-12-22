"""A step's model picked when the run starts: a Model input of the Start step, which a step's Model
can name ({{trigger.<input>}}), so an app (or whoever runs it) chooses the model per run, from the
models the workflow's owner may use."""

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from labb.server.studio import describe, engine, nodes, steps

from test_studio import alice, flow, make, node, run  # noqa: F401

MODELS = ["fake:small", "fake:big"]


def picked(monkeypatch) -> list:
    """The models prompt steps were asked with; the owner may use MODELS"""
    asked = []

    def model(spec):
        asked.append(spec)
        return GenericFakeChatModel(messages=iter([AIMessage("ok")]))

    monkeypatch.setattr(steps, "chat_model", model)
    monkeypatch.setattr(engine, "usable_models", lambda user_id: MODELS)
    return asked


def picking(model="{{trigger.model}}", kind="model") -> dict:
    return flow(node("say", "prompt", prompt="Hi", model=model), ("trigger", "say"),
                inputs=[{"name": "model", "label": "Model", "type": kind}])


def test_a_step_uses_the_model_the_run_was_started_with(monkeypatch, alice):  # noqa: F811 (the fixture)
    asked = picked(monkeypatch)
    user, client = alice
    workflow = make(client, picking())
    assert run(client, workflow, {"model": "fake:big"})["status"] == "done"
    # None given: the default model
    assert run(client, workflow, {})["status"] == "done"
    assert asked == ["fake:big", None]


def test_a_model_the_owner_cant_use_is_refused_when_it_starts(monkeypatch, alice):  # noqa: F811 (the fixture)
    picked(monkeypatch)
    user, client = alice
    workflow = make(client, picking())
    refused = client.post(f"/studio/workflows/{workflow['id']}/runs", json={"inputs": {"model": "openai:secret"}, "draft": True})
    assert refused.status_code in (400, 409, 422) and "fake:small" in refused.text


def test_checks_want_a_model_input_and_a_whole_reference():
    messages = lambda d: [p["message"] for p in nodes.check(d)]
    assert messages(picking()) == []
    assert any("make it a Model input" in m for m in messages(picking(kind="text")))
    assert any("one model, or {{trigger.<input>}}" in m for m in messages(picking(model="fake:{{trigger.model}}")))
    assert any("no input called other" in m for m in messages(picking(model="{{trigger.other}}")))
    assert "model" in nodes.INPUT_TYPES


def test_an_llm_written_step_keeps_its_model_input():
    choices = describe.Choices(models=MODELS)
    assert describe._model("{{trigger.model}}", choices) == "{{trigger.model}}"
    assert describe._model("big", choices) == "fake:big"


def test_an_app_sees_which_models_a_model_input_may_be(monkeypatch):
    from labb.server import app_workflows
    monkeypatch.setattr(engine, "usable_models", lambda user_id: MODELS)
    listed = app_workflows.inputs_of(picking(), "someone")
    assert listed == [{"name": "model", "label": "Model", "type": "model", "required": None, "options": MODELS}]
