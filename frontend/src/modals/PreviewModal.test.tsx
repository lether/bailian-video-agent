import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PreviewModal } from "./PreviewModal";
import { confirmStore, settleConfirm } from "../confirm";
import { store } from "../state";
import { jsonBody, mockFetch, tail } from "../test/mockApi";
import { shortId, yuan } from "../util";

/* 预览弹层：任务失败详情、花费账本、Skills 工艺库、素材预览（按素材类型分视频 / 图片 / 音频） */
describe("PreviewModal", () => {
  beforeEach(() =>
    act(() => store.set({ preview: null, tasks: [], assets: [], ad: null, pid: "p1", toasts: [], vm: null })),
  );
  afterEach(() => vi.restoreAllMocks());

  it("没打开时整块不渲染；点关闭或点遮罩关闭", () => {
    render(<PreviewModal />);
    expect(document.getElementById("preview-modal")).toBeNull();
    act(() => store.set({ preview: { kind: "task", tid: "t1" } }));
    expect(document.getElementById("preview-modal")).toBeTruthy();
    fireEvent.click(document.getElementById("preview-modal") as HTMLElement); // 点在遮罩上
    expect(store.get().preview).toBeNull();
    act(() => store.set({ preview: { kind: "task", tid: "t1" } }));
    fireEvent.click(document.getElementById("preview-close") as HTMLElement);
    expect(store.get().preview).toBeNull();
    expect(document.getElementById("preview-modal")).toBeNull();
  });

  it("任务失败详情：错误码、详情、模型、状态与预估花费；没有下载入口", () => {
    const tid = "task-0abcdef123";
    act(() =>
      store.set({
        preview: { kind: "task", tid },
        tasks: [{ task_id: tid, error_code: "CONTENT_BLOCKED", error_msg: "画面含违规内容", model_id: "wan2.2-t2v", status: "CONTENT_BLOCKED", cost_est_cents: 120 }],
      }),
    );
    render(<PreviewModal />);
    expect(document.getElementById("preview-title")).toHaveTextContent(`任务失败 · ${shortId(tid)}`);
    const rows = document.querySelectorAll("#preview-body .errdetail .row");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent("CONTENT_BLOCKED");
    expect(rows[1]).toHaveTextContent("画面含违规内容");
    expect(rows[2]).toHaveTextContent("wan2.2-t2v");
    expect(rows[4]).toHaveTextContent(yuan(120));
    expect(document.getElementById("preview-download")).toBeNull();
  });

  it("花费账本：合计与逐笔明细；没有记录时给出提示", () => {
    act(() =>
      store.set({
        preview: {
          kind: "ledger",
          data: {
            spent_cents: 1234,
            entries: [
              { created_at: "2026-01-02T03:04:05", model_id: "qwen-image", spec: { size: "1024*1024" }, est_cents: 55, actual_cents: 50 },
              { created_at: "2026-01-03T10:00:00", model_id: "wan2.2", spec: { duration: 5 }, est_cents: 550, actual_cents: 500 },
            ],
          },
        },
      }),
    );
    render(<PreviewModal />);
    expect(document.querySelector("#preview-body .ledger .sum")).toHaveTextContent(`已花费 ${yuan(1234)} · 2 笔`);
    const rows = document.querySelectorAll("#preview-body .ledger tbody tr");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("01-02 03:04");
    expect(rows[0]).toHaveTextContent(yuan(55));
    expect(rows[1]).toHaveTextContent(yuan(500));
    act(() => store.set({ preview: { kind: "ledger", data: { spent_cents: 0, entries: [] } } }));
    expect(document.querySelector("#preview-body .ledger")).toHaveTextContent("暂无花费记录");
  });

  it("Skills 工艺库：启停、新建、删除自定义（先确认）；内置工艺不可删", async () => {
    const SK = [
      { name: "story-craft", enabled: true, description: "故事工艺", custom: false },
      { name: "my-style", enabled: false, description: "我的风格", custom: true },
    ];
    const list = (myEnabled: boolean) => [
      SK[0],
      { name: "my-style", enabled: myEnabled, description: "我的风格", custom: true },
    ];
    const { calls } = mockFetch((url, method) => {
      const t = tail(url);
      if (t === "skills" && method === "GET") return { skills: list(true) };
      if (t === "toggle") return {};
      if (t === "skills" && method === "POST") return { name: "my-style" };
      if (method === "DELETE") return {};
      return {};
    });
    act(() => store.set({ preview: { kind: "skills", rows: SK } }));
    render(<PreviewModal />);
    expect(document.getElementById("preview-title")).toHaveTextContent("Skills 工艺库");
    const rows = document.querySelectorAll("#skills-body .sk-row");
    expect(rows).toHaveLength(2);
    expect(document.querySelector('.sk-row[data-name="my-style"]')).toHaveClass("off");
    expect(document.querySelectorAll("#skills-body .sk-del")).toHaveLength(1); // 内置工艺没有删除钮

    // 启用自定义 Skill：先通知后台，再重新拉列表
    fireEvent.click(document.querySelector('.sk-row[data-name="my-style"] input[data-act="toggle"]') as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect((store.get().preview as any).rows.find((r: any) => r.name === "my-style").enabled).toBe(true));
    });
    const toggle = calls.find((c) => c.url === "/api/skills/my-style/toggle");
    expect(toggle).toBeTruthy();
    expect(toggle!.method).toBe("POST");
    expect(jsonBody(toggle!.body)).toEqual({ enabled: true });
    expect(calls.filter((c) => c.url === "/api/skills" && c.method === "GET")).toHaveLength(1); // 重新拉了一次列表

    // 新建：展开表单，名称与正文填好后保存，表单收起
    expect(document.getElementById("sk-form")).toHaveClass("hidden");
    fireEvent.click(document.getElementById("sk-new-btn") as HTMLElement);
    expect(document.getElementById("sk-form")).not.toHaveClass("hidden");
    fireEvent.change(document.getElementById("sk-name")!, { target: { value: "brand-tone" } });
    fireEvent.change(document.getElementById("sk-desc")!, { target: { value: "品牌调性" } });
    fireEvent.change(document.getElementById("sk-content")!, { target: { value: "# 规范\n统一色调" } });
    fireEvent.click(document.getElementById("sk-save") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text.startsWith("Skill brand-tone"))).toBe(true));
    });
    expect(document.getElementById("sk-form")).toHaveClass("hidden"); // 保存成功后表单收起
    const create = calls.find((c) => c.url === "/api/skills" && c.method === "POST");
    expect(jsonBody(create!.body)).toEqual({ name: "brand-tone", description: "品牌调性", content: "# 规范\n统一色调" });
    expect(store.get().toasts.some((t) => t.text === "Skill brand-tone 已创建，下一轮对话即生效")).toBe(true);

    // 删除：先弹确认框，确认后才发请求
    fireEvent.click(document.querySelector('.sk-row[data-name="my-style"] .sk-del') as HTMLElement);
    expect(confirmStore.get().req!.msg).toContain("删除自定义 Skill「my-style」");
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(0);
    act(() => settleConfirm(true));
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "已删除")).toBe(true));
    });
    const del = calls.find((c) => c.method === "DELETE");
    expect(del!.url).toBe("/api/skills/my-style");
  });

  it("素材预览：视频 / 图片 / 音频各用对应的标签，标题取描述，带下载链接", () => {
    act(() =>
      store.set({
        assets: [
          { id: "v1", kind: "video", description: "开场镜头" },
          { id: "img1", kind: "image", description: "定妆照" },
          { id: "au1", kind: "audio", description: "旁白配音" },
        ],
        preview: { kind: "asset", aid: "v1" },
      }),
    );
    render(<PreviewModal />);
    expect(document.getElementById("preview-title")).toHaveTextContent("开场镜头");
    expect(document.querySelector("#preview-body video")).toHaveAttribute("src", "/api/assets/v1/file");
    expect(document.getElementById("preview-download")).toHaveAttribute("href", "/api/assets/v1/file");
    act(() => store.set({ preview: { kind: "asset", aid: "img1" } }));
    expect(document.querySelector("#preview-body img")).toHaveAttribute("src", "/api/assets/img1/file");
    expect(document.querySelector(".modal-card")).not.toHaveClass("ad-mode");
    act(() => store.set({ preview: { kind: "asset", aid: "au1" } }));
    expect(document.querySelector("#preview-body audio")).toHaveAttribute("src", "/api/assets/au1/file");
    // 素材被删除：弹层自动关闭
    act(() => store.set({ assets: [] }));
    expect(store.get().preview).toBeNull();
    expect(document.getElementById("preview-modal")).toBeNull();
  });
});
