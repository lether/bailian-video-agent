"""设定图按需引用：分镜 anchors 只登记全片设定图，逐镜只带用得上的那几张。

旧实现把 anchors 整批绑到每一条分镜：提示词先于素材出完时落库的分镜，每一镜都带着当时可见的全部设定图，
不出镜的角色、不在场的场景也进了参考图。现在设定图按「名字出现在本镜提示词正文」自动附带，判定口径与
角色固定音色一致（tools.generation.auto_voice_refs）：

- 角色设定图（meta.sheet）按角色名：取生成时记下的 meta.character（generate_image 传 character）；
  旧设定图没记角色名时，用剧本 manifest 的角色名在素材描述 / 标签 / 出图提示词里对上的那一个；
- anchors 里的其他设定图（场景锚点图、道具图等）按素材描述的首段（场景地点名 / 道具名）；
  场景图描述里写到了剧本 manifest 的某个场景名时，直接用那个场景名（描述常是带修饰的长句，逐字命中不了）。

自动附带的设定图排在逐镜显式 refs 之后（显式 refs 的 @图N 编号不受影响），多张之间按 anchors 登记顺序——
提示词师按这个顺序数本镜用到的那几张，就能在正文里写对 @图N；也不写回逐镜 refs_json：
素材晚于分镜归档时（提示词先于素材出完），下一次展示 / 生成自动带上，不用改稿。
候选 = anchors 登记的设定图 ∪ 项目里全部角色设定图（后归档的设定图即使没登记也按角色名附带）。
"""
from __future__ import annotations

import re

from sqlalchemy import select

from ..models import ARCHIVED, Asset, Script, Task, jload

# 素材描述首段的分隔符：场景地点名 / 道具名约定写在描述开头，其后是补充说明
_SEG_SPLIT = re.compile(r"[｜|，,。；;、\n（）()：:]")
# 描述开头的类别标签（「场景锚点图：海边码头」「道具图：青铜古剑」）：取名字前去掉，免得「场景」二字成了名字
_LABEL_RE = re.compile(r"^(?:全片)?(?:场景(?:锚点)?图?|道具图?|定妆照|角色设定图|设定图|参考图)[:：\s]+")
MIN_NAME = 2    # 单字名（如「家」）在正文里太容易误中，不作自动附带的名字
MAX_NAME = 30   # 描述首段过长（整句说明）时视为没有可对的名字：这种设定图由提示词师逐镜显式引用


def _is_sheet(a: Asset) -> bool:
    return bool(jload(a.meta_json).get("sheet"))


def first_segment(text) -> str:
    """素材描述的首段：资产管理员的约定是场景锚点图 description 写场景地点名。"""
    for part in _SEG_SPLIT.split(_LABEL_RE.sub("", str(text or "").strip())):
        seg = part.strip()
        if seg:
            return seg
    return ""


