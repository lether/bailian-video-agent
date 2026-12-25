/* 入口：挂载 React 根组件。样式沿用工作台的 style.css（页面结构、class 与 id 同旧版一致）；
   初始化（加载项目与会话、连接事件流）在根组件挂载后进行，各视图随状态仓库的更新自动刷新 */
import { createRoot } from "react-dom/client";
import App from "./App";
import { initApp } from "./boot";
import "./style.css";

createRoot(document.getElementById("root") as HTMLElement).render(<App />);
void initApp();
