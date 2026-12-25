/* 单实例音频试听（角色卡 / 选择语音弹窗 / 素材卡 / 对话里的试听条共用） */
/* 浏览器（Safari 尤其严格）只放行「点击手势内发起」的播放：试听音频常在请求返回后才就绪（已脱离手势），
   所以在点击时先同步播一段静音解锁一个音频元素，之后复用它播放。Chrome 不需要这一步，对它也无副作用 */
const SILENT_WAV = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=";
let audioEl: HTMLAudioElement | null = null;

export function unlockAudio(): HTMLAudioElement | null {
  if (!audioEl) {
    try {
      audioEl = new Audio(SILENT_WAV);
      playAudio(audioEl); // 解锁失败不影响后续：真正播放时再按结果提示
    } catch {
      audioEl = null;
    }
  }
  return audioEl;
}

/* 播放：被浏览器拒绝（缺少手势/自动播放策略）或环境不支持时回调 onFail */
export function playAudio(au: HTMLAudioElement, onFail?: () => void): void {
  try {
    const p = au.play() as Promise<void> | undefined;
    if (p && typeof p.catch === "function") p.catch(() => onFail && onFail());
  } catch {
    if (onFail) onFail();
  }
}
