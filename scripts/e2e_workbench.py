"""E2E：片语工作台全链路（Mock 模式，零真实扣费）。

模拟前端行为：REST 投影接口读工件 + UI 便捷确认（confirm + 唤醒消息）+ 闸门确认，
验证 longform 九阶段产线与 direct 单镜路径都能跑到成片，且投影接口数据完整。

用法：先启动服务（Mock 模式），再 .venv/bin/python scripts/e2e_workbench.py
"""
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("BV_BASE", "http://127.0.0.1:8765")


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


def sess_status(pid, sid):
    return [s for s in req("GET", f"/api/projects/{pid}/sessions")
            if s["session_id"] == sid][0]["status"]


def composed_asset(pid):
    return next((a for a in req("GET", f"/api/projects/{pid}/assets")
                 if a["source"] == "composed"), None)


def ui_confirm(pid, sid, kind, aid):
    """模拟前端 confirmArtifact：REST 落库 + 自动发确认消息唤醒 Agent。"""
    urls = {"brief": f"/api/briefs/{aid}/confirm",
            "script": f"/api/scripts/{aid}/confirm",
            "storyboard": f"/api/storyboards/{aid}/confirm"}
    req("POST", urls[kind], {})
    names = {"brief": "简报", "script": "剧本", "storyboard": "分镜"}
    send(sid, f"我已在界面确认{names[kind]}（id={aid}），请继续推进下一阶段。")


def run_longform():
    pid = req("POST", "/api/projects", {"name": "E2E-产线", "budget_cents": 5000})["project_id"]
    sid = req("POST", f"/api/projects/{pid}/sessions", {"title": "longform"})["session_id"]
    send(sid, "走完整产线做一个 12 秒海边日落短片，三个镜头，电影感")
    confirmed = set()
    deadline = time.time() + 240
    while time.time() < deadline:
        time.sleep(2)
        if composed_asset(pid):
            break
        st = sess_status(pid, sid)
        if st == "awaiting_confirmation":
            req("POST", f"/api/sessions/{sid}/confirmations", {"approved": True})
            continue
        if st != "idle":
            continue
        brief = req("GET", f"/api/projects/{pid}/brief")
        script = req("GET", f"/api/projects/{pid}/script")
        sbs = req("GET", f"/api/projects/{pid}/storyboards")
        if brief and brief["status"] != "confirmed" and brief["brief_id"] not in confirmed:
            confirmed.add(brief["brief_id"])
            ui_confirm(pid, sid, "brief", brief["brief_id"])
        elif script and script["status"] != "confirmed" and script["script_id"] not in confirmed:
            confirmed.add(script["script_id"])
            ui_confirm(pid, sid, "script", script["script_id"])
        elif sbs and sbs[0]["status"] == "draft" and sbs[0]["storyboard_id"] not in confirmed:
            confirmed.add(sbs[0]["storyboard_id"])
            ui_confirm(pid, sid, "storyboard", sbs[0]["storyboard_id"])
    assert composed_asset(pid), "longform 超时未出成片"

    # ---- 投影接口完整性断言（前端六视图的事实源） ----
    stage = req("GET", f"/api/projects/{pid}/stage")
    assert stage["mode"] == "longform" and stage["stage"] == "S9", stage
    assert req("GET", f"/api/projects/{pid}/brief")["status"] == "confirmed"
    assert req("GET", f"/api/projects/{pid}/script")["status"] == "confirmed"
    sb = req("GET", f"/api/projects/{pid}/storyboards")[0]
    assert len(sb["shots"]) == 3
    for s in sb["shots"]:
        assert s["status"] == "done" and s.get("prompt"), s
        # 审查在生成之前：产物不自动核查（未检查为空结论），只断言没有被判不合格
        assert s["last_review"].get("pass") is not False, s
        assert "optimized" not in s and "prompt_draft" not in s, "S5 优化闭环字段应已下线"
    plan = req("GET", f"/api/projects/{pid}/edit-plan")
    assert plan and len(plan["content"]["seams"]) == 2, plan
    ledger = req("GET", f"/api/projects/{pid}/ledger")
    assert len(ledger["entries"]) >= 4, ledger          # 定妆图 + 3 镜视频
    tasks = req("GET", f"/api/projects/{pid}/tasks")
    assert all(t["status"] == "ARCHIVED" for t in tasks), tasks
    pend = req("GET", f"/api/sessions/{sid}/pending")
    assert pend["status"] == "idle" and pend["pending"] is None, pend
    # 提示词直改质量门：指令式写法应 400 拦截（与 storyboard 工具层同口径）
    try:
        req("POST", f"/api/shots/{sb['shots'][0]['shot_id']}/prompt", {"prompt": "生成一个5秒的视频"})
        raise AssertionError("指令式提示词应 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400, e.code
    print("LONGFORM_OK composed=", composed_asset(pid)["asset_id"][:8],
          "ledger=", len(ledger["entries"]), "tasks=", len(tasks))
    return pid


def run_direct():
    pid = req("POST", "/api/projects", {"name": "E2E-直接生成", "budget_cents": 2000})["project_id"]
    sid = req("POST", f"/api/projects/{pid}/sessions", {"title": "direct"})["session_id"]
    send(sid, "做一个测试短片：窗台上的猫，两个镜头")
    deadline = time.time() + 120
    confirmed = False
    while time.time() < deadline:
        time.sleep(2)
        if composed_asset(pid):
            break
        if not confirmed and sess_status(pid, sid) == "idle":
            texts = [m["content"] for m in req("GET", f"/api/sessions/{sid}/messages")
                     if m["role"] == "assistant"]
            if any("分镜脚本已生成" in t for t in texts):
                send(sid, "确认")
                confirmed = True
    assert composed_asset(pid), "direct 超时未出成片"
    stage = req("GET", f"/api/projects/{pid}/stage")
    assert stage["mode"] == "direct", stage
    print("DIRECT_OK composed=", composed_asset(pid)["asset_id"][:8], "mode=", stage["mode"])


def check_frontend_and_sse():
    with urllib.request.urlopen(BASE + "/", timeout=10) as r:
        html = r.read().decode()
    # 工作台由 React 客户端渲染：入口页只有标题、根节点与入口脚本，视图随脚本挂载
    assert "片语" in html and 'id="root"' in html, "工作台首页缺失（或前端尚未构建）"
    entry = re.search(r'<script[^>]+src="([^"]+)"', html)
    assert entry, "工作台首页缺少入口脚本"
    with urllib.request.urlopen(BASE + entry.group(1), timeout=10) as r:
        assert r.status == 200
    # SSE 通道可达（headers 正确；无事件时读超时属正常）
    pid = req("GET", "/api/projects")[0]["project_id"]
    sid = req("GET", f"/api/projects/{pid}/sessions")[0]["session_id"]
    r = urllib.request.urlopen(f"{BASE}/api/sessions/{sid}/events", timeout=3)
    assert "text/event-stream" in r.headers.get("Content-Type", "")
    try:
        r.read(64)
    except socket.timeout:
        pass
    finally:
        r.close()
    print("FRONTEND_SSE_OK")


if __name__ == "__main__":
    check_frontend_and_sse()
    run_longform()
    run_direct()
    print("E2E_ALL_OK")