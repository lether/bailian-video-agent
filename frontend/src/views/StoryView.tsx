/* 故事版视图（S1 文字故事）：左侧章节目录 + 右侧连续长卷（序章·基础设定与全部正文章一次渲染）。
   章节正文直接编辑，章内可内联对话改稿（提案制）；创作直播期间由只读的实时草稿接管 */
import { memo, useEffect, useLayoutEffect, useRef, type RefObject } from "react";
import { confirmArtifact } from "../confirmArtifact";
import { store } from "../state";
import { applyStoryTalk, openStoryAdd, reviseStoryChapter, saveStory, sendStoryAdd, storySetAdd, storySetPrologue, storySetText, storySetTitle, storyTalkDraft } from "../story";
import type { StoryChapter } from "../storyModel";
import { EMPTY_TALK } from "../talk";
import { useStore } from "../store";
import { AutoTextarea } from "../ui/AutoTextarea";
import { TalkCompose, TalkThread } from "../ui/TalkThread";
import { Toc, type TocItem } from "../ui/Toc";
import { useStickBottom } from "../ui/useStick";

const pad2 = (n: number) => String(n).padStart(2, "0");
const PROLOGUE_PLACEHOLDER = "一句话故事：…\n风格：…\n声音：…\n总时长：… 秒\n画幅：…";

type MainRef = RefObject<HTMLDivElement | null>;

export function StoryView() {
  const on = useStore(store, (s) => s.view === "story");
  const live = useStore(store, (s) => s.storyLive);
  const reset = useStore(store, (s) => s.storyScrollReset);
  const mainRef = useRef<HTMLDivElement | null>(null);
  // 换项目 / 简报后长卷回顶（直播稿刚落库让位时由 storySync 置为不回顶）
  useLayoutEffect(() => {
    if (!reset || !mainRef.current) return;
    mainRef.current.scrollTop = 0;
    store.set({ storyScrollReset: false });
  }, [reset, mainRef]);
  return (
    <div id="v-story" className={"view" + (on ? " on" : "")}>
      <StoryToolbar />
      <div className="story-wrap">
        {live ? <aside id="story-toc" className="story-toc hidden" /> : <StoryToc active={on} mainRef={mainRef} />}
        <div className="story-main" id="story-main" ref={mainRef}>
          {live ? <StoryLiveBody live={live} mainRef={mainRef} /> : <StoryBody active={on} mainRef={mainRef} />}
        </div>
      </div>
    </div>
  );
}

/* 工具栏：确认状态 / 陈旧提示 / 字数 + 保存与确认 */
function StoryToolbar() {
  const b = useStore(store, (s) => s.brief);
  const dirty = useStore(store, (s) => s.storyDirty);
  const stale = useStore(store, (s) => !!(s.script && s.script.content && s.script.content.stale));
  const total = useStore(store, (s) => (s.storyWork || []).reduce((n, ch) => n + (ch.text || "").length, 0));
  if (!b)
    return (
      <div className="script-toolbar" id="story-toolbar">
        <span className="spacer"></span>
        <span>故事 · 创作文字故事（人物与情节）· 确认后可改编为剧本</span>
      </div>
    );
  const ok = b.status === "confirmed";
  return (
    <div className="script-toolbar" id="story-toolbar">
      <span className={"chip" + (ok ? " ok" : "")}>故事 {ok ? "已确认" : "草稿"}</span>
      {stale ? (
        <span className="chip warn" title="据旧版故事创作的剧本已回到草稿：需按新故事修订并重新确认，才会用于设计镜头提示词">
          剧本待按新故事修订
        </span>
      ) : null}
      <span>{(b.content && b.content.theme) || ""}</span>
      <span className="story-chars">全文 {total} 字</span>
      <span className="spacer"></span>
      <button type="button" className="gbtn" id="btn-save-story" disabled={!dirty} onClick={() => void saveStory()}>
        💾 保存修改
      </button>
      {ok ? null : (
        <button type="button" className="gbtn pri" id="btn-confirm-story" onClick={() => void confirmArtifact("brief", b.brief_id)}>
          ✓ 确认故事
        </button>
      )}
    </div>
  );
}

