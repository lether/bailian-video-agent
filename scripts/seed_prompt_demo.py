"""灌入 Mock 示例项目：零费用、不调用模型，没有真实生成时也能查看提示词页
（按场分组 / 引用图一行三张 / 生成预览 / 镜头状态）。

做法：复制「真实API创作实测」的故事、剧本与分镜提示词，配上占位设定图与占位片段后直接写库。
用法：.venv/bin/python scripts/seed_prompt_demo.py   → 输出直开链接；重复执行会重建同名项目
"""
import os
import shutil
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import delete, select  # noqa: E402

from backend import config  # noqa: E402
from backend.db import init_db, session_scope  # noqa: E402
from backend.models import (  # noqa: E402
    Asset, Brief, Message, Project, Script, Session, Shot, Storyboard, jdump,
)

NAME = "Mock示例 · 提示词预览"
SRC = "真实API创作实测"
NAMES = ["栓伯", "小满", "孩子", "邮递员", "灯塔底层", "塔顶灯室", "旧码头",
         "信封", "信纸", "煤油灯", "蜡笔画", "旅行袋"]


def purge(db):
    """清掉旧的同名示例项目（库记录 + 素材目录），不影响其他项目"""
    for old in db.scalars(select(Project).where(Project.name == NAME)).all():
        sbs = select(Storyboard.id).where(Storyboard.project_id == old.id)
        sess = select(Session.id).where(Session.project_id == old.id)
        db.execute(delete(Shot).where(Shot.storyboard_id.in_(sbs)))
        db.execute(delete(Message).where(Message.session_id.in_(sess)))
        for m in (Storyboard, Script, Brief, Asset, Session):
            db.execute(delete(m).where(m.project_id == old.id))
        db.execute(delete(Project).where(Project.id == old.id))
        shutil.rmtree(config.ASSETS_DIR / old.id, ignore_errors=True)


def main():
    init_db()
    with session_scope() as db:
        src = db.scalars(select(Project).where(Project.name.like(f"%{SRC}%"))).first()
        sb0 = src and db.scalars(select(Storyboard).where(Storyboard.project_id == src.id)
                                 .order_by(Storyboard.version.desc())).first()
        sc0 = src and db.scalars(select(Script).where(Script.project_id == src.id)
                                 .order_by(Script.created_at.desc())).first()
        br0 = src and db.scalars(select(Brief).where(Brief.project_id == src.id)
                                 .order_by(Brief.created_at.desc())).first()
        if not (sb0 and sc0 and br0):
            sys.exit(f"找不到来源项目「{SRC}」的故事/剧本/分镜，未灌入")
        src_shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb0.id).order_by(Shot.idx)).all()
        purge(db)

        p = Project(name=NAME, policy_json=jdump({"auto_mode": False}))
        db.add(p)
        db.flush()
        pid = p.id
        brief = Brief(project_id=pid, status="confirmed", content_json=br0.content_json)
        db.add(brief)
        db.flush()
        db.add(Script(project_id=pid, brief_id=brief.id, status="confirmed", content_json=sc0.content_json))
        sess = Session(project_id=pid, title="Mock 示例会话")
        db.add(sess)
        db.flush()
        db.add(Message(session_id=sess.id, role="assistant", content_json=jdump({"text":
            "这是离线灌入的 **Mock 示例项目**：故事、剧本与提示词复制自「真实API创作实测」，"
            "设定图与已生成片段是占位素材，全程没有调用模型。\n\n"
            "- 提示词页：3 场 14 镜按场分组，引用图一行三张\n"
            "- 镜头状态：检查通过 / 已完成 / 检查未过 / 失败重试 / 待生成 均有示例\n\n"
            "注意：示例项目挂在当前服务上，在这里点「生成」会走真实接口并产生费用。"})))

        # 占位素材：拷贝库内已有的生成图与 Mock 片段，放进示例项目自己的目录（删除示例不波及原素材）
        adir = config.ASSETS_DIR / pid
        adir.mkdir(parents=True, exist_ok=True)
        mock_png = sorted((config.DATA_DIR / "mock").glob("*.png"))
        pics = [a for a in db.scalars(select(Asset).where(
            Asset.kind == "image", Asset.source == "generated")).all()
            if a.thumb_path and Path(a.path).exists() and Path(a.thumb_path).exists()]
        clips = sorted((config.DATA_DIR / "mock").glob("*.mp4"))

        def put(kind, src_path, thumb_src, desc, tags):
            aid = uuid.uuid4().hex
            dst = adir / f"{aid}{Path(src_path).suffix}"
            shutil.copyfile(src_path, dst)
            thumb = adir / f"{aid}_thumb{Path(thumb_src).suffix}"
            shutil.copyfile(thumb_src, thumb)
            db.add(Asset(id=aid, project_id=pid, kind=kind, source="generated", path=str(dst),
                         thumb_path=str(thumb), description=desc, tags_json=jdump(tags),
                         meta_json=jdump({"duration_sec": 5} if kind == "video" else {})))
            db.flush()
            return aid

        imgs = [put("image", pics[i % len(pics)].path, pics[i % len(pics)].thumb_path, NAMES[i],
                    ["角色", "定妆照"] if i < 4 else ["场景", "锚点"] if i < 7 else ["道具"])
                for i in range(len(NAMES))]
        vid = [put("video", c, mock_png[0], f"镜 {k + 1:02d} 占位片段", [])
               for k, c in enumerate(clips[:6])]

        spec = {**__import__("json").loads(sb0.spec_json), "anchors": [imgs[0]]}
        sb = Storyboard(project_id=pid, version=1, status="confirmed", spec_json=jdump(spec))
        db.add(sb)
        db.flush()
        done, k = {0, 1, 2, 3, 7, 8}, 0
        for i, s in enumerate(src_shots):
            refs = list(dict.fromkeys(imgs[:2 + (i * 5) % 6] + [imgs[0]]))   # 2–7 张：看一行三张的换排
            if i in done:
                status, chosen, k = "done", vid[k], k + 1
                review = {"pass": i != 1, "issues": [] if i != 1 else ["关键信息被遮挡"], "asset_id": chosen}
                review = {} if i == 2 else review
            elif i == 4:
                status, chosen, review = "failed", None, {}
            else:
                status, chosen, review = "pending", None, {}
            db.add(Shot(storyboard_id=sb.id, idx=i, prompt=s.prompt, refs_json=jdump(refs),
                        params_json=s.params_json, chosen_asset_id=chosen, status=status,
                        attempts=1 if i in done or i == 4 else 0, last_review_json=jdump(review)))
    base = os.environ.get("BV_BASE", "http://127.0.0.1:8765").rstrip("/")
    print(f"已创建「{NAME}」：{len(src_shots)} 镜 · {len(imgs)} 张占位设定图 · {len(vid)} 个占位片段")
    print(f"打开：{base}/?pid={pid}&view=prompt")


if __name__ == "__main__":
    main()
