/* 提示词视图（S4 分镜提示词 / S6 生成）：唯一的镜头视图。按场分组逐镜审阅，提示词框常驻可直接改；
   提及与引用着色，带参考图的提及可悬停预览；@音频N 悬停浮出这段声音的说明、点击试听；创作直播期间由只读的实时草稿接管 */
import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type FocusEvent, type KeyboardEvent, type MouseEvent, type RefObject } from "react";
import { assetName, manifestNames, shotStatus } from "../assetModel";
import { toggleAdAudio } from "../assetEditor";
import { confirmArtifact } from "../confirmArtifact";
import type { LiveShot } from "../live";
import { audioChipName, boardMentions, fmtTC, pad2, promptScenes, refClass, richPromptHtml, type PromptGroup } from "../promptModel";
import { savePromptDesc } from "../prompt";
import { openPreview, openTaskError } from "../preview";
import { store } from "../state";
import { useStore } from "../store";
import { HBar } from "../ui/HBar";
import { mcPopHide, mcPopHideSoon, mcPopShow } from "../ui/McPop";
import { Toc, type TocItem } from "../ui/Toc";
import { useStickBottom } from "../ui/useStick";
import { shortId, yuan } from "../util";

type ScrollRef = RefObject<HTMLDivElement | null>;
const NO_ASSETS: any[] = [];

const PW_TOP =
  "提示词 · 据剧本设计每一镜的景别、运镜与时长，写成符合 HappyWan 标准、可直接生成的镜头提示词 · 全局风格与身份锁逐字注入每镜 · 按场分组、逐镜审阅后确认进入生成";

export function PromptView() {
  const on = useStore(store, (s) => s.view === "prompt");
  const live = useStore(store, (s) => s.promptLive);
  const edit = useStore(store, (s) => s.promptEdit);
  const has = useStore(store, (s) => !!(s.sb && s.sb.shots && s.sb.shots.length));
  const scrollRef = useRef<HTMLDivElement | null>(null);
  // 直播接管时清掉可能残留的「编辑中」标记（编辑框被卸载不会再触发失焦）
  useEffect(() => {
    if (live && store.get().promptEdit !== null) store.set({ promptEdit: null });
  }, [live]);
  const showLive = !!live && edit === null;

  return (
    <div id="v-prompt" className={"view" + (on ? " on" : "")}>
      <div className="pw-top">{PW_TOP}</div>
      <div className="story-wrap">
        {showLive || !has ? <aside id="prompt-toc" className="story-toc slim hidden" /> : <PromptToc scrollRef={scrollRef} active={on} />}
        <div className="board-main">
          <div className="sb-hscroll" id="pw-hscroll">
            <div className="sb-inner pw-inner">
              <div className="pw-scroll" id="prompt-list" ref={scrollRef}>
                {showLive ? <PromptLiveBody scrollRef={scrollRef} /> : <PromptBody />}
              </div>
            </div>
          </div>
          <HBar id="pw-hbar" forId="pw-hscroll" dep={showLive ? "live" : has ? "rows" : "empty"} />
        </div>
      </div>
    </div>
  );
}

/* 左侧目录：按场定位（一场多镜只列一场，角标 = 该场已完成镜数）；无场可对应时退回逐镜 + 状态角标 */
function PromptToc({ scrollRef, active }: { scrollRef: ScrollRef; active: boolean }) {
  const sb = useStore(store, (s) => s.sb);
  const script = useStore(store, (s) => s.script);
  const groups = useMemo(() => promptScenes((sb && sb.shots) || NO_ASSETS, script), [sb, script]);
  if (!sb || !sb.shots || !sb.shots.length) return null;
  const grouped = groups.some((g) => g.si !== null);
  let items: TocItem[];
  if (grouped) {
    items = groups.map((g) => {
      const list = g.idx.map((i) => sb.shots[i]);
      const nd = list.filter((s) => s.status === "done").length;
      const cls = list.some((s) => s.status === "failed") ? "rej" : list.some((s) => s.status === "generating") ? "gen" : nd === list.length ? "ok" : "wait";
      return {
        n: g.si === null ? "--" : pad2(g.si + 1),
        t: g.si === null ? "未关联场次" : g.name || `场景 ${g.si + 1}`,
        st: { cls, label: `${nd}/${list.length}` },
      };
    });
  } else {
    items = sb.shots.map((s: any) => {
      const [cls, label] = shotStatus(s);
      return { n: pad2(s.idx + 1), t: s.prompt || `镜 ${s.idx + 1}`, st: { cls, label } };
    });
  }
  return (
    <Toc
      id="prompt-toc"
      className="slim"
      head={grouped ? `目录 · ${groups.length} 场` : `目录 · ${sb.shots.length} 镜`}
      items={items}
      targetId={grouped ? (k) => "pw-scene-" + k : (k) => "pw-row-" + k}
      scrollRef={scrollRef}
      active={active}
    />
  );
}

