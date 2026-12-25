/* 素材视图（S3 设定资产）：全片色调 / 角色 / 地点场景 / 道具 / 设定锚点 / 其他图片 + 音频；
   点卡片打开素材工作台（图片精修）或预览；资产 Worker 写提示词期间顶部挂一张直播卡 */
import { useMemo, useRef, type ChangeEvent, type MouseEvent, type ReactNode, type SyntheticEvent } from "react";
import { openAssetEditor } from "../assetEditor";
import { audioSourceText } from "../assetModel";
import { assetGroups } from "../promptModel";
import { uploadAsset } from "../project";
import { store } from "../state";
import { useStore } from "../store";
import { shortId } from "../util";

const ACCEPT = ".jpg,.jpeg,.png,.webp,.mp4,.mov,.webm,.mp3,.wav,.m4a";

export function AssetsView() {
  const on = useStore(store, (s) => s.view === "assets");
  const assets = useStore(store, (s) => s.assets);
  const query = useStore(store, (s) => s.assetQuery);
  const script = useStore(store, (s) => s.script);
  const sb = useStore(store, (s) => s.sb);
  const live = useStore(store, (s) => s.assetLive);
  const g = useMemo(() => assetGroups(assets, query, script, sb), [assets, query, script, sb]);
  const fileRef = useRef<HTMLInputElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const spec = (sb && sb.spec) || {};
  const tone = g.tones.length ? g.tones[0].tone_note || g.tones[0].description || "" : "";

  const pickFiles = () => fileRef.current && fileRef.current.click();
  const onFiles = (e: ChangeEvent<HTMLInputElement>) => {
    for (const f of Array.from(e.target.files || [])) uploadAsset(f);
    e.target.value = "";
  };
  // 同一时间只播一段音频：点另一张卡片的播放，先暂停其余的
  const onAudioPlay = (e: SyntheticEvent<HTMLAudioElement>) => {
    const au = e.currentTarget;
    boxRef.current
      ?.querySelectorAll(".acard audio")
      .forEach((o) => {
        if (o !== au) (o as HTMLAudioElement).pause();
      });
  };

  return (
    <div id="v-assets" className={"view" + (on ? " on" : "")}>
      <div className="mat-scroll">
        <div className="search">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <circle cx="11" cy="11" r="7" />
            <path d="m20 20-3.5-3.5" />
          </svg>
          <input id="asset-search" placeholder="搜索素材..." onChange={(e) => store.set({ assetQuery: e.target.value.trim() })} />
          <button className="addbtn" id="btn-upload" onClick={pickFiles}>
            ⬆ 上传素材
          </button>
          <input type="file" id="upload-input" hidden multiple accept={ACCEPT} ref={fileRef} onChange={onFiles} />
        </div>
        <div id="asset-sections" ref={boxRef}>
          {live ? <AssetLive live={live} /> : null}
          {spec.style ? (
            <div className="msec">
              <div className="msec-h">🎨 风格</div>
              <div className="stylechip">
                <span className="sw"></span>
                <span>
                  <span className="nm">全局风格 · 逐字注入每镜</span>
                  <br />
                  <span className="ds">{spec.style}</span>
                </span>
              </div>
            </div>
          ) : null}
          {/* 素材按入库时间倒序：tones[0] 即当前生效的色调卡（重新生成后新卡自动接替，旧卡留作对比） */}
          <Section
            icon="🌈"
            title="全片色调"
            items={g.tones}
            lock={(a, i) => (i === 0 ? "当前色彩基准 · 场景图以此为准" : "历史色调卡")}
            extra={tone ? <div className="charblock">{"色调说明 · 逐字注入场景图与每镜提示词\n" + tone}</div> : null}
          />
          <Section
            icon="👤"
            title="角色"
            items={g.chars}
            lock={() => "身份锁 · 逐字注入"}
            extra={spec.characters ? <div className="charblock">{"身份锁逐字块\n" + spec.characters}</div> : null}
          />
          <Section icon="📍" title="地点 / 场景" items={g.scenes} />
          <Section
            icon="📦"
            title="道具"
            items={g.props}
            lock={(a) => (g.anchorIds.has(a.id) || (a.tags || []).some((t: string) => /锚点/.test(t)) ? "跨场景锚点" : "")}
          />
          {g.anchors.length ? <Section icon="🧷" title="设定锚点" items={g.anchors} lock={() => "跨场景锚点"} /> : null}
          {g.others.length ? <Section icon="🗂" title="其他图片" items={g.others} /> : null}
          {/* 音频（音色样本 / 上传的语音、配乐）常驻一栏：角色语音面板里生成的音色样本和上传的音频都存放在这里 */}
          <div className="msec">
            <div className="msec-h">
              🎵 音频 <span className="cnt">{g.audios.length}</span>
            </div>
            <div className={g.audios.length ? "acards" : ""}>
              {g.audios.map((a) => (
                <div className="acard" key={a.id}>
                  <div className="ahead">
                    <span className="aico">🎵</span>
                    <span className="ainf">
                      <b title={a.description || ""}>{a.description || shortId(a.id)}</b>
                      <small>{[audioSourceText(a), a.duration_sec ? a.duration_sec.toFixed(1) + "s" : ""].filter(Boolean).join(" · ")}</small>
                    </span>
                  </div>
                  <audio src={`/api/assets/${a.id}/file`} controls preload="none" onPlay={onAudioPlay} />
                </div>
              ))}
              {g.audios.length ? null : (
                <div className="au-empty">{query ? "没有匹配的音频" : "还没有音频 · 生成的音色样本、上传的语音或配乐都会存放在这里"}</div>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

/* 素材直播卡：提示词边写边显示 → 工具执行完转出图占位（图片入库后让位给真实卡片） */
function AssetLive({ live }: { live: any }) {
  const waiting = !!live.waiting;
  return (
    <div id="asset-live" className="msec asset-live">
      <div className="msec-h">
        <span className="live-dot"></span>
        {waiting ? "素材生成中" : "正在生成素材"}
        <span className="cnt">{waiting ? "已提交，图片完成后自动入库" : "提示词边写边显示"}</span>
      </div>
      <div className="m_cards">
        <div className={"mcard live-card" + (waiting ? " waiting" : "")}>
          <div className="ph">
            <span className="live-dot"></span>
            <span>{waiting ? "出图中…" : "提示词生成中…"}</span>
          </div>
          <div className="inf">
            <div className="nm">{live.name || (waiting ? "新素材" : "起笔中…")}</div>
            <div className="ds">{live.prompt || ""}</div>
          </div>
        </div>
      </div>
    </div>
  );
}

interface SectionProps {
  icon: string;
  title: string;
  items: any[];
  lock?: (a: any, i: number) => string;
  extra?: ReactNode;
}

function Section({ icon, title, items, lock, extra }: SectionProps) {
  const open = (e: MouseEvent<HTMLDivElement>) => {
    const aid = (e.currentTarget as HTMLElement).dataset.aid;
    if (aid) openAssetEditor(aid);
  };
  return (
    <div className="msec">
      <div className="msec-h">
        {icon} {title} <span className="cnt">{items.length}</span>
      </div>
      {extra}
      <div className="m_cards">
        {items.length
          ? items.map((a, i) => (
              <div className="mcard" data-aid={a.id} key={a.id} onClick={open}>
                <div className="ph">{a.has_thumb ? <img loading="lazy" src={`/api/assets/${a.id}/file?thumb=true`} alt="" /> : "🖼"}</div>
                <div className="inf">
                  <div className="nm">{a.description || shortId(a.id)}</div>
                  <div className="ds">{(a.tags || []).join(" · ") || a.source}</div>
                  {lock && lock(a, i) ? <span className="lock">{lock(a, i)}</span> : null}
                </div>
              </div>
            ))
          : null}
        {items.length ? null : (
          <div className="emptybox">
            <span className="t">暂无素材 · 生成或上传后自动入库</span>
            <button className="addbtn" data-upload onClick={pickUpload}>
              ＋ 添加素材
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

/* 分组里的「添加素材」：触发素材视图顶部的文件选择框 */
function pickUpload() {
  const el = document.getElementById("upload-input") as HTMLInputElement | null;
  if (el) el.click();
}
