import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceModal } from "./VoiceModal";
import { confirmStore, settleConfirm } from "../confirm";
import { store } from "../state";
import { jsonBody, mockFetch, tail, WS_EMPTY } from "../test/mockApi";
import { vmSamples, VmState } from "../voice";

/* 「选择语音」弹窗：浏览声音（搜索 / 性别筛选 / 试听 / 使用）、该角色的声音（样本 / 上传 / 删除） */
const CATALOG = {
  voices: [
    { voice: "Cherry", name: "樱桃", g: "f", trait: "清亮", scene: "少女", langs: ["zh"], accents: [], age_bucket: "young", age_label: "青年" },
    { voice: "Ethan", name: "伊森", g: "m", trait: "低沉", scene: "旁白", langs: ["zh", "en"], accents: ["普通话"], age_bucket: "middle", age_label: "中年" },
    { voice: "Nova", name: "诺娃", g: "n", trait: "中性", langs: ["en"], accents: [] },
  ],
  languages: ["zh", "en"],
  accents: ["普通话"],
  ages: ["young", "middle"],
};
const VM: VmState = {
  name: "阿满",
  tab: "browse",
  q: "",
  g: "",
  lang: "",
  accent: "",
  age: "",
  catalog: CATALOG,
  catErr: "",
  playing: "",
  ready: false,
  busy: "",
};
const SAMPLES = () => [
  { id: "au1", kind: "audio", description: "阿满的音色", character: "阿满", voice_source: "tts", voice_name: "Cherry", duration_sec: 8.5 },
  { id: "au2", kind: "audio", description: "阿满录音 2", character: "阿满", voice_source: "upload" },
  { id: "au3", kind: "audio", description: "阿满录音 3", character: "阿满", voice_source: "upload", voice_ok: false },
  { id: "au4", kind: "audio", description: "别人的录音", character: "路人" },
];
const ws = (extra: Record<string, any> = {}) =>
  mockFetch((url) => {
    const t = tail(url);
    if (t in extra) return extra[t];
    return t === "assets" ? SAMPLES() : WS_EMPTY[t] || {};
  });

