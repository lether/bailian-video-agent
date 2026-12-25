/* 内联改稿线程的公共操作（故事按章、剧本按场各一条）：线程记录在状态仓库里，按域 + 序号定位。
   每次改动都换新对象（不可变更新），没改动的章节 / 场次不触发重渲染 */
import { store, Talk, TalkAi, TalkMsg } from "./state";

export const EMPTY_TALK: Talk = { msgs: [], busy: false, draft: "" };

type TalkKey = "storyTalk" | "scriptTalk";

export function talkOf(map: Record<number, Talk> | null | undefined, k: number): Talk {
  return (map && map[k]) || EMPTY_TALK;
}

function setTalk(key: TalkKey, k: number, fn: (t: Talk) => Talk): void {
  const s = store.get();
  const map = s[key];
  store.set({ [key]: { ...map, [k]: fn(talkOf(map, k)) } } as Partial<typeof s>);
}
export const storyTalkSet = (k: number, fn: (t: Talk) => Talk): void => setTalk("storyTalk", k, fn);
export const scriptTalkSet = (k: number, fn: (t: Talk) => Talk): void => setTalk("scriptTalk", k, fn);

/* 相邻的 user→ai 对 = 改稿上下文（发给改稿接口的 history） */
export function talkPairs(msgs: TalkMsg[]): { instruction: string; ai: TalkAi }[] {
  const out: { instruction: string; ai: TalkAi }[] = [];
  for (let i = 0; i < msgs.length - 1; i++) {
    const m = msgs[i], nx = msgs[i + 1];
    if (m.role === "user" && nx.role === "ai") out.push({ instruction: m.text, ai: nx });
  }
  return out;
}

/* 发起改稿：记下诉求并进入忙碌；输入为空或上一轮未结束时返回 null（不发起） */
export function talkBegin(key: TalkKey, k: number): string | null {
  const t = talkOf(store.get()[key], k);
  const instruction = t.draft.trim();
  if (!instruction || t.busy) return null;
  setTalk(key, k, (x) => ({ msgs: [...x.msgs, { role: "user", text: instruction }], busy: true, draft: "" }));
  return instruction;
}

/* 改稿收尾：追加提案 / 错误并解除忙碌 */
export function talkFinish(key: TalkKey, k: number, msg: TalkMsg): void {
  setTalk(key, k, (x) => ({ ...x, msgs: [...x.msgs, msg], busy: false }));
}
