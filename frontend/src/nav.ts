/* 视图切换与地址栏参数 */
import { store, VIEWS, ViewName } from "./state";

export const linkParam = (k: string): string | null => new URLSearchParams(location.search).get(k);
/* 切到指定视图：六个视图常驻挂载，由 view 决定哪个在前台（各视图自行在切到前台时补算版面） */
export function go(view: ViewName): void {
  if (store.get().view !== view) store.set({ view });
}
export const isView = (v: string | null): v is ViewName => !!v && (VIEWS as string[]).includes(v);
