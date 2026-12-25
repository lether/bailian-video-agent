/* 启动：加载项目与会话，按地址栏参数定位到指定视图 */
import { go, isView, linkParam } from "./nav";
import { loadProjects } from "./project";
import { toast } from "./util";

export async function initApp(): Promise<void> {
  try {
    await loadProjects();
  } catch (err: any) {
    toast("初始化失败：" + err.message, "err");
    return;
  }
  // 深链指定初始视图（如 ?view=prompt）：项目加载后再切换
  const v = linkParam("view");
  if (isView(v)) go(v);
}
