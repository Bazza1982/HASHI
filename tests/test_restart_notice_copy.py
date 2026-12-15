"""FC notices distinguish successful local readiness from optional connection progress."""
import pytest
from orchestrator import ui_language
from orchestrator.reboot_ui import render_notice
from orchestrator.reboot_manager import RebootManager
from remote.restart_receipts import project_restart
from tests.test_cold_restart_observation import record as cold_record, complete


def hot_record(**changes):
    return {
        "id": "a" * 32, "source_agent": "agent1", "mode": "max",
        "targets": ["agent1", "agent2"], "display_names": {},
        "status": "succeeded", "lifecycle_state": "online",
        "outcome": "succeeded_with_warning", "observation_confidence": "confirmed",
        "online": {"agent1": True, "agent2": True},
        "warnings": ["connectors_unavailable"], "duration_seconds": 139.8,
        "locale": "zh-CN", **changes,
    }


@pytest.mark.parametrize("locale", ["zh-CN", "en"])
def test_optional_connector_recovery_is_success_with_progress(locale):
    record = hot_record(locale=locale)
    notice = render_notice(record)
    assert notice.startswith("✅")
    assert "139.8" in notice
    assert "Remote" in notice
    if locale == "zh-CN":
        assert "2个智能体在线" in notice
    else:
        assert "2 agents online" in notice
    projection = RebootManager._operation_projection(record)
    assert projection["notice"] == notice
    # Rendering must not rewrite the durable diagnostic or lifecycle outcome.
    assert projection["warnings"] == ["connectors_unavailable"]
    assert record["outcome"] == "succeeded_with_warning"


def test_genuine_followup_failure_and_unconfirmed_results_keep_their_warnings():
    warning = render_notice(hot_record(warnings=["connectors_unavailable", "topology_publish_failed"]))
    assert warning.startswith("⚠️")
    assert "拓扑更新未能发布" in warning
    assert "外部连接暂不可用" not in warning
    uncertain = render_notice(hot_record(
        status="unconfirmed", outcome="failed", lifecycle_state="unconfirmed",
        observation_confidence="unconfirmed", online={},
    ))
    assert uncertain.startswith("⚠️") and "✅" not in uncertain


RESTART_ESTIMATE_CASES = (
    ("en", "🔄 Starting hot reboot. This usually completes within 1 minute.",
     "🔄 Starting a full system restart. This usually completes within 2 minutes."),
    ("zh-CN", "🔄 开始热重启。通常会在1分钟内完成。",
     "🔄 开始完整系统重启。通常会在2分钟内完成。"),
    ("zh-TW", "🔄 開始熱重啟。通常會在1分鐘內完成。",
     "🔄 開始完整系統重啟。通常會在2分鐘內完成。"),
)


@pytest.mark.parametrize(("locale", "hot", "cold"), RESTART_ESTIMATE_CASES)
def test_estimates_come_from_fc_for_each_supported_runtime_locale(locale, hot, cold):
    assert locale in ui_language.SUPPORTED_LOCALES
    for mode in ("same", "number", "group", "max"):
        assert render_notice(hot_record(mode=mode, locale=locale), starting=True) == hot
    assert ui_language.tr("api.restart.requested", locale=locale, instance="HASHI3") == cold
    record = cold_record()
    record["notify_locale"] = locale
    projection = project_restart(record, instance_id="HASHI3", owner_id="user:7")
    assert projection["notice"] == cold
    completed = project_restart(complete(record), instance_id="HASHI3", owner_id="user:7")
    assert completed["notice"] == ui_language.tr("api.restart.completed", locale=locale, instance="HASHI3")
    record["evidence"]["old_pid_exited"] = False
    unconfirmed = project_restart(record, instance_id="HASHI3", owner_id="user:7")
    assert unconfirmed["notice"] == ui_language.tr("api.restart.ack_unknown", locale=locale)


def test_restart_estimates_cover_every_supported_runtime_locale():
    assert {case[0] for case in RESTART_ESTIMATE_CASES} == set(
        ui_language.SUPPORTED_LOCALES
    )


def test_fc_plain_projection_preserves_safe_display_names():
    record = hot_record(mode="same", targets=["agent1"],
                        display_names={"agent1": "<A & B>"}, warnings=[],
                        outcome="succeeded", locale="en")
    assert "&lt;A &amp; B&gt;" in render_notice(record)
    assert "<A & B>" in RebootManager._operation_projection(record)["notice"]
# HASHI-Fingerprint: hfp_25969d2dce8b4dd7911e30fc798d7993


def test_cold_receipt_names_the_agents_that_stayed_down():
    record = complete(cold_record())
    record["degraded"] = {"ready": "1", "total": "2", "failed": "hashiko"}
    record["notify_locale"] = "zh-CN"

    projection = project_restart(record, instance_id="HASHI3", owner_id="user:7")

    assert projection["status"] == "succeeded"
    assert projection["notice"] == (
        "✅ HASHI3 重启成功，1/2 位智能体在线。\n\n"
        "⚠️ 以下智能体启动失败，需要关注：hashiko"
    )


@pytest.mark.parametrize(("locale", "expected"), [
    ("zh-CN", "✅ HASHI3 重启成功，耗时 1 分 13 秒，6 位智能体全部在线。"),
    ("zh-TW", "✅ HASHI3 重啟成功，耗時 1 分 13 秒，6 位智慧體全部上線。"),
    ("en", "✅ HASHI3 restarted successfully in 1m 13s. All 6 agents are online."),
])
def test_completed_restart_shows_measured_time_and_all_online(locale, expected):
    from orchestrator.commands.api_restart import _restart_completed_text

    record = complete(cold_record())
    record.update(
        notify_locale=locale,
        lifecycle_timing={"finished": True, "total_ms": 73250.0},
        status={"workbench_health": {"startup": {
            "ready_agents": 6, "total": 6, "failed_agents": 0,
        }}},
    )
    assert project_restart(record, instance_id="HASHI3", owner_id="user:7")["notice"] == expected
    assert _restart_completed_text(record) == expected


def test_completed_restart_reports_time_without_guessing_unavailable_counts():
    record = complete(cold_record())
    record.update(notify_locale="zh-CN", lifecycle_timing={"finished": True, "total_ms": 59990})
    assert project_restart(record, instance_id="HASHI3", owner_id="user:7")["notice"] == (
        "✅ HASHI3 重启成功，耗时 1 分钟。"
    )


def test_completed_restart_shows_failed_ids_and_zero_ready():
    record = complete(cold_record())
    record.update(
        notify_locale="zh-CN",
        lifecycle_timing={"finished": True, "total_ms": 7460},
        degraded={"ready": "0", "total": "2", "failed": "id1, id2"},
    )
    assert project_restart(record, instance_id="HASHI3", owner_id="user:7")["notice"] == (
        "✅ HASHI3 重启成功，耗时 7 秒，0/2 位智能体在线。\n\n"
        "⚠️ 以下智能体启动失败，需要关注：id1, id2"
    )
