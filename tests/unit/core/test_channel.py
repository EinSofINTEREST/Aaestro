import pytest
from pydantic import ValidationError

from aaestro.core.channel import ChannelManifest

SLACK = {
    "apiVersion": "aaestro/v1",
    "kind": "Channel",
    "metadata": {"name": "research-slack", "version": "0.1.0", "group": "research"},
    "spec": {
        "platform": "slack",
        "secrets": {"app": "SLACK_APP_TOKEN", "bot": "SLACK_BOT_TOKEN"},
        "bindings": [
            {
                "match": {"chat": "C0123ABCD"},
                "target": {"graph": "research-pipeline", "input_key": "query"},
            },
            {
                "match": {"direct": True},
                "target": {"agent": "writer", "input_key": "message", "reply_key": "answer"},
            },
        ],
        "users": {"allow": ["U123"]},
    },
}


DIRECT = {"match": {"direct": True}, "target": {"agent": "a", "input_key": "q"}}
CHAT = {"match": {"chat": "C1"}, "target": {"graph": "g", "input_key": "q"}}


def test_validate_missing_users_rejected():
    spec = {k: v for k, v in SLACK["spec"].items() if k != "users"}

    with pytest.raises(ValidationError):
        ChannelManifest.model_validate({**SLACK, "spec": spec})


def make(**spec):
    doc = {**SLACK, "spec": {**SLACK["spec"], **spec}}
    return ChannelManifest.model_validate(doc)


def test_validate_display_name_rejected_as_unknown_key():
    """표시 이름은 에이전트 · 그래프 선언에만 있다 (#1132)."""
    doc = {**SLACK, "metadata": {**SLACK["metadata"], "display_name": "Slack"}}

    with pytest.raises(ValidationError, match="display_name"):
        ChannelManifest.model_validate(doc)


def test_validate_slack_valid_loads():
    assert make().spec.platform == "slack"


def test_validate_telegram_valid_loads():
    assert make(platform="telegram", secrets={"bot": "TG_TOKEN"}).spec.secrets.app is None


def test_validate_empty_allow_list_loads():
    assert make(users={"allow": []}).spec.users.allow == ()


@pytest.mark.parametrize(
    "spec",
    [
        {"secrets": {"bot": "SLACK_BOT_TOKEN"}},
        {"platform": "telegram"},
        {"secrets": {"app": "A", "bot": "B", "extra": "C"}},
        {"secrets": {"app": "AAESTRO_X", "bot": "B"}},
        {"bindings": []},
        {"unknown": 1},
        {"users": None},
        {"users": {}},
        {"users": {"allow": [""]}},
        {"users": {"allow": [" U1 "]}},
        {"users": {"allow": [123]}},
        {"secrets": {"app": "SAME", "bot": "SAME"}},
        {"secrets": {"app": "A B", "bot": "B"}},
        {"secrets": {"app": "A", "bot": "B=C"}},
        {"secrets": {"app": "A", "bot": ""}},
        {"bindings": [DIRECT, DIRECT]},
        {"bindings": [CHAT, CHAT]},
    ],
)
def test_validate_bad_spec_rejected(spec):
    with pytest.raises(ValidationError):
        make(**spec)


@pytest.mark.parametrize(
    "binding",
    [
        {"match": {"chat": "C1"}, "target": {"graph": "g", "agent": "a", "input_key": "q"}},
        {"match": {"chat": "C1"}, "target": {"input_key": "q"}},
        {"match": {"chat": "C1"}, "target": {"graph": "g", "input_key": "q", "reply_key": "r"}},
        {"match": {"chat": "C1", "direct": True}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"chat": ""}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"chat": "  "}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"chat": 123}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"direct": False}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"direct": 1}, "target": {"graph": "g", "input_key": "q"}},
        {"match": {"chat": "C1"}, "target": {"graph": " ", "input_key": "q"}},
        {"match": {"chat": "C1"}, "target": {"agent": "Bad Name!", "input_key": "q"}},
        {"match": {"chat": "C1"}, "target": {"graph": "g", "input_key": " "}},
        {"match": {"chat": "C1"}, "target": {"agent": "a", "input_key": "q", "reply_key": " "}},
        {"match": {"chat": "C1"}, "target": {"graph": "g", "input_key": "q", "deployment": ""}},
        {"match": {"chat": "C1"}, "target": {"graph": "g"}},
        {"match": {"chat": "C1"}, "target": {"agent": "a", "input_key": "q", "result_key": "r"}},
        {**CHAT, "deliver": ["run_result"]},
        {**CHAT, "deliver": ["run_failed", "run_failed"]},
        {**CHAT, "deliver": ["run_stopped"]},
        {**DIRECT, "deliver": ["run_failed"]},
    ],
)
def test_validate_bad_binding_rejected(binding):
    with pytest.raises(ValidationError):
        make(bindings=[binding])


def test_validate_agent_target_with_deployment_loads():
    binding = {
        "match": {"chat": "C1"},
        "target": {"agent": "a", "input_key": "q", "deployment": "dep-1"},
    }

    assert make(bindings=[binding]).spec.bindings[0].target.deployment == "dep-1"


def test_validate_graph_target_with_deployment_loads():
    binding = {
        "match": {"chat": "C1"},
        "target": {"graph": "g", "input_key": "q", "deployment": "dep-1"},
    }

    assert make(bindings=[binding]).spec.bindings[0].target.deployment == "dep-1"


def test_binding_for_first_match_wins():
    spec = make().spec

    assert spec.binding_for("C0123ABCD", False).target.graph == "research-pipeline"
    assert spec.binding_for("C0123ABCD", True).target.graph == "research-pipeline"


def test_binding_for_direct_matches_only_direct():
    spec = make().spec

    assert spec.binding_for("D1", True).target.agent == "writer"
    assert spec.binding_for("D1", False) is None


def test_binding_for_unknown_chat_is_none():
    assert make().spec.binding_for("C999", False) is None


def test_validate_deliver_with_result_key_loads():
    binding = {
        "match": {"chat": "C1"},
        "target": {"graph": "g", "input_key": "q", "result_key": "report"},
        "deliver": ["run_result", "run_failed"],
    }

    loaded = make(bindings=[binding]).spec.bindings[0]

    assert loaded.deliver == ("run_result", "run_failed")
    assert loaded.target.result_key == "report"


def test_validate_deliver_defaults_to_nothing():
    assert make().spec.bindings[0].deliver == ()
