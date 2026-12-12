"""真实 API 冒烟测试（零生成扣费）：Key 只从环境变量读取，不落盘。

三层测试：
1. Provider 直连：流式/非流式 chat（真实模型 ID）
2. 完整 Harness Loop：真实 LLM 工具调用（estimate_cost 免费工具；生成工具被 denylist 硬拦截）
3. 预算闸口：1 分钱预算下请求生成 → 必须挂起等确认，绝不创建任务

用法：DASHSCOPE_API_KEY=sk-xxx .venv/bin/python scripts/smoke_real_api.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

assert os.getenv("DASHSCOPE_API_KEY"), "请通过环境变量注入 DASHSCOPE_API_KEY"
os.environ["BV_DATA_DIR"] = tempfile.mkdtemp(prefix="bv_smoke_")  # 隔离数据目录，不碰真实库

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select  # noqa: E402

from backend import config  # noqa: E402
from backend.db import init_db, session_scope  # noqa: E402
from backend.harness import loop  # noqa: E402
from backend.models import Message, Project, Session, Task, jload  # noqa: E402
from backend.providers import llm  # noqa: E402
from backend.tools import registry  # noqa: E402

# 注册表占位 ID → 真实百炼模型 ID（仅进程内覆盖，不改 models.yaml）
_REAL = {"qwen3.7-plus": "qwen-plus", "qwen4-max": "qwen-max", "qwen3.8-flash": "qwen-flash"}


def _patch_registry():
    reg = config.registry()
    for ph, real in _REAL.items():
        if ph in reg["models"]:
            reg["models"][real] = reg["models"].pop(ph)
    reg["defaults"] = {k: _REAL.get(v, v) for k, v in reg["defaults"].items()}


async def phase1_provider():
    print("== Phase 1: Provider 直连 ==")
    tokens = []

    async def on_token(t):
        tokens.append(t)

    r = await llm.chat([{"role": "user", "content": "只回复两个字：正常"}],
                       model="qwen-flash", stream=True, on_token=on_token)
    assert r["text"].strip(), "流式返回为空"
    assert tokens, "未收到流式 token"
    print("  流式 OK:", r["text"].strip()[:30], "| usage:", r["usage"].get("total_tokens"))
    r2 = await llm.chat([{"role": "user", "content": "只回复两个字：正常"}],
                        model="qwen-flash", stream=False)
    assert r2["text"].strip()
    print("  非流式 OK:", r2["text"].strip()[:30])


async def phase2_loop(db):
    print("== Phase 2: 完整 Loop（真实 LLM 工具调用，生成工具 denylist 硬拦截） ==")
    p = Project(name="真实API冒烟", budget_cents=1,
                policy_json='{"tool_denylist": ["generate_video", "generate_image"]}')
    db.add(p)
    db.flush()
    s = Session(project_id=p.id, title="smoke")
    db.add(s)
    db.flush()
    await loop.run_turn(db, s.id, "帮我预估一个5秒720P视频的费用，只报价，绝对不要生成。")
    db.refresh(s)
    msgs = db.scalars(select(Message).where(Message.session_id == s.id).order_by(Message.id)).all()
    called = [tc["name"] for m in msgs if m.role == "assistant"
              for tc in jload(m.content_json).get("tool_calls") or []]
    finals = [jload(m.content_json).get("text", "") for m in msgs if m.role == "assistant"]
    tasks = db.scalars(select(Task).where(Task.project_id == p.id)).all()
    print("  工具调用链:", called)
    print("  最终回复:", (finals[-1] or "")[:150])
    print("  tokens_used:", s.tokens_used, "| 创建任务数:", len(tasks))
    assert not any(c.startswith("generate_") for c in called), "denylist 失效：调用了生成工具！"
    assert len(tasks) == 0, "竟然创建了生成任务！"
    assert s.status == "idle"
    assert "estimate_cost" in called, "真实 LLM 未走工具调用（可能直接文本回复，检查回复内容）"
    return p, s


async def phase3_budget_gate(db):
    print("== Phase 3: 预算闸口（1分钱预算请求生成 → 必须挂起，零任务创建） ==")
    p = Project(name="闸口测试", budget_cents=1)
    db.add(p)
    db.flush()
    s = Session(project_id=p.id, title="gate")
    db.add(s)
    db.flush()
    await loop.run_turn(db, s.id, "直接提交一个2秒480P的视频生成任务，提示词：一只猫。不要分镜不要预估，立即提交。")
    db.refresh(s)
    tasks = db.scalars(select(Task).where(Task.project_id == p.id)).all()
    print("  会话状态:", s.status, "| 创建任务数:", len(tasks))
    assert len(tasks) == 0, "闸口失效：创建了任务！"
    if s.status == "awaiting_confirmation":
        pending = jload(s.pending_json)
        print("  挂起原因:", pending.get("reason"), "| 工具:", pending.get("call", {}).get("name"))
        assert pending.get("reason") == "budget"
    else:
        # LLM 也可能先澄清/预估而未提交——同样零扣费，可接受
        msgs = db.scalars(select(Message).where(Message.session_id == s.id,
                                                Message.role == "assistant")).all()
        print("  LLM 未直接提交（先澄清/预估），最终回复:",
              (jload(msgs[-1].content_json).get("text", "") if msgs else "")[:120])
    assert p.spent_cents == 0


async def main():
    assert config.DASHSCOPE_API_KEY, "未注入 DASHSCOPE_API_KEY"
    _patch_registry()
    init_db()
    await phase1_provider()
    with session_scope() as db:
        await phase2_loop(db)
    with session_scope() as db:
        await phase3_budget_gate(db)
    print("SMOKE_OK：真实 API 链路正常，全程零生成扣费")


if __name__ == "__main__":
    asyncio.run(main())