/* 剧本视图（S2 制作台本）：左侧目录 + 右侧按场排列的台本长卷。一镜 = 一段纯文本台本，直接在文字上改；
   每场可内联对话改稿（提案制）；创作直播期间由只读的实时草稿接管 */
import { Fragment, memo, useCallback, useRef, useState, type RefObject } from "react";
import { confirmArtifact } from "../confirmArtifact";
import { aiScriptPrompt, applyScriptTalk, reviseScriptScene, saveScript, scriptTalkDraft, setBeatText, setSceneName } from "../script";
import { manifestLines, scriptScenes, spansOf, spBeatText, tableOf } from "../scriptModel";
import { store } from "../state";
import { EMPTY_TALK } from "../talk";
import { useStore } from "../store";
import { AutoTextarea } from "../ui/AutoTextarea";
import { TalkCompose, TalkThread } from "../ui/TalkThread";
import { Toc, type TocItem } from "../ui/Toc";
import { useStickBottom } from "../ui/useStick";

const pad2 = (n: number) => String(n).padStart(2, "0");
const NO_BEATS: any[] = [];
const SP_PLACEHOLDER =
  "机位：景别 / 角度 / 叙事功能 / 运镜：固定\n\n画面：制作级详细描述（机位高度与距离、光线、材质细节，量化到厘米/秒级）；人物开口时，在对应的动作后面另起一行写台词\n角色名（语气）：台词\n\n环境：这一镜所在空间里的底噪\n\n音效：画面里动作发出的声音；需要配乐时写 BGM：情绪 / 风格 / 乐器 / 节奏\n\n转场：本镜接下一镜怎么接（如：叠化，雨声先行 / 黑场停一秒再起），硬切可不写";
type ScrollRef = RefObject<HTMLDivElement | null>;
type Spans = [number, number][];

