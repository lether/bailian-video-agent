"""E2E：任务终态自动唤醒——只发需求+一次确认，之后零催促，验证自动推进到成片。

用法：先启动服务（Mock 模式），再 .venv/bin/python scripts/e2e_autowake.py
"""
import json
import os
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("BV_BASE", "http://127.0.0.1:8000")


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=15) as resp:
        return json.loads(resp.read())


def send(sid, text):
    data = urllib.parse.urlencode({"text": text}).encode()
    r = urllib.request.Request(f"{BASE}/api/sessions/{sid}/messages", data=data, method="POST")
    with urllib.request.urlopen(r, timeout=15) as resp:
        return json.loads(resp.read())


def main():
    pid = req("POST", "/api/projects", {"name": "自动唤醒E2E"})["project_id"]
    sid = req("POST", f"/api/projects/{pid}/sessions", {"title": "autowake"})["session_id"]
    send(sid, "做一个测试短片：海边日落，两个镜头")

    deadline = time.time() + 150
    confirmed = False
    while time.time() < deadline:
        time.sleep(2)
        msgs = req("GET", f"/api/sessions/{sid}/messages")
        sess = [s for s in req("GET", f"/api/projects/{pid}/sessions")
                if s["session_id"] == sid][0]
        assets = req("GET", f"/api/projects/{pid}/assets")
        composed = [a for a in assets if a["source"] == "composed"]
        if composed:
            sys_events = [m for m in msgs if m.get("system_event")]
            trace = req("GET", f"/api/sessions/{sid}/trace")
            metrics = [e for e in trace if e["type"] == "tool_metrics"]
            user_texts = [m["content"] for m in msgs
                          if m["role"] == "user" and not m.get("system_event")]
            print("E2E_OK composed=", composed[0]["asset_id"][:8])
            print("system_event_wakes=", len(sys_events), "tool_metrics=", len(metrics))
            print("real_user_messages=", user_texts)
            assert len(sys_events) >= 2, "应有自动唤醒系统事件"
            assert len(metrics) >= 5, "应有工具指标事件"
            assert user_texts == ["做一个测试短片：海边日落，两个镜头", "确认"], "全程零催促"
            return
        if not confirmed and sess["status"] == "idle":
            texts = [m["content"] for m in msgs if m["role"] == "assistant"]
            if any("分镜脚本已生成" in t for t in texts):
                send(sid, "确认")
                confirmed = True
    print("E2E_TIMEOUT")
    print(json.dumps(req("GET", f"/api/projects/{pid}/tasks"), ensure_ascii=False)[:800])
    raise SystemExit(1)


if __name__ == "__main__":
    main()