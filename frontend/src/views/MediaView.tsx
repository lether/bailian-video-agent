/* 媒体视图（产物库）：左侧分组目录（镜头 / 角色 / 场景 / 其他）+ 右侧分组网格，按类型筛选 */
import { useMemo, useRef } from "react";
import { adTime } from "../assetEditor";
import { assetThumb } from "../assetModel";
import { KIND_LABEL, mediaGroups } from "../promptModel";
import { openPreview } from "../preview";
import { store } from "../state";
import { useStore } from "../store";
import { shortId } from "../util";
import { Toc } from "../ui/Toc";

const FILTERS: [string, string][] = [
  ["", "全部"],
  ["image", "图片"],
  ["video", "视频"],
  ["audio", "音频"],
];

export function MediaView() {
  const on = useStore(store, (s) => s.view === "media");
  const kind = useStore(store, (s) => s.mediaKind);
  const assets = useStore(store, (s) => s.assets);
  const sb = useStore(store, (s) => s.sb);
  const tasks = useStore(store, (s) => s.tasks);
  const script = useStore(store, (s) => s.script);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const list = useMemo(() => assets.filter((a) => !kind || a.kind === kind), [assets, kind]);
  const groups = useMemo(() => mediaGroups(list, sb, tasks, script), [list, sb, tasks, script]);
  const picked = useMemo(() => new Set(((sb && sb.shots) || []).map((s: any) => s.chosen_asset_id).filter(Boolean)), [sb]);

  const pickKind = (k: string) => {
    store.set({ mediaKind: k });
    if (scrollRef.current) scrollRef.current.scrollTop = 0; // 换筛选后分组重排：从顶部看起
  };

  const tile = (a: any) => {
    const visual = a.kind !== "audio" && a.has_thumb;
    const icon = a.kind === "video" ? "🎬" : a.kind === "image" ? "🖼" : "🎵";
    return (
      <div className="mtile" data-aid={a.id} title={a.description || shortId(a.id)} key={a.id} onClick={() => openPreview(a.id)}>
        <div className="ph">
          {visual ? <img loading="lazy" src={assetThumb(a) || ""} alt="" /> : icon}
          {a.duration_sec ? <span className="dur">{a.duration_sec.toFixed(1)}s</span> : null}
        </div>
        <div className="inf">
          <span className="nm">{a.description || shortId(a.id)}</span>
          <span className="mt">
            <span className="kind">{KIND_LABEL[a.kind] || a.kind}</span>
            {picked.has(a.id) ? <span className="pick">已选片</span> : null}
            <span className="dt">{adTime(a.created_at)}</span>
          </span>
        </div>
      </div>
    );
  };

  return (
    <div id="v-media" className={"view" + (on ? " on" : "")}>
      <div className="media-top">
        <span className="n" id="media-count">
          {list.length} 个
        </span>
        <span className="spacer"></span>
        <span className="filters" id="media-filters">
          {FILTERS.map(([k, label]) => (
            <button className={"fbtn" + (kind === k ? " on" : "")} data-kind={k} key={k} onClick={() => pickKind(k)}>
              {label}
            </button>
          ))}
        </span>
      </div>
      <div className="story-wrap">
        <Toc
          id="media-toc"
          className="media-toc"
          head={`分组 · ${groups.length} 组`}
          items={groups.map((g) => ({ n: "", t: g.title, title: g.title, st: { cls: "wait", label: String(g.items.length) } }))}
          targetId={(k) => "media-grp-" + k}
          scrollRef={scrollRef}
          active={on}
        />
        <div className="media-scroll" id="media-body" ref={scrollRef}>
          {groups.length ? (
            groups.map((g, k) => (
              <div className="mgrp" id={"media-grp-" + k} key={g.key}>
                <div className="mgrp-h">
                  <span>{g.title}</span>
                  {g.kind === "char" || g.kind === "scene" ? <span className="k">{g.kind === "char" ? "角色" : "场景"}</span> : null}
                  <span className="c">{g.items.length} 个</span>
                </div>
                <div className="media-grid">{g.items.map(tile)}</div>
              </div>
            ))
          ) : (
            <div className="media-empty">
              <span className="t">暂无媒体</span>
              <span className="s">{assets.length ? "当前筛选下没有媒体" : "生成的媒体将会出现在这里"}</span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