/* 左目录：序章 + 各章，点击跳转，滚动同步高亮 */
function StoryToc({ active, mainRef }: { active: boolean; mainRef: MainRef }) {
  const brief = useStore(store, (s) => s.brief);
  const work = useStore(store, (s) => s.storyWork);
  if (!brief || !work) return <aside id="story-toc" className="story-toc hidden" />;
  const items: TocItem[] = [{ n: "00", t: "序章 · 基础设定" }].concat(
    work.map((ch, k) => ({ n: pad2(k + 1), t: ch.title || `第${k + 1}章`, c: `${(ch.text || "").length} 字` })),
  );
  return (
    <Toc
      id="story-toc"
      head={`目录 · ${work.length} 章`}
      items={items}
      targetId={(k) => `story-sec-${k}`}
      scrollRef={mainRef}
      active={active}
      spyOffset={140}
      jumpOffset={18}
      guardMs={700}
      footer={
        <button type="button" className="toc-add" id="btn-add-ch" onClick={openStoryAdd}>
          ＋ 新增章节
        </button>
      }
    />
  );
}

/* 正文长卷：序章 + 全部章节 + 新增章节块 */
function StoryBody({ active, mainRef }: { active: boolean; mainRef: MainRef }) {
  const brief = useStore(store, (s) => s.brief);
  const work = useStore(store, (s) => s.storyWork);
  const meta = useStore(store, (s) => s.storyMeta);
  const add = useStore(store, (s) => s.storyAdd);
  if (!brief || !work || !meta) {
    return (
      <div className="view-empty">
        <span className="circ">📖</span>
        <span className="t">暂无故事</span>
        <span>
          在右侧描述想要的故事，Agent 会写成一段文字故事；
          <br />
          右侧像小说一样连续阅读，滚动即翻章，左目录可跳转/改稿，也可让 AI 改；确认后可据它创作剧本。没有故事也能直接让 Agent 生成剧本或提示词。
        </span>
      </div>
    );
  }
  return (
    <>
      <section className="story-chapter story-settings" id="story-sec-0" data-page="0">
        <div className="novel-top">
          <span className="ch-n">序章</span>
          <span className="set-hint">整个创作的基础信息：下游剧本/分镜/合成逐字承接；改后保存需重新确认</span>
        </div>
        <div className="novel-title">序章 · 基础设定</div>
        <AutoTextarea
          className="novel-text"
          placeholder={PROLOGUE_PLACEHOLDER}
          value={meta.prologue || ""}
          fitKey={active}
          onChange={(e) => storySetPrologue(e.target.value)}
        />
      </section>
      {work.map((ch, k) => (
        <StoryChapter key={k} k={k} ch={ch} active={active} />
      ))}
      {add !== null ? <StoryAddBlock /> : null}
    </>
  );
}

/* 一章：标题 + 正文直接编辑 + 章内改稿线程 */
const StoryChapter = memo(function StoryChapter({ k, ch, active }: { k: number; ch: StoryChapter; active: boolean }) {
  const talk = useStore(store, (s) => s.storyTalk[k] || EMPTY_TALK);
  return (
    <section className="story-chapter" id={`story-sec-${k + 1}`} data-page={k + 1}>
      <div className="novel-top">
        <span className="ch-n">第{k + 1}章</span>
      </div>
      <input className="novel-title" placeholder="章节标题" value={ch.title} onChange={(e) => storySetTitle(k, e.target.value)} />
      <AutoTextarea className="novel-text" placeholder="章节正文" value={ch.text} fitKey={active} onChange={(e) => storySetText(k, e.target.value)} />
      <div className="ch-talk">
        <div className="ct-thread">
          <TalkThread talk={talk} unit="本章" onAct={(mi, apply) => applyStoryTalk(k, mi, apply)} />
        </div>
        <TalkCompose
          talk={talk}
          placeholder="告诉 AI 怎么改本章，如：结尾改开放式、对话更口语化"
          onDraft={(v) => storyTalkDraft(k, v)}
          onSubmit={() => void reviseStoryChapter(k)}
        />
      </div>
    </section>
  );
});