def manifest_names(db, project, key: str) -> list[str]:
    """最新剧本 manifest 里的一类名字（字符串或含 name 的对象）：characters 角色名 / scenes 场景名。"""
    out: list[str] = []
    s = db.scalars(select(Script).where(Script.project_id == project.id)
                   .order_by(Script.created_at.desc()).limit(1)).first()
    mf = (jload(s.content_json).get("manifest") or {}) if s is not None else {}
    items = mf.get(key) if isinstance(mf, dict) else None
    for it in items or []:
        name = it.get("name") if isinstance(it, dict) else it
        name = str(name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def character_names(db, project) -> list[str]:
    """角色名：最新剧本 manifest 的 characters ∪ 已绑定音色的角色名。"""
    out = manifest_names(db, project, "characters")
    for name in (jload(project.voices_json, {}) or {}):
        if name and name not in out:
            out.append(name)
    return out


class DesignRefs:
    """一个项目（或一份分镜）的设定图索引：展示、生成与自检检测共用同一份按需附带判定。"""

    def __init__(self, db, project, anchors=()):
        self.db = db
        self.names = character_names(db, project)
        self.scenes = manifest_names(db, project, "scenes")
        registered = [str(x) for x in dict.fromkeys(anchors or []) if x]
        reg = set(registered)
        found: dict[str, Asset] = {}
        for a in db.scalars(select(Asset).where(Asset.project_id == project.id, Asset.kind == "image")
                            .order_by(Asset.created_at, Asset.id)).all():
            if (a.id in reg or _is_sheet(a)) and not jload(a.meta_json).get("tone_card"):
                found[a.id] = a
        # 遍历顺序即附带后的 @图N 顺序：anchors 登记的按登记先后（提示词师按这个顺序数本镜用到的那几张），
        # 没登记的后归档角色设定图按入库先后排在最后
        self.assets: dict[str, Asset] = {aid: found[aid] for aid in registered if aid in found}
        self.assets.update(found)
        self._names: dict[str, str] = {}

    def name_of(self, asset_id) -> str:
        """设定图对应的名字（角色名 / 场景地点名 / 道具名）；对不上返回空串。"""
        if asset_id not in self._names:
            a = self.assets.get(asset_id)
            if a is None:
                name = ""
            elif _is_sheet(a):
                name = self._sheet_name(a)
            else:
                name = self._scene_name(a) or first_segment(a.description)
            self._names[asset_id] = name[:MAX_NAME]
        return self._names[asset_id]

    def _sheet_name(self, a: Asset) -> str:
        """角色设定图的角色名：生成时记的 meta.character 优先；没记的旧设定图用剧本角色名在描述 / 标签 /
        出图提示词里对（多个名字都出现时取最长的：「小美妈妈」与「小美」同时出现归「小美妈妈」）。"""
        meta = jload(a.meta_json)
        name = str(meta.get("character") or "").strip()
        if name:
            return name
        hay = f"{a.description or ''} {' '.join(str(t) for t in jload(a.tags_json, []))}"
        t = self.db.get(Task, meta.get("task_id")) if meta.get("task_id") else None
        if t is not None:
            hay = f"{hay} {jload(t.params_json).get('raw_prompt') or ''}"
        hits = [n for n in self.names if n in hay]
        return max(hits, key=len) if hits else ""

    def _scene_name(self, a: Asset) -> str:
        """场景锚点图的地名：打了「场景」标签且描述里写到了剧本 manifest 的某个场景名时，用那个场景名
        （描述常是「傍晚的废弃工厂，锈蚀铁架…」这样的长句，按首段逐字命中不了）；没对上返回空串。"""
        tags = [str(t) for t in jload(a.tags_json, [])]
        if not any("场景" in t for t in tags):
            return ""
        hay = f"{a.description or ''} {' '.join(tags)}"
        hits = [n for n in self.scenes if n in hay]
        return max(hits, key=len) if hits else ""

    def auto_for(self, prompt) -> list[str]:
        """本镜提示词正文命中名字的设定图（按 anchors 登记顺序，未登记的按入库先后；同一名字有多张取最新一张；
        长名字命中时不再附带被它包含的短名字：「小美妈妈」出镜不带「小美」的设定图）。"""
        body = str(prompt or "")
        hit: dict[str, str] = {}   # 名字 → 最新的一张（角色重出设定图后的新旧两版同名，只带后出的那版，与登记顺序无关）
        for aid, a in self.assets.items():
            name = self.name_of(aid)
            if len(name) >= MIN_NAME and name in body:
                cur = hit.get(name)
                if cur is None or (a.created_at or 0, a.id) > (self.assets[cur].created_at or 0, cur):
                    hit[name] = aid
        keep = [n for n in hit if not any(n != m and n in m for m in hit)]
        chosen = {hit[n] for n in keep}
        return [aid for aid in self.assets if aid in chosen]

    def with_auto(self, refs, prompt) -> list[str]:
        """逐镜引用 = 显式 refs（数组顺序即提示词里的 @图N）+ 自动附带的设定图；已在显式 refs 里的不重复、不换位。"""
        return list(dict.fromkeys([str(r) for r in (refs or []) if r] + self.auto_for(prompt)))


# ---- 素材换版（素材工作台重出一张图）----
# 版本关系只记在出图任务参数里（parent_asset_id → 归档产物），素材本身不带版本字段；
# 分镜绑定（anchors 与逐镜显式 refs）由归档时的新版本接管（engine.worker.rebind_versions）

def version_links(db, project_id) -> list[tuple[str, str]]:
    """换版关系 [(被编辑的旧版, 新版本)]，按出图先后。"""
    out = []
    for t in db.scalars(select(Task).where(Task.project_id == project_id, Task.status == ARCHIVED)
                        .order_by(Task.created_at, Task.id)).all():
        old = jload(t.params_json).get("parent_asset_id")
        if old and t.result_asset_id and old != t.result_asset_id:
            out.append((old, t.result_asset_id))
    return out


def version_family(links, asset_id) -> set[str]:
    """同一张图的全部版本：沿换版关系找连通——多级换版 v1→v2→v3，以及退回旧版再重出的兄弟版本。"""
    fam = {asset_id}
    growing = True
    while growing:   # 旧版可能排在其后代之后才归档（退回 v1 重出），一遍连不完就再来一遍
        growing = False
        for old, new in links:
            if (old in fam or new in fam) and not (old in fam and new in fam):
                fam |= {old, new}
                growing = True
    return fam


def latest_versions(db, project_id) -> dict[str, str]:
    """{被换版取代的旧版 ID: 同一张图的最新一版 ID}；没有换版返回空。
    各版本取入库最晚的一版为准——与角色设定图按名字附带时「同名取最新」、素材库每条版本链只列最新一版同一口径。"""
    links = version_links(db, project_id)
    newer: dict[str, str] = {}
    seen: set[str] = set()
    for old, _ in links:
        if old in seen:
            continue
        fam = version_family(links, old)
        seen |= fam
        alive = [a for a in (db.get(Asset, i) for i in fam) if a is not None]
        if len(alive) > 1:
            newest = max(alive, key=lambda a: (a.created_at or 0, a.id))
            newer.update({a.id: newest.id for a in alive if a.id != newest.id})
    return newer