/* ---------- 正式视图（落库后的事实） ---------- */
function PromptBody() {
  const sb = useStore(store, (s) => s.sb);
  const brief = useStore(store, (s) => s.brief);
  const script = useStore(store, (s) => s.script);
  const assets = useStore(store, (s) => s.assets);
  const voices = useStore(store, (s) => s.voices || {});
  const tasks = useStore(store, (s) => s.tasks);
  const adAudioId = useStore(store, (s) => s.adAudioId); // 引用音频列里正在试听的音频
  const mentions = useMemo(() => boardMentions(assets, script), [assets, script]);
  const groups = useMemo(() => promptScenes((sb && sb.shots) || NO_ASSETS, script), [sb, script]);
  // 失败可追溯：每个镜头最近一次带错误码的任务（tasks 已按时间倒序）
  const failed = useMemo(() => {
    const m = new Map<string, any>();
    for (const t of tasks) if (t.shot_id && t.error_code && !m.has(t.shot_id)) m.set(t.shot_id, t);
    return m;
  }, [tasks]);

  if (!sb || !sb.shots || !sb.shots.length) {
    return (
      <div className="view-empty">
        <span className="circ">✦</span>
        <span className="t">暂无分镜提示词</span>
        <span>
          确认剧本后，提示词师把连续的剧本镜头组织成一段段可直接生成的分镜（尽量组织到 45 秒一条，条内写清每个镜头的景别、运镜与时长），已绑定音色的角色随提示词带上音色参考；
          <br />
          逐条在这里审阅、直接修改，确认整份分镜后进入生成。单镜直接生成的提示词在对话中确认即可。
        </span>
      </div>
    );
  }

  const done = sb.shots.filter((s: any) => s.status === "done").length;
  // 陈旧角标：分镜已确认但上游故事/剧本又回到草稿 → 提示重走确认链；剧本改稿后分镜被标记 stale 并回草稿
  const staleUp = sb.status !== "draft" && ((brief && brief.status !== "confirmed") || (script && script.status !== "confirmed"));
  const specStale = !!(sb.spec && sb.spec.stale);
  const pstatCls = sb.status === "draft" ? (specStale ? "warn" : "draft") : staleUp ? "warn" : "ok";
  const pstatText = sb.status === "draft" ? (specStale ? "草稿 · 剧本已改稿" : "草稿") : staleUp ? "已确认 · 上游已改" : "已确认";
  const grouped = groups.some((g) => g.si !== null);
  const sceneOf: (PromptGroup | undefined)[] = [];
  groups.forEach((g) => g.idx.forEach((i) => (sceneOf[i] = g)));
  let acc = 0;
  const times = sb.shots.map((s: any) => {
    const d = (s.params && s.params.duration) || 0;
    const t = { start: fmtTC(acc), end: fmtTC(acc + d), dur: d };
    acc += d;
    return t;
  });

  const row = (s: any, i: number) => {
    const t = times[i];
    const [cls, label] = shotStatus(s);
    // 引用 = 本镜生成所依据的素材图：缩略图芯片按素材类型着色环+角标，点击开预览；
    // 按需附带的设定图（auto_refs）不在逐镜引用里，加角点标记区分
    const autoRefs = new Set<string>(s.auto_refs || []);
    const refs = (s.refs || []).map((id: string) => {
      const rc = refClass(assets, id);
      const name = assetName(assets, id);
      const auto = autoRefs.has(id);
      return (
        <button
          className={"refchip " + rc.cls + (auto ? " auto" : "")}
          data-aid={id}
          title={auto ? `${name} · 按需自动附带：提示词正文提到了对应的角色 / 场景，生成这一镜时才带上` : name}
          key={id}
          onClick={() => openPreview(id)}
        >
          <span className="rc-img">
            <img loading="lazy" src={`/api/assets/${id}/file?thumb=true`} alt="" />
            <i className="rc-b">{rc.icon}</i>
          </span>
          <span>{name.slice(0, 10)}</span>
        </button>
      );
    });
    // 引用音频 = 手写 / 上次生成实际用到的音频 + 项目角色固定音色（生成时附带声音样本）：点击试听、再点暂停
    // （与角色卡、对话里的试听条共用一个播放实例）
    const achip = (id: string, name: string, tip: string, k: string) => (
      <button
        className={"achip" + (adAudioId === id ? " on" : "")}
        data-aid={id}
        title={tip}
        key={k}
        onClick={() => toggleAdAudio(id)}
      >
        {adAudioId === id ? "❚❚" : "♪"}
        <span>{name}</span>
      </button>
    );
    const arefs = (s.audio_refs || [])
      .map((id: string) => achip(id, audioChipName(assets, id), `${assetName(assets, id)} · 点击试听，再点暂停`, "a" + id))
      .concat(
        (s.voice_refs || []).map((v: any) =>
          achip(
            v.asset_id,
            v.character,
            `${v.character}的固定音色 · 角色外观绑定后音色参考句里的 @音频${v.num}，只借用音色；点击试听，再点暂停`,
            "v" + v.asset_id,
          ),
        ),
      // 提示词里出现了、却还没绑定音色的剧本角色：点明缺什么（绑定后提示词自动带上 TA 的音色参考）
      manifestNames(script, "characters")
        .filter((n) => (s.prompt || "").includes(n) && !voices[n])
        .map((n) => (
          <span
            className="achip novoice"
            key={"n" + n}
            title={`${n} 还没有绑定音色：在素材面板的角色卡里生成或上传一段音色样本并绑定后，这条提示词会自动带上 TA 的音色参考`}
          >
            ♪<span>{n} · 未绑定音色</span>
          </span>
        )),
    );
    // 框下说明：音色参考句是系统按角色音色绑定写进提示词素材绑定块、紧跟角色外观绑定行的，换音色后提示词随之更新
    const vnote = (s.voice_refs || []).length ? (
      <span className="vnote" title={"已写在角色外观绑定之后：\n" + (s.voice_note || "")}>
        音色参考：{s.voice_refs.map((v: any) => `${v.character} @音频${v.num}`).join("、")} · 已写入提示词，生成时附带声音样本
      </span>
    ) : null;
    const pv = s.chosen_asset_id ? (
      <img loading="lazy" src={`/api/assets/${s.chosen_asset_id}/file?thumb=true`} alt="" />
    ) : s.status === "generating" ? (
      "⏳"
    ) : (
      "🎬"
    );
    const failedTask = s.status !== "done" ? failed.get(s.shot_id) : null;
    const errBadge = failedTask ? (
      <button className="errbadge" title="查看失败详情" onClick={() => openTaskError(failedTask.task_id)}>
        ⚠ {failedTask.error_code}
      </button>
    ) : null;
    // 文字框下的小字 = 本镜所属的场名（对不上剧本镜头时如实提示）；一条覆盖多个剧本镜头时标出区间
    const g = sceneOf[i];
    const b0 = s.params ? s.params.beat_idx : null;
    const b1 = s.params ? s.params.beat_idx_end : null;
    const span = Number.isInteger(b0) && Number.isInteger(b1) && b1 > b0 ? ` · 覆盖剧本镜头 ${b0 + 1}–${b1 + 1}` : "";
    const meta = (g && g.si !== null ? g.name || `场景 ${g.si + 1}` : "未关联场次") + span;
    return (
      <div className="sb-row pw-row" id={"pw-row-" + i} key={i}>
        <span className="bd pw-left">
          <span className="bd-h">片段 · 时间</span>
          <span className="idx">
            <span className="num">{pad2(s.idx + 1)}</span>
            <span className="dur">{t.dur || "?"} 秒</span>
            <span className="tm">
              <span>{t.start}</span>
              <span className="sep">▼</span>
              <span>{t.end}</span>
            </span>
          </span>
        </span>
        <div className="desc">
          <span className="bd-h">提示词（可直接生成）</span>
          <RichEdit i={i} html={richPromptHtml(s.prompt, mentions, s.refs || [], assets, s.audio_order || null)} />
          <span className="meta">
            {meta}
            {errBadge}
            {vnote}
          </span>
        </div>
        <span className="pw-right">
          <span className="bd">
            <span className="bd-h">引用素材</span>
            <span className="refs">{refs.length ? refs : <span className="noref">—</span>}</span>
          </span>
          <span className="bd">
            <span className="bd-h">引用音频</span>
            <span className="refs arefs">{arefs.length ? arefs : <span className="noref">—</span>}</span>
          </span>
          <span className="bd">
            <span className="bd-h">预览</span>
            <span className="pv" data-aid={s.chosen_asset_id || ""} onClick={() => s.chosen_asset_id && openPreview(s.chosen_asset_id)}>
              {pv}
              <span className={"st " + cls}>{label}</span>
            </span>
          </span>
        </span>
      </div>
    );
  };

  const sceneHead = (g: PromptGroup) => {
    const t0 = times[g.idx[0]];
    const t1 = times[g.idx[g.idx.length - 1]];
    return (
      <div className="pw-scene-h">
        <b>{g.si === null ? "其他" : `场景 ${g.si + 1}`}</b>
        <span className="pw-scene-name">{g.si === null ? "未关联场次" : g.name || `场景 ${g.si + 1}`}</span>
        <span className="pw-scene-meta">
          {g.idx.length} 镜 · {t0.start}–{t1.end}
          {g.si === null ? " · 未对应到当前剧本的场" : ""}
        </span>
      </div>
    );
  };

  return (
    <>
      <div className="sb-bar">
        <b>{sb.title || "分镜"} v{sb.version}</b>
        <span className={"pstat " + pstatCls}>{pstatText}</span>
        <span>
          {done}/{sb.shots.length} 完成 ·{" "}
          <span title="按单价表估算并含 10% 余量，仅作报价参考；实际记账按单价表（不含余量）">预估 {yuan(sb.est_total_cents)}（含余量）</span>
        </span>
        <span className="spacer"></span>
        {sb.status === "draft" ? (
          <button className="gbtn pri" id="btn-confirm-sb" onClick={() => confirmArtifact("storyboard", sb.storyboard_id)}>
            ✓ 确认提示词
          </button>
        ) : null}
      </div>
      {groups.map((g, k) => (
        <section className="pw-scene" id={"pw-scene-" + k} key={k}>
          {grouped ? sceneHead(g) : null}
          {g.idx.map((i) => row(sb.shots[i], i))}
        </section>
      ))}
    </>
  );
}

