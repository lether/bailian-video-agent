"""真实 API 创作链路实测（零生图生视频）：S1 故事 → 闸口审查 → S2 剧本(含资产清单) → S4 分镜提示词（一次写成，落库即可生成）。

安全双保险：①项目预算 1 分钱，任何计费生成被预算闸门硬拦；②任务书明令禁止 generate_image/generate_video。
用法：先以真实 DASHSCOPE_API_KEY 启动服务，再 .venv/bin/python scripts/real_creative_test.py
"""
import json
import os
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("BV_BASE", "http://127.0.0.1:8765")
THEME = "深夜灯塔：一个守塔人和一封迟到十年的信"


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def send(sid, text):
    data = urllib.parse.urlencode({"text": text}).encode()
    r = urllib.request.Request(f"{BASE}/api/sessions/{sid}/messages", data=data, method="POST")
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def idle(pid, sid):
    """回合是否已结束（空闲或停在确认闸口）：闸口挂起时工件已落库，同样可以核验。"""
    sess = [s for s in req("GET", f"/api/projects/{pid}/sessions") if s["session_id"] == sid][0]
    return sess["status"] != "running"


def wait_for(pid, sid, cond, timeout, label):
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        if idle(pid, sid):
            got = cond()
            if got:
                return got
    msgs = req("GET", f"/api/sessions/{sid}/messages")
    tail = [m["content"][:300] for m in msgs if m["role"] == "assistant"][-2:]
    print(f"TIMEOUT[{label}] 最近助手消息:", json.dumps(tail, ensure_ascii=False))
    raise SystemExit(1)


def main():
    pid = req("POST", "/api/projects", {"name": "真实API创作实测", "budget_cents": 1})["project_id"]
    sid = req("POST", f"/api/projects/{pid}/sessions", {"title": "real-creative"})["session_id"]
    print(f"project={pid[:8]} session={sid[:8]} budget=1分（计费生成硬拦）")
    send(sid, f"做一个60秒的长视频：{THEME}，悬疑温情向。"
              "本次只做文字创作：故事、剧本、分镜提示词。"
              "严禁生成任何图片和视频，不要调用 generate_image / generate_video。")

    # ---- S1 故事 + 闸口审查 ----
    brief = wait_for(pid, sid, lambda: (lambda b: b if b and b["status"] == "draft" else None)(
        req("GET", f"/api/projects/{pid}/brief")), 480, "S1故事")
    c = brief["content"]
    chs = c.get("chapters") or []
    lens = [len(ch.get("text", "")) for ch in chs]
    print(f"S1_OK 章节={len(chs)} 各章字数={lens} 总字数={sum(lens)}")
    for ch in chs:
        print(f"  「{ch.get('title')}」开头：{ch.get('text', '')[:60]}…")
    trace = json.dumps(req("GET", f"/api/sessions/{sid}/trace"), ensure_ascii=False)
    print("闸口审查留痕: reviewer=", "reviewer" in trace, "review_report=", "review_report" in trace)
    req("POST", f"/api/briefs/{brief['brief_id']}/confirm", {})
    send(sid, f"我已在界面确认故事（brief_id={brief['brief_id']}），请继续改编剧本（含资产清单 manifest），"
              "仍然不要生成任何图片和视频。")

    # ---- S2 剧本 + 资产清单 ----
    script = wait_for(pid, sid, lambda: (lambda s: s if s and s["status"] == "draft" else None)(
        req("GET", f"/api/projects/{pid}/script")), 480, "S2剧本")
    sc = script["content"]
    beats, mf = sc.get("beats") or [], sc.get("manifest") or {}
    print(f"S2_OK 节拍={len(beats)} 总时长={sc.get('total_duration_sec')}s")
    print("资产清单 manifest:", json.dumps(mf, ensure_ascii=False)[:800])
    assert mf.get("characters") or mf.get("scenes"), "manifest 为空：资产清单丢失"
    req("POST", f"/api/scripts/{script['script_id']}/confirm", {})
    send(sid, f"我已在界面确认剧本（script_id={script['script_id']}），请继续切分镜：一次写成每镜可直接生成的视频提示词，"
              "不要生成任何图片和视频，分镜提示词落库后停下汇报。")

    # ---- S4 分镜提示词（一次写成，落库即可生成）：回合结束即核验；不确认分镜、不触发生成 ----
    sbs = wait_for(pid, sid, lambda: (lambda l: l if l and l[0]["shots"] else None)(
        req("GET", f"/api/projects/{pid}/storyboards")), 720, "S4分镜提示词")
    sb = sbs[0]
    assert all(s.get("prompt") for s in sb["shots"]), "存在空提示词的镜头"
    print(f"S4_OK 镜头={len(sb['shots'])} 提示词全部落库=True 分镜状态={sb['status']}")

    # ---- 零计费核验 ----
    tasks = req("GET", f"/api/projects/{pid}/tasks")
    assert not tasks, f"出现了生成任务（违反零计费约束）: {tasks}"
    sess = [s for s in req("GET", f"/api/projects/{pid}/sessions") if s["session_id"] == sid][0]
    ov = req("GET", f"/api/projects/{pid}/overview")
    print(f"零计费核验: tasks=0 spent={ov.get('spent_cents', 0)}分")
    print("REAL_TEST_OK", json.dumps({"session": sess, "brief_id": brief["brief_id"],
                                      "script_id": script["script_id"]}, ensure_ascii=False)[:300])


if __name__ == "__main__":
    main()