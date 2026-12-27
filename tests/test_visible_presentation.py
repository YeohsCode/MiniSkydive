"""Opt-in, operator-verified desktop benchmark. No slide or browser automation here."""

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest


TASK_DIR = Path(__file__).resolve().parents[1] / "experiments/tasks"
TASKS = {
    name: json.loads((TASK_DIR / filename).read_text(encoding="utf-8"))
    for name, filename in {
        "yarlung": "yarlung_tarim_water_vapor_3slides.json",
        "qiongzhou": "qiongzhou_bridge_3slides.json",
    }.items()
}
TASKS["taiwan"] = {
    **TASKS["qiongzhou"],
    "id": "taiwan-strait-bridge-3slides",
    "instruction": "做3页PPT, 关于台湾海峡跨海大桥工程的施工方案, 使用广告海报风格, 背景使用实景照片",
}
TASKS["tsushima"] = {
    **TASKS["qiongzhou"],
    "id": "tsushima-bridge-3slides",
    "instruction": "做3页PPT, 关于对马岛跨海大桥工程的施工方案, 使用广告海报风格, 背景使用实景照片",
}


def task_request(session_id, task):
    return {"text": task["instruction"], "app_session_id": session_id, "wait": True}


@pytest.mark.parametrize("name,instruction", [
    ("yarlung", "做3页PPT, 关于雅鲁藏布江-塔里木盆地水汽输送工程的路线方案, 使用视觉海报风格和不对称排版, 背景使用实景照片"),
    ("qiongzhou", "做3页PPT, 关于琼州海峡跨海大桥工程的施工方案, 使用广告海报风格, 背景使用实景照片"),
    ("taiwan", "做3页PPT, 关于台湾海峡跨海大桥工程的施工方案, 使用广告海报风格, 背景使用实景照片"),
    ("tsushima", "做3页PPT, 关于对马岛跨海大桥工程的施工方案, 使用广告海报风格, 背景使用实景照片"),
])
def test_only_the_original_user_instruction_is_submitted(name, instruction):
    assert task_request("test", TASKS[name]) == {
        "text": instruction,
        "app_session_id": "test",
        "wait": True,
    }


def meets_target(task, elapsed_seconds, checks):
    return (
        len(checks) == len(task["acceptance_criteria"])
        and all(checks)
        and 0 < elapsed_seconds < task["constraints"]["target_duration_seconds"]
    )


@pytest.mark.parametrize("task", TASKS.values(), ids=TASKS.keys())
def test_presentation_scores_elapsed_time_only_after_verification(task):
    checks = [True] * len(task["acceptance_criteria"])
    assert meets_target(task, 29.999, checks)
    assert not meets_target(task, 30, checks)
    assert not meets_target(task, 15, checks[:-1])
    checks[-1] = False
    assert not meets_target(task, 15, checks)


@pytest.mark.skipif(os.getenv("SKYDIVE_RUN_VISIBLE_PPT") != "1", reason="Requires an attended macOS desktop")
def test_visible_presentation_on_local_desktop():
    assert os.getenv("SKYDIVE_ALLOW_SHARED_INPUT") == "1", "This legacy trial uses the physical mouse and system clipboard"
    task = TASKS[os.getenv("SKYDIVE_PPT_TASK", "yarlung")]
    assert sys.platform == "darwin" and sys.stdin.isatty(), "Run on macOS with pytest -s"
    setup_started = time.monotonic()
    print("开始准备：", datetime.now().astimezone().isoformat(timespec="milliseconds"), flush=True)
    with httpx.Client(base_url="http://127.0.0.1:8790", trust_env=False, timeout=5) as client:
        health = client.get("/health").raise_for_status().json()
        assert health["device_target"] == "macos" and not health["dry_run"] and health["auto_capture_screen"]
        assert health["allow_slow_bash"] is False
        assert health["permissions"]["screen_recording"] and health["permissions"]["accessibility"]
        assert client.get("/v1/config").raise_for_status().json()["has_token"]
        sessions = client.get("/v1/sessions").raise_for_status().json()["sessions"]
        assert all(session["state"] == "idle" for session in sessions)
        clients = [session for session in sessions if session["kind"] == "app"]
        assert len(clients) == 1 and clients[0]["tasks_processed"] == 0, "Start one fresh MiniSkydive client with SKYDIVE_DESKTOP_TRIAL=1"
        desktop = clients[0]
        assert desktop["fresh_frame"], "The Mac client must support fresh post-action frames"
        assert desktop["pinned_display"] and desktop["pinned_display"] == desktop["capture_display"], (
            f"Check SKYDIVE_CAPTURE_DISPLAY_ID: target={desktop['pinned_display']}, capture={desktop['capture_display']}"
        )
        session_id = desktop["session_id"]
        observe = os.getenv("SKYDIVE_MINICPM_OBSERVER") == "1"
        if observe:
            assert desktop.get("video_observer") == "idle", "Start the server with the 5.5 observer enabled"
            print("MiniCPM-o 5.5 云端观察：任务期间该屏幕的实时视频将发往面壁，音频为静音。")
        else:
            assert desktop.get("video_observer", "off") == "off", "Explicitly enable cloud observation in the test too"
        print(f"显示器 {desktop['capture_display']}，条件动作组={desktop['guarded_action_stages']}，会话 {session_id}")
        print(task["initial_state"], task["instruction"], sep="\n")
        assert input("确认测试屏幕无隐私内容且允许真实键鼠操作。输入 RUN 立即提交，不要预开应用：") == "RUN"
        started = time.monotonic()
        print("提交：", datetime.now().astimezone().isoformat(timespec="milliseconds"), session_id, flush=True)
        try:
            response = client.post(
                "/v1/input/text", timeout=httpx.Timeout(5, read=None),
                json=task_request(session_id, task),
            ).raise_for_status().json()
        except (httpx.HTTPError, KeyboardInterrupt):
            client.post("/v1/control/stop", json={"session_id": session_id})
            raise
        else:
            print(datetime.now().astimezone().isoformat(timespec="milliseconds"), f"运行时结束：{response['status']}，已用 {time.monotonic() - started:.3f}s")
            if observe:
                observer = response.get("video_observer", {})
                print("实时观察：", observer)
                assert observer.get("status") == "streaming" and observer["counts"].get("committed", 0) >= 2
            assert response["status"] == "completed", response["status"]
            assert response["goal"] == task["instruction"]
            input("确认已在演示客户端逐页查看保存后的成品，按回车停止计时：")
            elapsed = time.monotonic() - started
        finally:
            print("本次结束：", datetime.now().astimezone().isoformat(timespec="milliseconds"),
                  f"含准备 {time.monotonic() - setup_started:.3f}s，提交后 {time.monotonic() - started:.3f}s", flush=True)
        checks = [input(f"{criterion} [y/N] ").strip().lower() == "y" for criterion in task["acceptance_criteria"]]
        print(f"{session_id}: {elapsed:.3f}s，质量 {sum(checks)}/{len(checks)}")
        assert meets_target(task, elapsed, checks)
