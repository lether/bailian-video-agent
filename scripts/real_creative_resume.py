"""真实 API 续跑实测：复用已确认故事的会话（跨重启续跑），推进 S2 剧本(含 manifest) → S4 分镜提示词（一次写成，落库即可生成）。

零生图生视频：项目预算 1 分钱硬拦 + 任务书约束（暂停误判 bug 已修：恢复指令优先）。
用法：.venv/bin/python -u scripts/real_creative_resume.py
"""
import json
import os
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("BV_BASE", "http://127.0.0.1:8765")
PID = os.environ.get("BV_PID", "9152466d65c34d74ae4a41df87c54d07")
SID = os.environ.get("BV_SID", "fac3da0ad27d483f852956ce780c632f")


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def send(text):
    data = urllib.parse.urlencode({"text": text}).encode()
    r = urllib.request.Request(f"{BASE}/api/sessions/{SID}/messages", data=data, method="POST")
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def idle():
    """回合是否已结束（空闲或停在确认闸口）：闸口挂起时工件已落库，同样可以核验。"""
    sess = [s for s in req("GET", f"/api/projects/{PID}/sessions") if s["session_id"] == SID][0]
    return sess["status"] != "running"


def tail(n=2):
    msgs = req("GET", f"/api/sessions/{SID}/messages")
    return [m["content"][:250] for m in msgs if m["role"] == "assistant"][-n:]


def main():
    print(f"续跑 project={PID[:8]} session={SID[:8]}")
    send("恢复创作，请继续改编剧本（含资产清单 manifest：characters/scenes/props，角色外观逐字描述）。"
         "本阶段仍是文字创作，不要生成任何图片和视频。")

    # ---- S2 剧本 + 资产清单 ----
    deadline = time.time() + 480
    script = None
    while time.time() < deadline:
        time.sleep(5)
        if idle():
            s = req("GET", f"/api/projects/{PID}/script")
            if s and s["status"] == "draft":
                script = s
                break
    if script is None:
        print("TIMEOUT[S2剧本]", json.dumps(tail(), ensure_ascii=False))
        raise SystemExit(1)
    sc = script["content"]
    beats, mf = sc.get("beats") or [], sc.get("manifest") or {}
    print(f"S2_OK 节拍={len(beats)} 总时长={sc.get('total_duration_sec')}s")
    print("资产清单 manifest:", json.dumps(mf, ensure_ascii=False)[:900])
    assert mf.get("characters") or mf.get("scenes"), "manifest 为空：资产清单丢失"
    req("POST", f"/api/scripts/{script['script_id']}/confirm", {})
    send(f"我已在界面确认剧本（script_id={script['script_id']}），请继续切分镜：一次写成每镜可直接生成的视频提示词，"
         "不要生成任何图片和视频，分镜提示词落库后停下汇报。")

    # ---- S4 分镜提示词（一次写成，落库即可生成）：回合结束即核验；不确认分镜、不触发生成 ----
    deadline = time.time() + 720
    sb = None
    while time.time() < deadline:
        time.sleep(5)
        if not idle():
            continue
        sbs = req("GET", f"/api/projects/{PID}/storyboards")
        if sbs and sbs[0]["shots"]:
            sb = sbs[0]
            break
    if sb is None:
        print("TIMEOUT[S4分镜提示词]", json.dumps(tail(), ensure_ascii=False))
        raise SystemExit(1)
    assert all(s.get("prompt") for s in sb["shots"]), "存在空提示词的镜头"
    print(f"S4_OK 镜头={len(sb['shots'])} 提示词全部落库=True 分镜状态={sb['status']}")

    # ---- 零计费核验 ----
    tasks = req("GET", f"/api/projects/{PID}/tasks")
    assert not tasks, f"出现了生成任务（违反零计费约束）: {tasks}"
    ov = req("GET", f"/api/projects/{PID}/overview")
    print(f"零计费核验: tasks=0 spent={ov.get('spent_cents', 0)}分")
    print("REAL_RESUME_TEST_OK")


if __name__ == "__main__":
    main()