/* 提示词常驻编辑框：聚焦期间锁重渲染（SSE 刷新 / 保存回填不回写 DOM），失焦 / Cmd+Enter 保存，Esc 还原 */
function RichEdit({ i, html }: { i: number; html: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const htmlRef = useRef(html);
  htmlRef.current = html;
  const [cur, setCur] = useState(html);
  const playing = useStore(store, (s) => s.adAudioId); // 提示词里正在试听的音频：对应芯片标出播放中
  useEffect(() => {
    if (document.activeElement !== ref.current) setCur(html);
  }, [html]);
  // 富文本由字符串生成（聚焦期间不重绘），播放中标记直接打到对应的音频芯片上
  useEffect(() => {
    ref.current
      ?.querySelectorAll<HTMLElement>(".mc-audio")
      .forEach((el) => el.classList.toggle("on", !!playing && el.dataset.maid === playing));
  }, [playing, cur]);

  const onBlur = async (e: FocusEvent<HTMLDivElement>) => {
    const el = e.currentTarget;
    const text = typeof el.innerText === "string" ? el.innerText : el.textContent || "";
    const ok = await savePromptDesc(i, text);
    if (!ok) setCur(htmlRef.current); // 未改动 / 校验未过 / 请求失败：还原为已保存的提示词
  };
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      e.currentTarget.blur();
    } else if (e.key === "Escape") {
      e.preventDefault();
      const h = htmlRef.current;
      setCur(h);
      if (ref.current) ref.current.innerHTML = h;
      e.currentTarget.blur();
    }
  };
  const onPaste = (e: ClipboardEvent<HTMLDivElement>) => {
    e.preventDefault(); // 只贴纯文本，防富 HTML 污染提示词
    document.execCommand("insertText", false, e.clipboardData.getData("text"));
  };
  const chip = (e: MouseEvent<HTMLDivElement>): HTMLElement | null => {
    const t = e.target as HTMLElement;
    return t && typeof t.closest === "function" ? (t.closest(".mc-ref") as HTMLElement | null) : null;
  };

  return (
    <div
      ref={ref}
      className="desc-edit rich"
      contentEditable
      suppressContentEditableWarning
      data-i={i}
      data-ph="提示词：直接输入修改"
      dangerouslySetInnerHTML={{ __html: cur }}
      onFocus={() => store.set({ promptEdit: i })}
      onBlur={onBlur}
      onKeyDown={onKeyDown}
      onPaste={onPaste}
      onMouseOver={(e) => {
        const el = chip(e);
        if (el) mcPopShow(el);
      }}
      onMouseOut={(e) => {
        if (chip(e)) mcPopHideSoon(); // 延迟收起：鼠标接着移进音频浮层点试听时不消失
      }}
      onClick={(e) => {
        const el = chip(e);
        if (el && el.dataset.maid) {
          e.stopPropagation();
          if (el.dataset.kind === "audio") {
            toggleAdAudio(el.dataset.maid); // 音频引用：点击试听、再点暂停；浮层留在原处，里面的按钮同步变成暂停
          } else {
            mcPopHide();
            openPreview(el.dataset.maid);
          }
        }
      }}
    />
  );
}

