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
        {**DIRECT, "deliver": ["feedback_prompt"]},
        {**CHAT, "deliver": ["feedback_prompt", "feedback_prompt"]},
        # 세션 대상 필드 (#1166) — 규칙은 세션 대상과 한 모델이다
        {**CHAT, "target": {**CHAT["target"], "history_turns": 5}},
        {**CHAT, "target": {**CHAT["target"], "history_key": "q"}},
        {**CHAT, "target": {**CHAT["target"], "compactor": "a"}},
        {**CHAT, "target": {**CHAT["target"], "history_key": "h", "compactor": "a"}},
        {**CHAT, "target": {**CHAT["target"], "idle_close_s": 0}},
        {**CHAT, "target": {**CHAT["target"], "idle_close_s": "60"}},
        {**CHAT, "target": {**CHAT["target"], "history_key": "h", "history_turns": 1001}},
        {**CHAT, "target": {**CHAT["target"], "unknown": 1}},
        {**CHAT, "followup": "later"},
        {**DIRECT, "followup": "steer"},
        {**DIRECT, "followup": "ignore"},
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


def test_validate_feedback_prompt_needs_no_result_key():
    loaded = make(bindings=[{**CHAT, "deliver": ["feedback_prompt"]}]).spec.bindings[0]

    assert loaded.deliver == ("feedback_prompt",)
    assert loaded.target.result_key is None


def test_validate_deliver_defaults_to_nothing():
    assert make().spec.bindings[0].deliver == ()


def test_validate_session_fields_load_and_followup_defaults_to_new_run():
    binding = {
        "match": {"chat": "C1"},
        "target": {
            "graph": "g", "input_key": "q", "history_key": "past", "history_turns": 20,
            "idle_close_s": 600, "compactor": "a", "compactor_template": "summarize",
        },
        "followup": "steer",
    }  # fmt: skip

    loaded = make(bindings=[binding, DIRECT]).spec.bindings

    assert loaded[0].followup == "steer"
    assert (loaded[0].target.history_key, loaded[0].target.idle_close_s) == ("past", 600)
    assert loaded[1].followup == "new_run"


def test_validate_agent_target_takes_explicit_default_followup():
    assert make(bindings=[{**DIRECT, "followup": "new_run"}]).spec.bindings[0].followup == "new_run"


def test_session_target_is_the_binding_target():
    """세션 대상과 채널 바인딩 대상은 한 모델이다 — 검증 규칙이 두 곳에 적히지 않는다."""
    from aaestro.core.channel import MAX_HISTORY_TURNS, BindingTarget
    from aaestro.orchestrator import session_runs

    assert session_runs.SessionTarget is BindingTarget
    assert session_runs.MAX_HISTORY_TURNS == MAX_HISTORY_TURNS
