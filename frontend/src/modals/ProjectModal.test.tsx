import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectModal } from "./ProjectModal";
import { confirmStore, settleConfirm } from "../confirm";
import { openProjectModal } from "../project";
import { store } from "../state";
import { jsonBody, mockFetch, stubEventSource, tail, WS_EMPTY } from "../test/mockApi";
import { yuan } from "../util";

/* 项目弹窗：新建（名称 / 画幅 / 分辨率，带每秒单价）、修改、在已有项目间切换 */
const P = (id: string, name: string, extra: any = {}) => ({ project_id: id, name, aspect: "16:9", resolution: "720P", shots: 0, ...extra });
const PROJECTS = () => [P("p1", "产品宣传片", { shots: 3, composed: 1 }), P("p2", "新品预告", { aspect: "9:16" })];
const PM_NEW = { mode: "new" as const, editPid: null, name: "", aspect: "16:9", resolution: "720P", prices: {}, saving: false };

/* 新建 / 切换项目会一路走到会话与工作台刷新：给出整条链路的应答 */
function backend() {
  let created: any = null;
  return mockFetch((url, method, body) => {
    const t = tail(url);
    if (url === "/api/projects") {
      if (method === "POST") {
        const b = jsonBody(body);
        created = P("p9", b.name, { aspect: b.aspect, resolution: b.resolution });
        return created;
      }
      return created ? [...PROJECTS(), created] : PROJECTS();
    }
    if (t === "sessions") return method === "POST" ? { session_id: "s9" } : [{ session_id: "s9", title: "创作会话" }];
    if (t === "messages") return [];
    if (t === "pending") return { status: "idle", paused: false, queue: [] };
    if (t === "context") return { est_tokens: 0, limit: 60000 };
    if (t === "models") return { models: [], defaults: {} };
    return WS_EMPTY[t];
  });
}