/* ---------- 直播视图：工具参数分片累积出的实时草稿（只读） ---------- */
function PromptLiveBody({ scrollRef }: { scrollRef: ScrollRef }) {
  const live = useStore(store, (s) => s.promptLive);
  const script = useStore(store, (s) => s.script);
  useStickBottom(scrollRef, live);
  if (!live) return null;
  const all = (live.list || []) as LiveShot[];
  const shots = all.map((x) => ({ params: { beat_idx: x.beat, duration: x.dur } }));
  // 借分场与时间码函数的入参形状（与正式视图同一套：按 params.beat_idx 归场、按 duration 累计时间码）
  const groups = promptScenes(shots, script);
  const sceneOf: (PromptGroup | undefined)[] = [];
  groups.forEach((g) => g.idx.forEach((i) => (sceneOf[i] = g)));
  const prog =
    `已写 ${live.writing} 镜${live.chars ? ` · ${live.chars} 字` : ""}` + (live.tail ? ` · 其后 ${live.tail} 镜为旧稿，写到即替换` : "");
  let acc = 0;
  const times = shots.map((s) => {
    const d = s.params.duration || 0;
    const t = { start: fmtTC(acc), end: fmtTC(acc + d), dur: d };
    acc += d;
    return t;
  });
  const row = (x: LiveShot, i: number) => {
    const t = times[i];
    const g = sceneOf[i];
    const held = !x.live && i >= all.length - live.tail; // 垫后的旧镜：状态标「旧稿」，与直播栏的说明呼应
    const [cls, text] = x.live ? ["gen", "生成中"] : ["wait", held ? "旧稿" : "已有"];
    return (
      <div className="sb-row pw-row pw-live-row" key={i}>
        <span className="bd pw-left">
          <span className="bd-h">片段 · 时间</span>
          <span className="idx">
            <span className="num">{pad2(i + 1)}</span>
            <span className="dur">{t.dur || "?"} 秒</span>
            <span className="tm">
              <span>{t.start}</span>
              <span className="sep">▼</span>
              <span>{t.end}</span>
            </span>
          </span>
        </span>
        <div className="desc">
          <span className="bd-h">提示词（可直接生成）</span>
          <div className={"desc-edit live-ro" + (x.live && !x.closed ? " live-cur" : "")} data-ph="起笔中…">
            {x.prompt}
          </div>
          <span className="meta">
            <span className="m-scene">{g && g.si !== null ? g.name || `场景 ${g.si + 1}` : ""}</span>
            <span className="m-live">{x.live ? (live.tool === "storyboard_update" ? "正在改写" : "生成中") : ""}</span>
          </span>
        </div>
        <span className="pw-right">
          <span className="bd">
            <span className="bd-h">状态</span>
            <span className={"st " + cls}>{text}</span>
          </span>
        </span>
      </div>
    );
  };
  return (
    <>
      <div className="sb-bar pw-live-bar">
        <b>分镜提示词 · 生成中</b>
        <span className="live-dot"></span>
        <span>AI 正在{live.label}，边写边显示…</span>
        <span className="live-chars">{prog}</span>
      </div>
      {groups.map((g) =>
        g.si === null ? (
          g.idx.map((i) => row(all[i], i))
        ) : (
          <section className="pw-scene" key={"s" + g.si + "-" + g.idx[0]}>
            <div className="pw-scene-h">
              <b>场景 {g.si + 1}</b>
              <span className="pw-scene-name">{g.name || `场景 ${g.si + 1}`}</span>
              <span className="pw-scene-meta">{g.idx.length} 镜</span>
            </div>
            {g.idx.map((i) => row(all[i], i))}
          </section>
        ),
      )}
      {all.length ? null : (
        <div className="view-empty live-boiler">
          <span className="circ">✦</span>
          <span className="t">正在起笔…</span>
          <span>AI 正在{live.label}，首镜写出后即时显示在这里</span>
        </div>
      )}
    </>
  );
}