/* 新增章节：用户给主题，AI 补全标题与正文（走对话指令） */
function StoryAddBlock() {
  const v = useStore(store, (s) => s.storyAdd);
  const ref = useRef<HTMLInputElement | null>(null);
  useEffect(() => {
    ref.current?.focus();
    ref.current?.scrollIntoView?.({ behavior: "smooth", block: "center" });
  }, []);
  const go = () => {
    sendStoryAdd();
    if (store.get().storyAdd !== null) ref.current?.focus(); // 没发出去（如主题为空）：留在输入框继续填
  };
  return (
    <section className="story-ch-new" id="story-ch-new">
      <div className="ch-head">
        <span className="ch-n">新章</span>
        <input
          className="ch-new-theme"
          id="ch-new-theme"
          ref={ref}
          placeholder="输入新章主题，如：灯塔守夜、海上骤雨"
          value={v ?? ""}
          onChange={(e) => storySetAdd(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              go();
            }
          }}
        />
        <button type="button" className="gbtn pri" id="btn-ai-add" onClick={go}>
          ✦ AI 补全本章
        </button>
      </div>
      <div className="ch-new-hint">AI 会按主题补全标题与正文，追加到故事末尾，其余章节保持不变；生成后回到草稿需重新确认。</div>
    </section>
  );
}

/* 创作直播：参数分片解析出的实时草稿（只读），旧稿垫在前后，编号连续 */
function StoryLiveBody({ live, mainRef }: { live: any; mainRef: MainRef }) {
  useStickBottom(mainRef, live);
  const label = live.label as string;
  const chapters: any[] = live.chapters || [];
  const base: any[] = live.base || [];
  const post: any[] = live.post || [];
  const prologue: string | null = live.prologue;
  const total = chapters.reduce((n, c) => n + (c.text || "").length, 0) + (prologue ? prologue.length : 0);
  const boiler = prologue === null && !base.length && !post.length && !chapters.length;
  return (
    <>
      <div className="story-live-head">
        <span className="live-dot"></span>AI 正在{label}，边写边显示… <span className="live-chars">{`已写 ${total} 字` + (post.length ? ` · 其后 ${post.length} 章为旧稿，写到即替换` : "")}</span>
      </div>
      {prologue !== null ? (
        <section className="story-chapter story-live-ch story-live-set" data-page="0">
          <div className="novel-top">
            <span className="ch-n">序章</span>
            <span className="live-tag">✍ 生成中</span>
          </div>
          <div className="novel-title">序章 · 基础设定</div>
          <div className="novel-text novel-live">{prologue}</div>
        </section>
      ) : null}
      {boiler ? (
        <div className="view-empty live-boiler">
          <span className="circ">✍</span>
          <span className="t">正在起笔…</span>
          <span>AI 正在{label}，首段写出后即时显示在这里</span>
        </div>
      ) : null}
      {base.map((ch, k) => (
        <section className="story-chapter" key={"b" + k} data-page={k + 1}>
          <div className="novel-top">
            <span className="ch-n">第{k + 1}章</span>
          </div>
          <div className="novel-title">{ch.title || `第${k + 1}章`}</div>
          <div className="novel-text novel-plain">{ch.text || ""}</div>
        </section>
      ))}
      {chapters.map((ch, k) => {
        const n = base.length + k + 1;
        return (
          <section className="story-chapter story-live-ch" key={"l" + k} data-page={n}>
            <div className="novel-top">
              <span className="ch-n">第{n}章</span>
              <span className="live-tag">✍ 生成中</span>
            </div>
            <div className="novel-title">{ch.title || `第${n}章`}</div>
            <div className="novel-text novel-live">{ch.text}</div>
          </section>
        );
      })}
      {post.length ? (
        <div className="story-live-post">
          {post.map((ch, k) => {
            const n = base.length + chapters.length + k + 1;
            return (
              <section className="story-chapter" key={"p" + k} data-page={n}>
                <div className="novel-top">
                  <span className="ch-n">第{n}章</span>
                  <span className="live-tag">旧稿</span>
                </div>
                <div className="novel-title">{ch.title || `第${n}章`}</div>
                <div className="novel-text novel-plain">{ch.text || ""}</div>
              </section>
            );
          })}
        </div>
      ) : null}
    </>
  );
}