describe("ProjectModal", () => {
  beforeEach(() => {
    localStorage.clear();
    history.replaceState({}, "", "/");
    stubEventSource();
    act(() =>
      store.set({
        pid: "p1",
        sid: "s1",
        project: P("p1", "产品宣传片", { shots: 3, composed: 1 }),
        projects: PROJECTS(),
        sessions: [{ session_id: "s1", title: "创作会话" }],
        pm: null,
        preview: null,
        chat: [],
        toasts: [],
        storyDirty: false,
        scriptDirty: false,
      }),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("没打开时整块不渲染；点关闭或点遮罩关闭", () => {
    render(<ProjectModal />);
    expect(document.getElementById("project-modal")).toBeNull();
    act(() => store.set({ pm: PM_NEW }));
    expect(document.getElementById("pm-title")).toHaveTextContent("新建项目");
    fireEvent.click(document.getElementById("project-modal") as HTMLElement);
    expect(store.get().pm).toBeNull();
    act(() => store.set({ pm: PM_NEW }));
    fireEvent.click(document.getElementById("pm-close") as HTMLElement);
    expect(store.get().pm).toBeNull();
  });

  it("新建：画幅六选一、分辨率三选一；名称必填；创建后直接切到新项目", async () => {
    const { calls } = backend();
    render(<ProjectModal />);
    act(() => void openProjectModal());
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pm).toMatchObject({ mode: "new", aspect: "16:9", resolution: "720P" }));
    });
    expect(document.querySelectorAll("#pm-aspect .pm-opt")).toHaveLength(6);
    expect(document.querySelector('#pm-aspect .pm-opt[data-aspect="16:9"]')).toHaveClass("on");
    expect(document.querySelectorAll("#pm-resolution .pm-opt")).toHaveLength(3);
    expect(document.querySelector('#pm-resolution .pm-opt[data-resolution="720P"]')).toHaveClass("on");
    expect(document.getElementById("pm-cancel")).toHaveClass("hidden");
    expect(document.getElementById("pm-submit")).toHaveTextContent("创建项目");
    // 名称没填：提示，不发请求
    fireEvent.submit(document.getElementById("pm-form") as HTMLElement);
    expect(store.get().toasts.some((t) => t.text === "请填写项目名称")).toBe(true);
    expect(calls.filter((c) => c.method === "POST" && c.url === "/api/projects")).toHaveLength(0);
    // 填名称、选竖屏与高清
    fireEvent.change(document.getElementById("pm-name")!, { target: { value: "  春节短片  " } });
    fireEvent.click(document.querySelector('#pm-aspect .pm-opt[data-aspect="9:16"]') as HTMLElement);
    fireEvent.click(document.querySelector('#pm-resolution .pm-opt[data-resolution="1080P"]') as HTMLElement);
    expect(store.get().pm!.name).toBe("  春节短片  ");
    expect(store.get().pm!.aspect).toBe("9:16");
    expect(store.get().pm!.resolution).toBe("1080P");
    fireEvent.submit(document.getElementById("pm-form") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pm).toBeNull());
    });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pid).toBe("p9"));
    });
    const post = calls.find((c) => c.url === "/api/projects" && c.method === "POST");
    expect(jsonBody(post!.body)).toEqual({ name: "春节短片", aspect: "9:16", resolution: "1080P" });
    expect(store.get().project).toMatchObject({ project_id: "p9", name: "春节短片", aspect: "9:16", resolution: "1080P" });
    expect(store.get().sessions).toEqual([{ session_id: "s9", title: "创作会话" }]);
    expect(store.get().sid).toBe("s9");
    expect(localStorage.getItem("bv_pid")).toBe("p9");
    expect(store.get().toasts.some((t) => t.text === "项目「春节短片」已创建")).toBe(true);
  });

  it("分辨率选项带默认视频模型的每秒单价", () => {
    render(<ProjectModal />);
    act(() => store.set({ pm: { ...PM_NEW, prices: { "720P": 5, "1080P": 12 } } }));
    expect(document.querySelector('#pm-resolution .pm-opt[data-resolution="720P"]')).toHaveTextContent(`720P标准 · 约 ${yuan(5)}/秒`);
    expect(document.querySelector('#pm-resolution .pm-opt[data-resolution="480P"]')).not.toHaveTextContent("/秒");
  });

  it("修改项目：带入名称与规格并全选名称；取消修改回到新建；保存后提示并关闭", async () => {
    const { calls } = backend();
    render(<ProjectModal />);
    act(() => void openProjectModal("p1"));
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pm).toMatchObject({ mode: "edit", editPid: "p1", name: "产品宣传片" }));
    });
    expect(document.getElementById("pm-title")).toHaveTextContent("修改项目");
    expect(document.getElementById("pm-submit")).toHaveTextContent("保存修改");
    const name = document.getElementById("pm-name") as HTMLInputElement;
    expect(document.activeElement).toBe(name);
    expect(name.value).toBe("产品宣传片");
    expect(document.getElementById("pm-cancel")).not.toHaveClass("hidden");
    fireEvent.change(name, { target: { value: "产品宣传片 v2" } });
    fireEvent.click(document.querySelector('#pm-aspect .pm-opt[data-aspect="21:9"]') as HTMLElement);
    fireEvent.click(document.getElementById("pm-cancel") as HTMLElement);
    expect(store.get().pm).toMatchObject({ mode: "new", editPid: null, name: "" });
    expect((document.getElementById("pm-name") as HTMLInputElement).value).toBe("");
    // 保存修改
    act(() => void openProjectModal("p1"));
    fireEvent.change(document.getElementById("pm-name")!, { target: { value: "产品宣传片 v2" } });
    fireEvent.submit(document.getElementById("pm-form") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pm).toBeNull());
    });
    const patch = calls.find((c) => c.url === "/api/projects/p1" && c.method === "PATCH");
    expect(jsonBody(patch!.body)).toEqual({ name: "产品宣传片 v2", aspect: "16:9", resolution: "720P" });
    expect(store.get().toasts.some((t) => t.text.startsWith("项目设置"))).toBe(true);
  });

  it("已有项目列表：当前项目标出来；点行切换项目，行尾「修改」只改表单不切换", async () => {
    const { calls } = backend();
    render(<ProjectModal />);
    act(() => void openProjectModal());
    await act(async () => {
      await vi.waitFor(() => expect(document.querySelectorAll("#pm-list .pm-row")).toHaveLength(2));
    });
    expect(document.getElementById("pm-count")).toHaveTextContent("2 个");
    const cur = document.querySelector('#pm-list .pm-row[data-pid="p1"]') as HTMLElement;
    expect(cur).toHaveClass("on");
    expect(cur.querySelector(".pm-cur")).toHaveTextContent("当前");
    expect(cur.querySelector(".pm-row-sub")).toHaveTextContent("16:9 · 720P · 3 个镜头 · 1 个成片");
    // 点当前项目：只关弹窗
    fireEvent.click(cur);
    expect(store.get().pm).toBeNull();
    expect(store.get().pid).toBe("p1");
    // 点别的项目：切过去
    act(() => void openProjectModal());
    await act(async () => {
      await vi.waitFor(() => expect(document.querySelectorAll("#pm-list .pm-row")).toHaveLength(2));
    });
    fireEvent.click(document.querySelector('#pm-list .pm-row[data-pid="p2"]') as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pid).toBe("p2"));
    });
    expect(store.get().pm).toBeNull();
    expect(store.get().project).toMatchObject({ project_id: "p2", name: "新品预告" });
    expect(store.get().toasts.some((t) => t.text === "已切换到项目「新品预告」")).toBe(true);
    // 行尾「修改」：不触发整行切换
    act(() => void openProjectModal());
    await act(async () => {
      await vi.waitFor(() => expect(document.querySelectorAll("#pm-list .pm-row")).toHaveLength(2));
    });
    fireEvent.click(document.querySelector('#pm-list .pm-edit[data-edit="p1"]') as HTMLElement);
    expect(store.get().pm).toMatchObject({ mode: "edit", editPid: "p1", name: "产品宣传片" });
    expect(store.get().pid).toBe("p2");
  });

  it("有未保存的故事或剧本时切换项目要先确认；取消则留在当前项目", async () => {
    const { calls } = backend();
    render(<ProjectModal />);
    act(() => store.set({ storyDirty: true }));
    act(() => void openProjectModal());
    await act(async () => {
      await vi.waitFor(() => expect(document.querySelectorAll("#pm-list .pm-row")).toHaveLength(2));
    });
    fireEvent.click(document.querySelector('#pm-list .pm-row[data-pid="p2"]') as HTMLElement);
    expect(confirmStore.get().req!.msg).toContain("未保存的修改");
    act(() => settleConfirm(false));
    expect(store.get().pid).toBe("p1");
    expect(calls.filter((c) => c.url === "/api/projects/p2/sessions")).toHaveLength(0);
    fireEvent.click(document.querySelector('#pm-list .pm-row[data-pid="p2"]') as HTMLElement);
    act(() => settleConfirm(true));
    await act(async () => {
      await vi.waitFor(() => expect(store.get().pid).toBe("p2"));
    });
  });
});
