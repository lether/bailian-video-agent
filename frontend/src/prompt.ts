/* 提示词视图的数据动作：常驻编辑框的保存。视图只负责渲染与分发事件 */
import { jpost } from "./api";
import { store } from "./state";
import { toast } from "./util";

/* 提示词常驻编辑框保存（innerText 序列化，芯片原子不可拆）：提示词落库即可生成，旧的检查结论作废，产物保留。
   返回是否已按服务端回填更新本镜（false = 未改动 / 校验未过 / 请求失败，编辑框应还原为已保存的提示词） */
export async function savePromptDesc(i: number, text: string): Promise<boolean> {
  const s = store.get();
  const shot = s.sb && s.sb.shots ? s.sb.shots[i] : null;
  store.set({ promptEdit: null });
  if (!shot) return false;
  const val = (text || "").replace(/\u00a0/g, " ").trim();
  if (!val) {
    toast("提示词不能为空，已还原", "err");
    return false;
  }
  if (val === shot.prompt) return false;
  if (shot.status === "generating") {
    toast("该镜正在生成，完成后再改提示词", "err");
    return false;
  }
  try {
    const d = await jpost(`/api/shots/${shot.shot_id}/prompt`, { prompt: val });
    // 回填服务端落库的提示词（素材绑定之后的音色参考句按当前角色音色绑定重写）、随之更新的引用音频与引用素材
    // （正文改了，按名字附带的设定图跟着变：refs 为合并口径，auto_refs 标出其中按需附带的部分）；
    // audio_order = 提示词里 @音频N 对应的音频数组（悬停试听按它找到素材），后端没给时沿用已有的
    const cur = store.get().sb;
    const k = cur && cur.shots ? cur.shots.findIndex((x: any) => x.shot_id === shot.shot_id) : -1;
    if (cur && k >= 0) {
      const shots = cur.shots.slice();
      shots[k] = {
        ...shots[k],
        prompt: d.prompt,
        last_review: {},
        refs: Array.isArray(d.refs) ? d.refs : shots[k].refs,
        auto_refs: Array.isArray(d.auto_refs) ? d.auto_refs : [],
        audio_refs: d.audio_refs || [],
        voice_refs: d.voice_refs || [],
        voice_note: d.voice_note || "",
        audio_order: Array.isArray(d.audio_order) ? d.audio_order : shots[k].audio_order,
      };
      store.set({ sb: { ...cur, shots } });
    }
    toast("提示词已保存，可直接生成", "ok");
    return true;
  } catch (err: any) {
    toast(err.message, "err");
    return false;
  }
}
