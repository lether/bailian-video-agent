import { act, fireEvent, render } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { TaskBox } from "./TaskBox";
import { store } from "../state";

/* 任务框：条目不在界面里写死，渲染后端按产线需要下发的待办清单（/stage 的 items）——
   所在阶段展开到逐项（正在生成 / 待生成 / 待确认 / 失败），其余阶段各一行；标题行显示任务名与状态，可折叠 */
describe("TaskBox", () => {
  beforeEach(() => {
    act(() =>
      store.set({
        project: { name: "汽车短片" },
        stage: null,
        brief: null,
        script: null,
        sb: null,
        busy: false,
        paused: false,
        stopping: false,
        gateTurnId: null,
        taskOpen: true,
      }),
    );
  });

  const rows = () => [...document.querySelectorAll<HTMLElement>(".tb-step")];
  const stat = () => document.querySelector(".tb-stat");

  it("没有拉到产线阶段时不显示", () => {
    render(<TaskBox />);
    expect(document.getElementById("task-box")).toBeNull();
    act(() => store.set({ stage: {} }));
    expect(document.getElementById("task-box")).toBeNull();
  });

  it("生成素材时列出待生成的设定图：正在生成的转圈并标明，排在后面的只是待生成，等色调卡的写明缘由", () => {
    act(() =>
      store.set({
        stage: {
          stage: "S3", label: "资产准备", mode: "longform",
          items: [
            { stage: "S1", label: "故事与简报", status: "done", note: "3 章" },
            { stage: "S2", label: "剧本", status: "done", note: "8 镜" },
            {
              stage: "S3", label: "资产准备",
              items: [
                { label: "全片色调卡", status: "running" },
                { label: "角色设定图：主角", status: "pending" },
                { label: "场景图：窗台", status: "waiting", note: "等色调卡" },
              ],
            },
            { stage: "S4", label: "分镜", status: "pending" },
            { stage: "S6", label: "逐镜生成", status: "pending", note: "8 镜" },
            { stage: "S8", label: "剪辑合成", status: "pending" },
            { stage: "S9", label: "成片交付", status: "pending" },
          ],
        },
        busy: true,
      }),
    );
    render(<TaskBox />);
    expect(document.querySelector(".tb-title")).toHaveTextContent("任务：《汽车短片》");
    expect(stat()).toHaveTextContent("进行中 2/9"); // 已完成的阶段与条目 / 全部
    expect(rows().map((r) => r.getAttribute("data-step"))).toEqual(["S1", "S2", "S3", "S3", "S3", "S3", "S4", "S6", "S8", "S9"]);
    expect(rows()[0]).toHaveTextContent("故事与简报3 章");
    expect(rows()[2]).toHaveClass("run");
    expect(rows()[2]).toHaveTextContent("资产准备0/3");
    expect(rows()[3].querySelector(".tb-spin")).toBeTruthy(); // 有在途出图任务：转圈
    expect(rows()[3].querySelector(".tb-tag")).toHaveTextContent("正在生成");
    expect(rows()[4].querySelector(".tb-spin")).toBeNull(); // 没有在途任务：只是待生成
    expect(rows()[5]).toHaveClass("wait");
    expect(rows()[5]).toHaveTextContent("场景图：窗台等色调卡");
  });

  it("逐镜生成时每个镜头一条：之前的阶段收成一行，在途的镜头转圈，失败的标失败，回合结束后在途任务仍转圈", () => {
    act(() =>
      store.set({
        stage: {
          stage: "S6", label: "逐镜生成", mode: "longform",
          items: [
            { stage: "S1", label: "故事与简报", status: "done", note: "3 章" },
            { stage: "S2", label: "剧本", status: "done", note: "8 镜" },
            { stage: "S3", label: "资产准备", status: "done", note: "5 项" },
            { stage: "S4", label: "分镜", status: "done", note: "v1 · 4 镜" },
            {
              stage: "S6", label: "逐镜生成",
              items: [
                { label: "镜头 0", status: "done", note: "4s" },
                { label: "镜头 1", status: "running", note: "4s" },
                { label: "镜头 2", status: "failed", note: "4s" },
                { label: "镜头 3", status: "pending", note: "4s" },
              ],
            },
            { stage: "S8", label: "剪辑合成", status: "pending" },
            { stage: "S9", label: "成片交付", status: "pending" },
          ],
        },
        busy: true,
      }),
    );
    render(<TaskBox />);
    expect(stat()).toHaveTextContent("进行中 5/10");
    expect(rows().map((r) => r.getAttribute("data-step"))).toEqual(["fold", "S6", "S6", "S6", "S6", "S6", "S8", "S9"]);
    expect(rows()[0]).toHaveTextContent("前 4 步已完成");
    expect(rows()[0]).toHaveAttribute("title", "故事与简报、剧本、资产准备、分镜");
    expect(rows()[1]).toHaveClass("run");
    expect(rows()[1]).toHaveTextContent("逐镜生成1/4");
    expect(rows()[2]).toHaveTextContent("镜头 04s");
    expect(rows()[3].querySelector(".tb-tag")).toHaveTextContent("正在生成");
    expect(rows()[4]).toHaveClass("fail");
    expect(rows()[4].querySelector(".tb-tag")).toHaveTextContent("失败");
    expect(rows()[5].querySelector(".tb-spin")).toBeNull(); // 排在后面的镜头：还没轮到
    act(() => store.set({ busy: false }));
    expect(stat()).toHaveTextContent("等待指示");
    expect(rows()[3].querySelector(".tb-spin")).toBeTruthy(); // 回合结束不等于任务结束：在途的镜头照旧转圈
  });

  it("等用户确认时当前条目标待确认；问题栏弹出、暂停、交付完成各有状态", () => {
    act(() =>
      store.set({
        stage: {
          stage: "S2", label: "剧本", mode: "longform",
          items: [
            { stage: "S1", label: "故事与简报", status: "done", note: "3 章" },
            { stage: "S2", label: "剧本", items: [{ label: "剧本", status: "waiting", note: "待确认" }] },
            { stage: "S3", label: "资产准备", status: "pending", note: "5 项" },
          ],
        },
      }),
    );
    render(<TaskBox />);
    expect(stat()).toHaveTextContent("等待指示");
    const cur = document.querySelector('.tb-step[data-step="S2"]') as HTMLElement;
    expect(cur).toHaveClass("wait");
    expect(cur.querySelector(".tb-spin")).toBeNull();
    expect(cur).toHaveTextContent("剧本待确认");
    act(() => store.set({ gateTurnId: 3 }));
    expect(stat()).toHaveTextContent("等待确认");
    act(() => store.set({ gateTurnId: null, paused: true }));
    expect(stat()).toHaveTextContent("已暂停");
    act(() =>
      store.set({
        paused: false,
        stage: {
          stage: "S9", label: "交付", mode: "longform",
          items: [
            { stage: "S8", label: "剪辑合成", status: "done" },
            { stage: "S9", label: "成片交付", items: [{ label: "成片交付", status: "done" }] },
          ],
        },
      }),
    );
    expect(stat()).toHaveTextContent("已完成");
    expect(rows().map((r) => r.getAttribute("data-step"))).toEqual(["S8", "S9"]);
  });

  it("直达模式只列经过的阶段；回合进行中当前阶段唯一的待办就是正在做的事", () => {
    act(() =>
      store.set({
        stage: {
          stage: "S1", label: "主题规划", mode: "direct",
          items: [
            { stage: "S4", label: "分镜", status: "done", note: "v1 · 2 镜" },
            {
              stage: "S6", label: "逐镜生成",
              items: [
                { label: "镜头 0", status: "done", note: "4s" },
                { label: "镜头 1", status: "pending", note: "4s" },
              ],
            },
            { stage: "S8", label: "剪辑合成", status: "pending" },
            { stage: "S9", label: "成片交付", status: "pending" },
          ],
        },
        busy: true,
      }),
    );
    render(<TaskBox />);
    expect(stat()).toHaveTextContent("进行中 2/5");
    expect(rows().map((r) => r.getAttribute("data-step"))).toEqual(["S4", "S6", "S6", "S6", "S8", "S9"]);
    expect(rows()[3]).toHaveTextContent("镜头 1进行中4s");
    expect(rows()[3].querySelector(".tb-spin")).toBeTruthy();
    expect(rows()[3].querySelector(".tb-tag")).toHaveTextContent("进行中");
  });

  it("后端还没下发清单时只显示标题行；点标题行折叠后带上当前阶段名，再点展开", () => {
    act(() => store.set({ stage: { stage: "S2", label: "剧本", mode: "longform" } }));
    render(<TaskBox />);
    expect(document.querySelector(".tb-steps")).toBeNull();
    fireEvent.click(document.getElementById("task-toggle") as HTMLElement);
    expect(store.get().taskOpen).toBe(false);
    expect(stat()).toHaveTextContent("等待指示 · 剧本");
    act(() =>
      store.set({
        stage: {
          stage: "S2", label: "剧本", mode: "longform",
          items: [
            { stage: "S1", label: "故事与简报", status: "done" },
            { stage: "S2", label: "剧本", items: [{ label: "剧本", status: "pending" }] },
          ],
        },
      }),
    );
    fireEvent.click(document.getElementById("task-toggle") as HTMLElement);
    expect(store.get().taskOpen).toBe(true);
    expect(stat()).toHaveTextContent("等待指示");
    expect(rows().map((r) => r.getAttribute("data-step"))).toEqual(["S1", "S2"]);
  });
});
