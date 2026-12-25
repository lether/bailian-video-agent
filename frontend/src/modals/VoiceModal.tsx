/* 「选择语音」弹窗（#voice-modal）：叠在素材工作台之上。
   「浏览声音」：百炼预置音色目录（搜索 + 性别/语言/口音/年龄筛选），点 ▶ 试听，「使用」即设为该角色音色；
   「该角色的声音」：上传声音样本（点击或拖拽）与该角色已有样本（切换使用/删除）。
   弹窗状态 vm 只在打开期间存在（见 voice.ts），关闭即整块卸载 */
import { useRef, useState, type ChangeEvent } from "react";
import { VM_SOURCE } from "../assetModel";
import { store } from "../state";
import { useStore } from "../store";
import { fmtT } from "../util";
import {
  closeVoiceModal,
  stopVmAudio,
  vmBindSample,
  vmDelete,
  vmFiltered,
  vmOption,
  vmPlayKey,
  vmSamples,
  vmSampleName,
  vmSet,
  vmTags,
  vmUpload,
  vmUse,
} from "../voice";

export function VoiceModal() {
  const vm = useStore(store, (s) => s.vm);
  const assets = useStore(store, (s) => s.assets);
  const voices = useStore(store, (s) => s.voices);
  const [drag, setDrag] = useState(false); // 文件正拖在上传区上
  const fileRef = useRef<HTMLInputElement | null>(null);
  if (!vm) return null;

  const c = vm.catalog;
  const bound = (voices || {})[vm.name] || "";
  const onFile = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (f) void vmUpload(f);
  };

  const browse = (
    <>
      <div className="vm-bar">
        <input className="vm-search" id="vm-q" placeholder="搜索声音：名字、风格、用途…" value={vm.q} onChange={(e) => vmSet({ q: e.target.value })} />
        <div className="vsegs">
          {(
            [
              ["", "全部"],
              ["m", "男声"],
              ["f", "女声"],
            ] as [string, string][]
          ).map(([g, lb]) => (
            <button type="button" key={g || "all"} className={"vseg" + (vm.g === g ? " on" : "")} data-vg={g} onClick={() => vmSet({ g })}>
              {lb}
            </button>
          ))}
        </div>
        {c && (
          <>
            <select id="vm-lang" title="语言" value={vm.lang} onChange={(e) => vmSet({ lang: e.target.value })}>
              <option value="">所有语言</option>
              {vmOption(c.languages).map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
            <select id="vm-accent" title="口音" value={vm.accent} onChange={(e) => vmSet({ accent: e.target.value })}>
              <option value="">所有口音</option>
              {vmOption(c.accents).map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
            <select id="vm-age" title="年龄" value={vm.age} onChange={(e) => vmSet({ age: e.target.value })}>
              <option value="">所有年龄</option>
              {vmOption(c.ages).map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
          </>
        )}
      </div>
      <div className="vm-count">{c ? `${vmFiltered(vm).length} 个语音` : ""}</div>
      <div className="vm-list" id="vm-list">
        {!c ? (
          <div className="vm-empty">{vm.catErr || "音色目录加载中…"}</div>
        ) : vmFiltered(vm).length ? (
          vmFiltered(vm).map((v: any) => (
            <div className="vrow" key={v.voice}>
              <PlayBtn vmk={"p:" + v.voice} voice={v.voice} />
              <div className="vinfo">
                <div className="vname">{v.name}</div>
                <div className="vdesc">
                  {v.trait || ""}
                  {v.scene ? " · " + v.scene : ""}
                </div>
              </div>
              <div className="vtags">
                {vmTags(v).map((t) => (
                  <span className="vtag" key={t}>
                    {t}
                  </span>
                ))}
              </div>
              <button type="button" className="gbtn pri vuse" data-vuse={v.voice} disabled={vm.busy === v.voice} onClick={() => void vmUse(v.voice)}>
                {vm.busy === v.voice ? "设置中…" : "使用"}
              </button>
            </div>
          ))
        ) : (
          <div className="vm-empty">没有符合条件的声音，换个筛选或关键词试试</div>
        )}
      </div>
    </>
  );

  const mine = (
    <>
      <div
        className={"vm-up" + (drag ? " drag" : "")}
        id="vm-up"
        onClick={() => fileRef.current && fileRef.current.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setDrag(true);
        }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDrag(false);
          const f = e.dataTransfer ? e.dataTransfer.files[0] : null;
          if (f) void vmUpload(f);
        }}
      >
        <b>{vm.busy === "upload" ? "上传中…" : "上传音频样本"}</b>
        <span className="hint">MP3、WAV 或 M4A，2–45 秒的清晰人声；点击选择或拖拽到此处</span>
      </div>
      <div className="vm-note">
        声音样本只用来借鉴音色：该角色出镜的镜头生成台词时参考这段声音，不会照读样本内容。也可以在「浏览声音」里直接选百炼预置音色。
      </div>
      <div className="vm-list">
        {vmSamples(assets, vm, voices).length ? (
          vmSamples(assets, vm, voices).map((x: any) => {
            const cur = x.id === bound;
            return (
              <div className={"vrow" + (cur ? " cur" : "")} key={x.id}>
                <PlayBtn vmk={"s:" + x.id} sp={x.id} />
                <div className="vinfo">
                  <div className="vname">{vmSampleName(x)}</div>
                  <div className="vdesc" title={x.voice_error || ""}>
                    {`${VM_SOURCE[x.voice_source] || "音频样本"}${x.duration_sec ? " · " + fmtT(x.duration_sec) : ""}${x.voice_ok === false ? " · 不可用作音色" : ""}`}
                  </div>
                </div>
                <div className="vtags">
                  {cur ? (
                    <span className="vtag cur">使用中</span>
                  ) : x.voice_ok === false ? null : (
                    <button type="button" className="gbtn vuse" data-vbind={x.id} onClick={() => void vmBindSample(x.id)}>
                      使用
                    </button>
                  )}
                </div>
                <button type="button" className="vx" data-vdel={x.id} title="删除样本" onClick={() => void vmDelete(x.id)}>
                  ✕
                </button>
              </div>
            );
          })
        ) : (
          <div className="vm-empty">暂无声音样本</div>
        )}
      </div>
    </>
  );

  return (
    <div
      className="modal"
      id="voice-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeVoiceModal();
      }}
    >
      <div className="modal-card voice-card">
        <div className="modal-head">
          <b id="voice-title">选择语音</b>
          <span className="voice-sub" id="voice-sub">
            {vm.name ? `预览并选择「${vm.name}」的语音` : "预览并选择角色的语音"}
          </span>
          <span className="spacer" />
          <button type="button" className="icobtn" id="voice-close" onClick={closeVoiceModal}>
            ✕
          </button>
        </div>
        <div className="voice-tabs">
          <button
            type="button"
            className={"voice-tab" + (vm.tab === "browse" ? " on" : "")}
            data-vtab="browse"
            onClick={() => {
              stopVmAudio();
              setDrag(false);
              vmSet({ tab: "browse" });
            }}
          >
            浏览声音
          </button>
          <button
            type="button"
            className={"voice-tab" + (vm.tab === "mine" ? " on" : "")}
            data-vtab="mine"
            onClick={() => {
              stopVmAudio();
              setDrag(false);
              vmSet({ tab: "mine" });
            }}
          >
            该角色的声音
          </button>
        </div>
        <div className="voice-body" id="voice-body">
          {vm.tab === "mine" ? mine : browse}
        </div>
        <input
          type="file"
          accept=".mp3,.wav,.m4a,audio/mpeg,audio/wav,audio/x-m4a,audio/mp4"
          id="vm-file"
          className="hidden"
          ref={fileRef}
          onChange={onFile}
        />
      </div>
    </div>
  );
}

/* 试听按钮：首次试听预置音色要后端现合成，音频就绪前显示「…」 */
function PlayBtn({ vmk, voice, sp }: { vmk: string; voice?: string; sp?: string }) {
  const vm = useStore(store, (s) => s.vm);
  const playing = !!vm && vm.playing === vmk;
  return (
    <button
      type="button"
      className={"vplay" + (playing ? " on" : "")}
      data-vk={vmk}
      data-vp={voice}
      data-vsp={sp}
      title="试听"
      onClick={() => void vmPlayKey(vmk, voice)}
    >
      {playing && vm ? (vm.ready ? "❚❚ 暂停" : "…") : "▶ 试听"}
    </button>
  );
}
