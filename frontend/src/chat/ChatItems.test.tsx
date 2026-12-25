import { act, fireEvent, render } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { ChatItems } from "./ChatItems";
import { aiTurn, addUser, addSys, renderGate, traceStep, voiceResultCard, workerBlock, workerStep } from "../chat";
import { mdToHtml } from "../markdown";
import { store } from "../state";
import { mockFetch } from "../test/mockApi";

/* 聊天条目渲染：用户 / 系统消息、回复气泡、Worker 嵌套块、试听条、确认闸门 */
describe("ChatItems", () => {
  beforeEach(() => {
    act(() =>
      store.set({
        chat: [],
        sid: "s1",
        adAudioId: null,
        gateTurnId: null,
        streamTurnId: null,
        workerTurn: {},
        workerBlockId: {},
        workerCalls: {},
        toasts: [],
      }),
    );
  });

  it("用户 / 系统条目原样输出；回复气泡按 Markdown 渲染并带复制按钮", () => {
    addUser("你好", "2026-01-01T08:00:00");
    addSys("会话已恢复");
    aiTurn("# 标题\n\n正文 **加粗**");
    const items = store.get().chat;
    render(<ChatItems items={items} />);
    expect(document.querySelectorAll(".msg.user")).toHaveLength(1);
    expect(document.querySelector(".msg.user")).toHaveTextContent("你好");
    expect(document.querySelector(".msg.user .msg-time")).toBeTruthy();
    expect(document.querySelector(".msg.sys")).toHaveTextContent("会话已恢复");
    const ai = document.querySelector(".msg.ai") as HTMLElement;
    expect(ai.querySelector(".who .badge")).toHaveTextContent("AI 导演");
    expect(ai.querySelector(".bubble")!.innerHTML).toBe(mdToHtml("# 标题\n\n正文 **加粗**"));
    expect(ai.querySelector(".msg-copy")).toBeTruthy();
  });

  it("没有气泡的回复只有身份行；执行轨迹默认折叠，里面的 HTML 行原样插入", () => {
    const turn = aiTurn(null);
    act(() => traceStep(turn, "🔧 <b>检索素材</b> 已完成", "ok"));
    render(<ChatItems items={store.get().chat} />);
    expect(document.querySelector(".bubble")).toBeNull();
    expect(document.querySelector(".msg-copy")).toBeNull();
    const det = document.querySelector("details.trace") as HTMLDetailsElement;
    expect(det).not.toHaveAttribute("open");
    expect(det.querySelector("summary")).toHaveTextContent("执行轨迹");
    expect(det.querySelector(".steps .ok")!.innerHTML).toBe("🔧 <b>检索素材</b> 已完成");
  });

  it("Worker 嵌套块：角色名、任务与步骤行；折叠状态写回状态仓库", () => {
    const turn = aiTurn(null);
    act(() => {
      store.set({ streamTurnId: turn });
      workerBlock({ role: "screenwriter", task: "写第一场" });
      workerStep("screenwriter", "🔧 draft <span>第 1 步</span>", "ok");
    });
    render(<ChatItems items={store.get().chat} />);
    const blk = document.querySelector("details.worker") as HTMLDetailsElement;
    expect(blk).toHaveAttribute("open"); // Worker 执行中默认展开
    expect(blk.querySelector("summary")).toHaveTextContent("编剧 Worker");
    expect(blk.querySelector(".steps")).toHaveTextContent("📋 写第一场");
    expect(blk.querySelector(".steps .ok")!.innerHTML).toBe("🔧 draft <span>第 1 步</span>");
    const blockId = store.get().workerBlockId.screenwriter;
    act(() => {
      blk.open = false;
      fireEvent(blk, new Event("toggle")); // fireEvent 的类型表里没有 toggle
    });
    const t: any = store.get().chat.find((c) => c.id === turn);
    expect(t.trace.rows.find((r: any) => r.id === blockId).open).toBe(false);
  });

  it("试听条与角色卡共用一个播放实例：再点一次停止", () => {
    const turn = aiTurn("已生成音色");
    act(() => voiceResultCard(turn, "voice_design", '{"asset_id": "abcdef1234", "character": "阿满"}'));
    render(<ChatItems items={store.get().chat} />);
    const chip = document.querySelector(".vchip") as HTMLElement;
    expect(chip).toHaveTextContent("▶ 试听「阿满」的音色");
    fireEvent.click(chip);
    expect(store.get().adAudioId).toBe("abcdef1234");
    expect(document.querySelector(".vchip")).toHaveTextContent("❚❚ 暂停");
    expect(document.querySelector(".vchip")).toHaveClass("on");
    fireEvent.click(document.querySelector(".vchip") as HTMLElement);
    expect(store.get().adAudioId).toBeNull();
    expect(document.querySelector(".vchip")).toHaveTextContent("▶ 试听「阿满」的音色");
  });

  it("确认闸门：确认后退回后台并提示；闸门卡片从对话里撤下", async () => {
    renderGate({ reason: "budget", detail: { message: "已超出预算 10%" } });
    render(<ChatItems items={store.get().chat} />);
    expect(document.querySelector(".gate .gt")).toHaveTextContent("需要你确认：预算超限");
    expect(document.querySelector(".gate .gd")).toHaveTextContent("已超出预算 10%");
    const { calls } = mockFetch(() => ({}));
    fireEvent.click(document.querySelector(".gate .row .gbtn.pri") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(calls).toHaveLength(1));
    });
    expect(calls[0].url).toBe("/api/sessions/s1/confirmations");
    expect(JSON.parse(calls[0].body)).toEqual({ approved: true });
    expect(store.get().gateTurnId).toBeNull();
    expect(store.get().busy).toBe(true);
    expect(store.get().chat.some((c) => c.k === "sys" && c.text === "已确认，Agent 继续执行…")).toBe(true);
  });
});