describe("VoiceModal", () => {
  beforeEach(() =>
    act(() =>
      store.set({
        pid: "p1",
        sid: "s1",
        vm: null,
        assets: SAMPLES(),
        voices: { 阿满: "au1" },
        toasts: [],
        adAudioId: null,
      }),
    ),
  );
  afterEach(() => vi.restoreAllMocks());

  it("没打开时整块不渲染；打开后标题带角色名，点关闭或点遮罩关闭", () => {
    render(<VoiceModal />);
    expect(document.getElementById("voice-modal")).toBeNull();
    act(() => store.set({ vm: VM }));
    expect(document.getElementById("voice-title")).toHaveTextContent("选择语音");
    expect(document.getElementById("voice-sub")).toHaveTextContent("预览并选择「阿满」的语音");
    fireEvent.click(document.getElementById("voice-modal") as HTMLElement);
    expect(store.get().vm).toBeNull();
    act(() => store.set({ vm: VM }));
    fireEvent.click(document.getElementById("voice-close") as HTMLElement);
    expect(store.get().vm).toBeNull();
    expect(document.getElementById("voice-modal")).toBeNull();
  });

  it("浏览声音：目录逐条列出，可按关键词与性别筛选；目录没加载时给出提示", () => {
    act(() => store.set({ vm: VM }));
    render(<VoiceModal />);
    expect(document.querySelectorAll("#vm-list .vrow")).toHaveLength(3);
    expect(document.querySelector(".vm-count")).toHaveTextContent("3 个语音");
    expect(document.querySelector("#vm-list .vrow")).toHaveTextContent("樱桃");
    expect(document.querySelector("#vm-list .vrow .vtag")).toHaveTextContent("中文");
    // 关键词
    const q = document.getElementById("vm-q") as HTMLInputElement;
    fireEvent.change(q, { target: { value: "旁白" } });
    expect(document.querySelectorAll("#vm-list .vrow")).toHaveLength(1);
    expect(document.querySelector("#vm-list .vrow .vname")).toHaveTextContent("伊森");
    fireEvent.change(q, { target: { value: "不存在的声音" } });
    expect(document.querySelector("#vm-list .vm-empty")).toHaveTextContent("没有符合条件的声音，换个筛选或关键词试试");
    fireEvent.change(q, { target: { value: "" } });
    // 性别：男声列表里也含中性音色
    fireEvent.click(document.querySelector('.vseg[data-vg="m"]') as HTMLElement);
    expect(document.querySelectorAll("#vm-list .vrow")).toHaveLength(2);
    expect(store.get().vm!.g).toBe("m");
    fireEvent.click(document.querySelector('.vseg[data-vg="f"]') as HTMLElement);
    expect(document.querySelectorAll("#vm-list .vrow")).toHaveLength(2);
    fireEvent.click(document.querySelector('.vseg[data-vg=""]') as HTMLElement);
    expect(document.querySelectorAll("#vm-list .vrow")).toHaveLength(3);
    // 目录还没回来
    act(() => store.set({ vm: { ...VM, catalog: null } }));
    expect(document.querySelector("#vm-list .vm-empty")).toHaveTextContent("音色目录加载中…");
    act(() => store.set({ vm: { ...VM, catalog: null, catErr: "音色目录加载失败：请刷新重试，仍失败请重启后台服务" } }));
    expect(document.querySelector("#vm-list .vm-empty")).toHaveTextContent("音色目录加载失败");
  });

  it("试听：第一次点现合成（期间显示「…」），就绪后可暂停；切换页签即停止", async () => {
    const { calls } = ws({ preview: { url: "/pv/cherry.mp3" } });
    act(() => store.set({ vm: VM }));
    render(<VoiceModal />);
    const btn = document.querySelector('.vplay[data-vp="Cherry"]') as HTMLButtonElement;
    expect(btn).toHaveTextContent("▶ 试听");
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("…"); // 合成中
    expect(btn).toHaveClass("on");
    expect(store.get().vm!.ready).toBe(false);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().vm!.ready).toBe(true));
    });
    expect(btn).toHaveTextContent("❚❚ 暂停"); // 就绪前后 playing 相同，按钮也要换成「暂停」
    const post = calls.find((c) => c.url === "/api/voices/preview");
    expect(post!.method).toBe("POST");
    expect(jsonBody(post!.body)).toEqual({ voice: "Cherry" });
    fireEvent.click(document.querySelector('.vplay[data-vp="Cherry"]') as HTMLElement);
    expect(store.get().vm!.playing).toBe("");
    expect(document.querySelector('.vplay[data-vp="Cherry"]')).toHaveTextContent("▶ 试听");
    // 正在播放时切到「该角色的声音」：先停掉
    fireEvent.click(document.querySelector('.vplay[data-vp="Ethan"]') as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().vm!.playing).toBe("p:Ethan"));
    });
    fireEvent.click(document.querySelector('[data-vtab="mine"]') as HTMLElement);
    expect(store.get().vm!.playing).toBe("");
    expect(store.get().vm!.tab).toBe("mine");
    expect(document.getElementById("vm-up")).toBeTruthy();
  });

  it("使用预置音色：设为该角色的音色并关闭弹窗", async () => {
    const { calls } = ws();
    act(() => store.set({ vm: VM }));
    render(<VoiceModal />);
    fireEvent.click(document.querySelector('.vuse[data-vuse="Cherry"]') as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().vm).toBeNull());
    });
    const post = calls.find((c) => c.url === "/api/projects/p1/voices/pick");
    expect(post!.method).toBe("POST");
    expect(jsonBody(post!.body)).toEqual({ character: "阿满", voice: "Cherry" });
    expect(document.getElementById("voice-modal")).toBeNull();
    expect(store.get().toasts.some((t) => t.text === "已把「樱桃」设为「阿满」的音色")).toBe(true);
  });

  it("该角色的声音：列出该角色的样本（正在使用的标出来），可切换使用、上传、删除", async () => {
    const { calls } = ws({ upload: { asset_id: "au9" } });
    act(() => store.set({ vm: { ...VM, tab: "mine" } }));
    render(<VoiceModal />);
    expect(document.querySelectorAll("#voice-body .vm-list .vrow")).toHaveLength(3); // 路人的录音不在列
    const rows = document.querySelectorAll("#voice-body .vm-list .vrow");
    expect(rows[0]).toHaveClass("cur"); // au1 正在使用
    expect(rows[0].querySelector(".vtag.cur")).toHaveTextContent("使用中");
    expect(rows[0].querySelector(".vname")).toHaveTextContent("Cherry（百炼音色）");
    expect(rows[0].querySelector(".vdesc")).toHaveTextContent("百炼音色 · 00:08.50");
    expect(rows[1].querySelector('button[data-vbind="au2"]')).toBeTruthy();
    expect(rows[2].querySelector(".vuse")).toBeNull(); // 不可用作音色的样本没有「使用」
    expect(rows[2]).toHaveTextContent("不可用作音色");
    expect(vmSamples(store.get().assets, store.get().vm!, store.get().voices).map((x) => x.id)).toEqual(["au1", "au2", "au3"]);
    // 切换到另一个样本
    fireEvent.click(rows[1].querySelector('button[data-vbind="au2"]') as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "已设为「阿满」的音色")).toBe(true));
    });
    expect(jsonBody(calls.find((c) => c.url === "/api/projects/p1/voices")!.body)).toEqual({ character: "阿满", asset_id: "au2" });
    // 上传：只收 MP3 / WAV / M4A
    const file = document.getElementById("vm-file") as HTMLInputElement;
    fireEvent.change(file, { target: { files: [new File(["x"], "voice.txt")] } });
    expect(store.get().toasts.some((t) => t.text === "仅支持 MP3、WAV 或 M4A 音频")).toBe(true);
    expect(calls.filter((c) => c.url.endsWith("/voices/upload"))).toHaveLength(0);
    fireEvent.change(file, { target: { files: [new File(["x"], "voice.mp3")] } });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "「阿满」的声音样本已上传并启用")).toBe(true));
    });
    const up = calls.find((c) => c.url === "/api/projects/p1/voices/upload");
    expect(up!.method).toBe("POST");
    expect((up!.body as FormData).get("character")).toBe("阿满");
    // 删除：先确认
    fireEvent.click(document.querySelector('.vx[data-vdel="au2"]') as HTMLElement);
    expect(confirmStore.get().req!.msg).toContain("删除声音样本「阿满录音 2」");
    act(() => settleConfirm(true));
    await act(async () => {
      await vi.waitFor(() => expect(calls.some((c) => c.url === "/api/assets/au2" && c.method === "DELETE")).toBe(true));
    });
    expect(store.get().toasts.some((t) => t.text === "声音样本已删除")).toBe(true);
  });
});
