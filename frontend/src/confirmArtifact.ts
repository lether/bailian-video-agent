/* UI 便捷确认（故事 / 剧本 / 分镜）：落库后自动唤醒 Agent 继续产线 */
import { jpost } from "./api";
import { sendAgent } from "./send";
import { refreshWorkspace } from "./workspace";
import { toast } from "./util";

export type ArtifactKind = "brief" | "script" | "storyboard";

const URLS: Record<ArtifactKind, (id: string) => string> = {
  brief: (id) => `/api/briefs/${id}/confirm`,
  script: (id) => `/api/scripts/${id}/confirm`,
  storyboard: (id) => `/api/storyboards/${id}/confirm`,
};
const NAMES: Record<ArtifactKind, string> = { brief: "故事", script: "剧本", storyboard: "分镜" };

export async function confirmArtifact(kind: ArtifactKind, id: string): Promise<void> {
  try {
    await jpost(URLS[kind](id), {});
    toast(`${NAMES[kind]}已确认`, "ok");
    await refreshWorkspace();
    sendAgent(`我已在界面确认${NAMES[kind]}（id=${id}），请继续推进下一阶段。`);
  } catch (err: any) {
    toast(err.message, "err");
  }
}
