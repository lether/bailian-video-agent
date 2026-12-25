/* 整页组装：顶栏 + 左侧六个常驻视图（只切前台）+ 右栏对话；弹层（预览 / 选择语音 / 项目）、参考图浮层、确认框与提示条挂在最外层。
   全局按键：剪辑工作台的快捷键优先（见 timeline/tlInteract.ts）；Esc 关闭最上层的弹窗（确认框打开时归确认框处理），
   没有弹层时 Esc 停止当前生成（见 send.escStop） */
import { useEffect } from "react";
import { ChatPanel } from "./chat/ChatPanel";
import { confirmStore } from "./confirm";
import { PreviewModal } from "./modals/PreviewModal";
import { ProjectModal } from "./modals/ProjectModal";
import { VoiceModal } from "./modals/VoiceModal";
import { closeProjectModal } from "./project";
import { escStop } from "./send";
import { store } from "./state";
import { tlKeys } from "./timeline/tlInteract";
import { McPop } from "./ui/McPop";
import { ConfirmDialog } from "./ui/ConfirmDialog";
import { Toasts } from "./ui/Toasts";
import { AssetsView } from "./views/AssetsView";
import { MediaView } from "./views/MediaView";
import { PromptView } from "./views/PromptView";
import { ScriptView } from "./views/ScriptView";
import { StoryView } from "./views/StoryView";
import { TimelineView } from "./views/TimelineView";
import { Topbar } from "./views/Topbar";
import { closeVoiceModal } from "./voice";

export default function App() {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (tlKeys(e)) return; // 剪辑工作台已经处理
      if (e.key !== "Escape" || confirmStore.get().req) return;
      // 语音弹窗叠在素材工作台上：先关它，再轮到项目弹窗
      if (store.get().vm) closeVoiceModal();
      else if (store.get().pm) closeProjectModal();
      else escStop(e); // 没有弹层挡着：运行中 / 待确认时 Esc 即停止
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  return (
    <div className="app">
      <Topbar />
      <div className="body">
        <div className="panel main">
          <PromptView />
          <StoryView />
          <ScriptView />
          <AssetsView />
          <MediaView />
          <TimelineView />
        </div>
        <ChatPanel />
      </div>
      <PreviewModal />
      <VoiceModal />
      <ProjectModal />
      <McPop />
      <ConfirmDialog />
      <Toasts />
    </div>
  );
}