export function ScriptView() {
  const on = useStore(store, (s) => s.view === "script");
  const live = useStore(store, (s) => s.scriptLive);
  const script = useStore(store, (s) => s.script);
  const beats = useStore(store, (s) => s.scriptWork);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  // 场景名编辑期间分场冻结：改名会让相邻同名场合并 / 拆分，输入过程中重排会打断输入；失焦后按新名字重排
  const [frozen, setFrozen] = useState<{ spans: Spans; len: number } | null>(null);
  const freeze = useCallback(() => {
    const w = store.get().scriptWork || [];
    setFrozen({ spans: spansOf(scriptScenes(w)), len: w.length });
  }, []);
  const unfreeze = useCallback(() => setFrozen(null), []);

  const list = beats || [];
  const spans: Spans = frozen && frozen.len === list.length ? frozen.spans : spansOf(scriptScenes(list));
  const table = tableOf(list, spans);
  const lines = script ? manifestLines(script.content && script.content.manifest) : [];
  const mfFirst = lines.length > 0;
  const items: TocItem[] = (mfFirst ? [{ n: "00", t: "资产清单" }] : []).concat(
    table.name.map((nm, k) => ({ n: pad2(k + 1), t: nm || `场景 ${k + 1}` })),
  );
  return (
    <div id="v-script" className={"view" + (on ? " on" : "")}>
      <ScriptToolbar />
      <div className="story-wrap">
        <Toc
          id="script-toc"
          head={`目录 · ${spans.length} 场`}
          items={live ? [] : items}
          targetId={(k) => (mfFirst ? (k === 0 ? "script-manifest" : `scene-${k - 1}`) : `scene-${k}`)}
          scrollRef={scrollRef}
          active={on}
        />
        <div className="script-scroll" id="script-scroll" ref={scrollRef}>
          <div className="screenplay" id="screenplay">
            {live ? (
              <ScriptLiveBody live={live} scrollRef={scrollRef} />
            ) : script && list.length ? (
              <ScriptBody lines={lines} spans={spans} start={table.start} dur={table.end} active={on} freeze={freeze} unfreeze={unfreeze} />
            ) : (
              <ScriptEmpty />
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

/* 工具栏：确认状态 / 陈旧提示 / 场镜数 + 保存、AI 整体改稿、确认 */
function ScriptToolbar() {
  const s = useStore(store, (s) => s.script);
  const dirty = useStore(store, (s) => s.scriptDirty);
  const briefStatus = useStore(store, (s) => (s.brief ? s.brief.status : null));
  const count = useStore(store, (s) => scriptScenes(s.scriptWork || NO_BEATS).count);
  const beatCount = useStore(store, (s) => (s.scriptWork || NO_BEATS).length);
  if (!s)
    return (
      <div className="script-toolbar" id="script-toolbar">
        <span className="spacer"></span>
        <span>剧本 · 制作台本（标题行 / 机位行 / 画面 / 声音 / 转场，一条一段空行分隔）· 据故事创作或直接生成 · 确认后由提示词师细化镜头</span>
      </div>
    );
  const c = s.content || {};
  const ok = s.status === "confirmed";
  const storyStale = ok && briefStatus !== null && briefStatus !== "confirmed"; // 剧本已确认但故事又回到草稿
  const scriptStale = !!c.stale; // 故事改稿后剧本被标记 stale
  return (
    <div className="script-toolbar" id="script-toolbar">
      <span className={"chip" + (ok ? " ok" : "")}>剧本 {ok ? "已确认" : "草稿"}</span>
      {storyStale ? <span className="chip warn">故事已改 · 剧本待更新</span> : null}
      {scriptStale ? (
        <span className="chip warn" title="故事已改稿：本剧本据旧版故事创作，请修订后重新确认">
          故事已改稿 · 本剧本待修订
        </span>
      ) : null}
      <span>
        {count} 场 · {beatCount} 镜 · {c.total_duration_sec || "?"}s
      </span>
      <span className="spacer"></span>
      <button type="button" className="gbtn" id="btn-save-script" disabled={!dirty} onClick={() => void saveScript()}>
        💾 保存修改
      </button>
      <button type="button" className="gbtn" id="btn-ai-script" onClick={aiScriptPrompt}>
        ✦ AI 修改剧本
      </button>
      {ok ? null : (
        <button type="button" className="gbtn pri" id="btn-confirm-script" onClick={() => void confirmArtifact("script", s.script_id)}>
          ✓ 确认剧本
        </button>
      )}
    </div>
  );
}

function ScriptEmpty() {
  return (
    <div className="view-empty">
      <span className="circ">✍</span>
      <span className="t">暂无剧本</span>
      <span>
        剧本按制作台本书写：逐镜四行——标题行「镜头 N — X秒」、机位行「景别/角度/叙事功能/运镜」全中文、画面制作级详细描述（台词写在人物开口的动作节点上，另起一行「角色名（语气）：台词」）、声音（环境、音效各成一段，需要配乐时在音效里写明
        BGM 类型），条目之间空行分隔；相邻两镜之间的转场在上一镜末尾另起一段用文字说明（如「转场：叠化，雨声先行」）；
        <br />
        可让 Agent 根据故事版的故事创作剧本，也可直接描述想法让它生成剧本；确认后进入提示词阶段。单镜短请求（≤15s）走直接生成，无需剧本。
      </span>
    </div>
  );
}

/* 正文：资产清单置顶（制作设定图的依据），随后各场连续排列 */
function ScriptBody({
  lines,
  spans,
  start,
  dur,
  active,
  freeze,
  unfreeze,
}: {
  lines: ReturnType<typeof manifestLines>;
  spans: Spans;
  start: number[]; // 各镜起始秒
  dur: number[]; // 各场时长（秒）
  active: boolean;
  freeze: () => void;
  unfreeze: () => void;
}) {
  return (
    <>
      {lines.length ? (
        <section className="manifest" id="script-manifest">
          <div className="mf-title">角色 · 场景 · 道具（制作设定图的依据）</div>
          {lines.map((l) => (
            <div key={l.label}>
              <b>{l.label}</b>：
              {l.items.map((x, i) => (
                <Fragment key={i}>
                  {i ? " " : null}
                  <span className="ref">{x}</span>
                </Fragment>
              ))}
            </div>
          ))}
        </section>
      ) : null}
      {spans.map(([from, size], si) => (
        <Scene
          key={si}
          si={si}
          from={from}
          size={size}
          start={start}
          sceneStart={start[from] || 0}
          sceneEnd={(start[from] || 0) + (dur[si] || 0)}
          active={active}
          freeze={freeze}
          unfreeze={unfreeze}
        />
      ))}
    </>
  );
}

/* 一场：场景名（整场各镜共用，改名即重新分场）+ 各镜台本 + 场内改稿线程 */
const Scene = memo(function Scene({
  si,
  from,
  size,
  start,
  sceneStart,
  sceneEnd,
  active,
  freeze,
  unfreeze,
}: {
  si: number;
  from: number;
  size: number;
  start: number[];
  sceneStart: number;
  sceneEnd: number;
  active: boolean;
  freeze: () => void;
  unfreeze: () => void;
}) {
  const slice = useStore(store, (s) => (s.scriptWork || NO_BEATS).slice(from, from + size));
  const talk = useStore(store, (s) => s.scriptTalk[si] || EMPTY_TALK);
  const name = slice.length ? String(slice[0].scene ?? "") : "";
  return (
    <section className="script-scene" id={`scene-${si}`} data-scene={si} data-talk={si}>
      <div className="scene-meta">
        场景 {si + 1} · {size} 镜 · {sceneStart}–{sceneEnd} 秒
      </div>
      <input
        className="sp-in sp-scene"
        placeholder="地点名（如：老屋客厅），同场各镜相同"
        value={name}
        onFocus={freeze}
        onBlur={unfreeze}
        onChange={(e) => setSceneName(from, size, e.target.value)}
      />
      {slice.map((b, j) => (
        <Beat key={from + j} i={from + j} b={b} n={from + j + 1} start={start[from + j] || 0} active={active} />
      ))}
      <div className="ch-talk">
        <div className="ct-thread">
          <TalkThread talk={talk} unit="本场" onAct={(mi, apply) => applyScriptTalk(si, mi, apply, from)} />
        </div>
        <TalkCompose
          talk={talk}
          placeholder="告诉 AI 怎么改本场（整场一起改），如：台词更口语化、第 3 镜加一个沉默的动作"
          onDraft={(v) => scriptTalkDraft(si, v)}
          onSubmit={() => void reviseScriptScene(si, from, size)}
        />
      </div>
    </section>
  );
});

/* 一镜：标题行（镜序 / 时长）+ 台本文本域；编辑中的原文保留在副本上，回填字段与显示互不打扰 */
const Beat = memo(function Beat({ i, b, n, start, active }: { i: number; b: any; n: number; start: number; active: boolean }) {
  return (
    <div className="script-beat" data-bi={i}>
      <div className="sp-title" title={`第 ${n} 镜 · ${start}s 起`}>
        镜头 {n} — {b.duration_sec || "?"}秒
      </div>
      <AutoTextarea
        className="sp-in sp-body"
        rows={2}
        spellCheck={false}
        placeholder={SP_PLACEHOLDER}
        value={b._text ?? spBeatText(b)}
        fitKey={active}
        onChange={(e) => setBeatText(i, e.target.value)}
      />
    </div>
  );
});

/* 创作直播：参数分片解析出的实时台本（只读），旧稿垫在前后，镜号连续；光标挂在正在写的镜头上 */
function ScriptLiveBody({ live, scrollRef }: { live: any; scrollRef: ScrollRef }) {
  useStickBottom(scrollRef, live);
  const all: any[] = (live.pre || []).concat(live.beats || [], live.post || []);
  const sc = scriptScenes(all);
  const last = all.length - 1;
  const lastOpen = last >= 0 && !all[last]._closed; // 最后一个镜头的参数对象还没写完
  const prog = `已写 ${live.count} 镜${live.chars ? ` · ${live.chars} 字` : ""}` + (live.post.length ? ` · 其后 ${live.post.length} 镜为旧稿，写到即替换` : "");
  return (
    <>
      <div className="sp-live-head">
        <span className="live-dot"></span>AI 正在{live.label}，边写边显示… <span className="live-chars">{prog}</span>
      </div>
      {all.length ? null : (
        <div className="view-empty live-boiler">
          <span className="circ">✍</span>
          <span className="t">正在起笔…</span>
          <span>AI 正在{live.label}，首镜写出后即时显示在这里</span>
        </div>
      )}
      {sc.name.map((nm, si) => (
        <section className="script-scene" key={si} data-scene={si}>
          <div className="scene-meta">场景 {si + 1} · {sc.size[si]} 镜</div>
          <div className="sp-ro sp-scene">{nm}</div>
          {all.map((b, i) => {
            if (sc.sceneOf[i] !== si) return null;
            const body = spBeatText(b);
            const cur = lastOpen && i === last; // 光标：有字挂在正文上，否则挂在标题行上
            return (
              <div className="script-beat" key={i}>
                <div className={"sp-ro sp-title" + (cur && !body ? " live-cur" : "")}>镜头 {i + 1} — {b.duration_sec ? `${b.duration_sec}秒` : "…"}</div>
                <div className={"sp-ro sp-body" + (body ? "" : " sp-empty") + (cur && body ? " live-cur" : "")}>{body}</div>
              </div>
            );
          })}
        </section>
      ))}
    </>
  );
}
