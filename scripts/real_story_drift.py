"""真实 API 故事改稿偏移实测（零生成扣费）：真实 LLM 故事创作 Worker 局部改稿，
验证未涉及章节是否逐字保留（防偏移软约束在真实模型下的实测）。

链路：确定性种子简报（3章）→ dispatch story-writer（真实 qwen-max + Skill 全文 + canon 注入
+ 自检修订轮）→ story_update replace → diff 第一/三章逐字相等、第二章已改。

用法：DASHSCOPE_API_KEY=sk-xxx .venv/bin/python scripts/real_story_drift.py
（Key 只从环境变量或 .env 读取，不落盘不打印；.env 已被 gitignore）
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if not os.getenv("DASHSCOPE_API_KEY"):
    envf = ROOT / ".env"
    if envf.exists():
        for line in envf.read_text().splitlines():
            if line.startswith("DASHSCOPE_API_KEY="):
                os.environ["DASHSCOPE_API_KEY"] = line.split("=", 1)[1].strip()
assert os.getenv("DASHSCOPE_API_KEY"), "请注入 DASHSCOPE_API_KEY（环境变量或 .env）"
os.environ["BV_DATA_DIR"] = tempfile.mkdtemp(prefix="bv_drift_")  # 隔离数据目录
sys.path.insert(0, str(ROOT))

from backend import config  # noqa: E402
from backend.db import init_db, session_scope  # noqa: E402
from backend.harness import canon, workers  # noqa: E402
from backend.models import Brief, Project, Session, jdump, jload  # noqa: E402

_REAL = {"qwen3.7-plus": "qwen-plus", "qwen4-max": "qwen-max", "qwen3.8-flash": "qwen-flash"}

CH1 = "他把最后一块船板钉上时，太阳只剩半张脸在海面上。涨潮了，水漫过脚踝，工具一件件漂走。"
CH2 = "灯塔的灯灭了。他摸黑爬上旋梯，数着台阶，第一百级上有一扇不该存在的门。"
CH3 = "船推上了沙丘。他瘫坐着喘气，一抬头，船底的洞里塞着一只熟悉的旧手套——不是他的。"


def _patch_registry():
    reg = config.registry()
    for ph, real in _REAL.items():
        if ph in reg["models"]:
            reg["models"][real] = reg["models"].pop(ph)
    reg["defaults"] = {k: _REAL.get(v, v) for k, v in reg["defaults"].items()}


async def main():
    assert config.DASHSCOPE_API_KEY, "未注入 DASHSCOPE_API_KEY"
    _patch_registry()
    init_db()
    with session_scope() as db:
        p = Project(name="改稿偏移实测", budget_cents=1,
                    policy_json=jdump({"tool_denylist": ["generate_video", "generate_image"]}))
        db.add(p)
        db.flush()
        b = Brief(project_id=p.id, status="confirmed", content_json=jdump({
            "theme": "海边修船人", "style": "电影感暖色逆光", "total_duration": 12,
            "chapters": [{"title": "补船", "text": CH1},
                         {"title": "灯塔", "text": CH2},
                         {"title": "手套", "text": CH3}],
            "story": CH1 + "\n" + CH2 + "\n" + CH3,
        }))
        db.add(b)
        db.flush()
        canon.record_decision(db, p, f"S1 简报确认：主题=海边修船人，3章/12s（brief_id={b.id}）")
        s = Session(project_id=p.id, title="drift")
        db.add(s)
        db.flush()
        pid, sid, bid = p.id, s.id, b.id

    task = (f"局部改稿（S1）：用户要求原文：『把第二章「灯塔」改得更抒情一点，其他章节一个字都不要动』。"
            f"brief_id={bid}。用 story_update mode=replace 提交全部三章："
            "第一/三章从 canon 逐字块逐字复制，只重写第二章。")
    with session_scope() as db:
        p = db.get(Project, pid)
        s = db.get(Session, sid)
        r = await workers.run_worker(db, s, p, "story-writer", task)
        print("worker_summary:", r["summary"][:200])
        print("artifacts:", [a["tool"] for a in r["artifacts"]])

    with session_scope() as db:
        b = db.get(Brief, bid)
        chs = jload(b.content_json)["chapters"]
        assert len(chs) == 3, f"章数漂移: {len(chs)}"
        drift = []
        if chs[0]["text"] != CH1:
            drift.append(("第1章", chs[0]["text"]))
        if chs[2]["text"] != CH3:
            drift.append(("第3章", chs[2]["text"]))
        changed = chs[1]["text"] != CH2
        print("第2章已改写:", changed)
        print("第2章新文本:", chs[1]["text"][:150])
        if drift:
            for name, text in drift:
                print(f"DRIFT {name} 被改动: {text[:120]}")
            raise SystemExit("DRIFT_FAIL：未涉及章节未逐字保留，需加代码级保护")
        assert changed, "第二章未被改写（模型可能没执行任务）"
        assert b.status == "draft", "改稿后应回草稿待重新确认"
        print("DRIFT_OK：真实模型局部改稿，未涉及章节逐字保留，零生成扣费")


if __name__ == "__main__":
    asyncio.run(main())