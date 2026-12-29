/* 素材工作台（预览弹层里的图片精修窗口）：改描述直接在这里出新版本，不经对话。
   左栏描述 / 标签 / 角色卡语音 / 删除，右栏图片（版本切换、重新生成）+ 底部输入框（参考图 / 描述 / 模型 / 尺寸）。
   描述与标签「点文字即改，失焦自动保存」：输入框只在编辑期间挂载，Esc 取消不保存，⌘/Ctrl+Enter 立即保存 */
import { useLayoutEffect, useRef, type ChangeEvent, type KeyboardEvent } from "react";
import { adCharName, assetById, assetName, inCharacterGroup } from "../assetModel";
import {
  AD_SIZES,
  adBindVoice,
  adCost,
  adDelete,
  adDesignVoice,
  adGenerate,
  adGoVersion,
  adApplyTalk,
  adRevise,
  adSaveCharacter,
  adSaveDescription,
  adSaveTags,
  adSet,
  adTime,
  adUploadRef,
  adVersions,
  openAssetEditor,
  toggleAdAudio,
} from "../assetEditor";
import { unlockAudio } from "../audio";
import { store } from "../state";
import { useStore } from "../store";
import { yuan } from "../util";
import { openVoiceModal } from "../voice";

const AD_VOICE_PRESETS: [string, string][] = [
  ["沉稳男声", "沉稳的中年男性，语速缓慢，音色低沉有磁性，适合叙事解说"],
  ["清亮少女", "清亮的少女音，语速轻快，语气活泼自然"],
  ["温柔女声", "温柔的年轻女性，声音柔和温暖，语速适中，语气亲切"],
  ["低沉老者", "苍老的男性长者，声音低沉沙哑，语速缓慢，语气平和"],
  ["活泼孩童", "活泼的孩童，声音清脆响亮，语气天真好奇"],
  ["浑厚旁白", "浑厚的男声，字正腔圆，语气庄重，适合纪录片解说"],
];

export function AssetEditorView({ a }: { a: any }) {
  const got = useStore(store, (s) => ({
    st: s.ad,
    models: s.models,
    assets: s.assets,
    script: s.script,
    sb: s.sb,
    voices: s.voices,
    playing: s.adAudioId,
  }));
  const { st, models, assets, script, sb, voices, playing } = got;
  const descRef = useRef<HTMLTextAreaElement | null>(null);
  const tagsRef = useRef<HTMLInputElement | null>(null);
  const vPromptRef = useRef<HTMLTextAreaElement | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const descCancelled = useRef(false); // 本轮编辑被 Esc 取消：随后的失焦不保存
  const tagsCancelled = useRef(false);
  const editDesc = !!st && st.editDesc;
  const editTags = !!st && st.editTags;

  // 进入编辑态时聚焦：描述的光标放到末尾，标签全选
  useLayoutEffect(() => {
    const el = descRef.current;
    if (!editDesc || !el) return;
    descCancelled.current = false;
    el.focus();
    el.setSelectionRange(el.value.length, el.value.length);
  }, [editDesc]);
  useLayoutEffect(() => {
    const el = tagsRef.current;
    if (!editTags || !el) return;
    tagsCancelled.current = false;
    el.focus();
    el.select();
  }, [editTags]);

  if (!st) return null;
  const url = `/api/assets/${a.id}/file`;
  const spec = (sb && sb.spec) || {};
  const ms: any[] = ((models && models.models) || []).filter((m: any) => m.type === "image");
  // 目录里没有当前选的模型（或目录还没加载）时显示列表第一个，不改状态
  const model = ms.some((m) => m.id === st.model) ? st.model : (ms[0] && ms[0].id) || st.model;
  const vers = adVersions(assets, a.id); // 同一张图的各版按出图先后排列
  const vi = vers.indexOf(a.id);
  const gen = !!st.gen;
  const tags: string[] = a.tags || [];
  const showVoice = !!a.character || inCharacterGroup(a, script); // 语音只对角色卡开放
  const { cands, name: vname } = adCharName(a, script, sb, voices);
  const vcur = assetById(assets, (voices || {})[vname]);
  const vnameNow = st.charName ?? vname; // 输入框里的当前值：没改过时用素材上保存的角色名（或候选）

  const descKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Escape") {
      descCancelled.current = true;
      adSet({ editDesc: false });
    } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) e.currentTarget.blur();
  };
  const tagsKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Escape") {
      tagsCancelled.current = true;
      adSet({ editTags: false });
    } else if (e.key === "Enter") e.currentTarget.blur();
  };
  const onRefFile = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (f) void adUploadRef(f);
  };
  const togglePick = (id: string) =>
    adSet({ refs: st.refs.includes(id) ? st.refs.filter((x) => x !== id) : [...st.refs, id] });

  return (
    <div className="ad-wrap">
      <aside className="ad-side">
        <div className="ad-sec">
          <div className="ad-lb">描述</div>
          {st.editDesc ? (
            <textarea
              className="ad-input"
              id="ad-desc-in"
              rows={5}
              ref={descRef}
              defaultValue={a.description || ""}
              onBlur={(e) => {
                if (descCancelled.current) return;
                void adSaveDescription(e.target.value);
              }}
              onKeyDown={descKey}
            />
          ) : (
            <div className="ad-desc ad-editable" id="ad-desc" title="点击修改描述" onClick={() => adSet({ editDesc: true })}>
              {a.description || "（无描述，点击填写）"}
            </div>
          )}
        </div>
        <div className="ad-sec">
          <div className="ad-lb">标签</div>
          {st.editTags ? (
            <input
              className="ad-input"
              id="ad-tags-in"
              ref={tagsRef}
              defaultValue={tags.join(", ")}
              placeholder="逗号分隔标签"
              onBlur={(e) => {
                if (tagsCancelled.current) return;
                void adSaveTags(e.target.value);
              }}
              onKeyDown={tagsKey}
            />
          ) : (
            <div className="ad-tags ad-editable" id="ad-tags" title="点击修改标签" onClick={() => adSet({ editTags: true })}>
              {tags.length ? tags.map((t) => <span className="chip" key={t}>{t}</span>) : <span className="ad-dim">无标签，点击添加</span>}
            </div>
          )}
        </div>
        {showVoice && (
          <>
            <div className="ad-sec">
              <div className="ad-lb">角色名</div>
              <input
                className="ad-input"
                id="ad-char-in"
                list="ad-char-cands"
                value={vnameNow}
                placeholder="与剧本/分镜里的称呼一致"
                onChange={(e) => adSet({ charName: e.target.value })}
                onBlur={() => {
                  // 只在用户改过时保存；候选名在选语音、生成音色前由 adEnsureCharacter 统一保存
                  if (st.charName != null) void adSaveCharacter(st.charName.trim());
                }}
              />
              <datalist id="ad-char-cands">
                {cands.map((n) => (
                  <option key={n} value={n} />
                ))}
              </datalist>
            </div>
            <div className="ad-sec">
              <div className="ad-lb">语音</div>
              <div className="ad-voice-cur">
                {vcur ? (
                  <>
                    <button
                      type="button"
                      className={"ad-vplay" + (playing === vcur.id ? " on" : "")}
                      data-vplay={vcur.id}
                      data-label="▶ 试听"
                      title="试听当前音色"
                      onClick={() => toggleAdAudio(vcur.id)}
                    >
                      {playing === vcur.id ? "❚❚ 暂停" : "▶ 试听"}
                    </button>
                    <span className="nm" title={assetName(assets, vcur.id)}>
                      {"♪ " + assetName(assets, vcur.id)}
                    </span>
                    <button type="button" className="ad-vx" id="ad-vunbind" title="解除音色绑定" onClick={() => void adBindVoice(null, vname)}>
                      解除
                    </button>
                  </>
                ) : vname ? (
                  <span className="ad-dim">未设置 · 选择一个声音…</span>
                ) : (
                  <span className="ad-dim">先填写角色名</span>
                )}
              </div>
              <div className="ad-vrow">
                <button
                  type="button"
                  className="gbtn pri"
                  id="ad-voice-pick"
                  onClick={() => {
                    unlockAudio();
                    void openVoiceModal();
                  }}
                >
                  选择语音
                </button>
                <button type="button" className="gbtn" id="ad-vdesign-btn" onClick={() => adSet({ voiceDesign: !st.voiceDesign })}>
                  {st.voiceDesign ? "收起生成" : "描述生成音色"}
                </button>
              </div>
              {st.voiceDesign && (
                <div className="ad-vdesign">
                  <textarea
                    className="ad-input"
                    id="ad-vprompt"
                    rows={3}
                    ref={vPromptRef}
                    maxLength={500}
                    placeholder="描述想要的音色：性别、年龄、音调、语速、情感、特点…"
                    value={st.voicePrompt}
                    onChange={(e) => adSet({ voicePrompt: e.target.value })}
                  />
                  <div className="ad-vpresets">
                    {AD_VOICE_PRESETS.map(([t, d]) => (
                      <button
                        type="button"
                        key={t}
                        onClick={() => {
                          adSet({ voicePrompt: d });
                          if (vPromptRef.current) vPromptRef.current.focus();
                        }}
                      >
                        {t}
                      </button>
                    ))}
                  </div>
                  <input
                    className="ad-input"
                    id="ad-vtext"
                    maxLength={120}
                    value={st.voiceText}
                    placeholder="试听台词（可留空，15–120 字）"
                    onChange={(e) => adSet({ voiceText: e.target.value })}
                  />
                  <button
                    type="button"
                    className="gbtn pri ad-wide"
                    id="ad-vgen"
                    disabled={st.voiceBusy}
                    onClick={() => {
                      unlockAudio();
                      void adDesignVoice();
                    }}
                  >
                    {st.voiceBusy ? "生成中…" : "生成音色"}
                  </button>
                  <div className="ad-dim">百炼音色设计 · 创建免费 · 同一描述可多次生成择优</div>
                </div>
              )}
            </div>
          </>
        )}
        <span className="spacer" />
        <button type="button" className="gbtn ad-wide danger" id="ad-del" onClick={() => void adDelete()}>
          🗑 删除资产
        </button>
      </aside>
      <div className="ad-main">
        <div className="ad-scroll">
          <div className="ad-meta">
            <span className="chip kind">IMAGE</span>
            <span>
              {a.model || "未知模型"} · {(a.gen_params || {}).size || ""}
            </span>
            {vers.length > 1 && !gen && (
              <>
                <span className="spacer" />
                <span className="ad-vers">
                  <button type="button" className="ad-ver" id="ad-prev" title="上一版" disabled={vi <= 0} onClick={() => adGoVersion(-1)}>
                    ‹
                  </button>
                  {`第 ${vi + 1}/${vers.length} 版`}
                  <button type="button" className="ad-ver" id="ad-next" title="下一版" disabled={vi >= vers.length - 1} onClick={() => adGoVersion(1)}>
                    ›
                  </button>
                </span>
              </>
            )}
          </div>
          <div className="ad-prompt" title="这张图的生成提示词">
            {spec.style ? <span className="ad-style" title={spec.style}>@全局风格</span> : null}
            {a.prompt || a.description || "（无提示词）"}
          </div>
          <div className="ad-media">
            <img src={url} alt="" />
            {st.gen && (
              <div className="ad-genmask">
                <span id="ad-gen-stage">{st.gen.stage}</span>
              </div>
            )}
            <div className="ad-media-ops">
              <button type="button" className="icobtn" id="ad-dl" title="下载" onClick={() => document.getElementById("preview-download")?.click()}>
                ⬇
              </button>
            </div>
          </div>
          <div className="ad-actions">
            <button type="button" className="gbtn" id="ad-regen" disabled={gen} onClick={() => void adGenerate("regen")}>
              ⟳ 重新生成
            </button>
            <span className="spacer" />
            <span className="ad-time">{adTime(a.created_at)}</span>
          </div>
        </div>
        <div className="ad-composer">
          <div className="ad-comp-refs">
            <button type="button" className="ad-addref" id="ad-addref" onClick={() => adSet({ picker: !st.picker })}>
              ＋<span>参考</span>
            </button>
            {st.refs.map((id) => (
              <span className="ad-refchip" key={id}>
                <button
                  type="button"
                  className="ad-refth"
                  data-ref={id}
                  title={assetName(assets, id)}
                  onClick={() => {
                    if (!st.gen) void openAssetEditor(id); // 生成中不跳走：留在本界面等结果
                  }}
                >
                  <img loading="lazy" src={`/api/assets/${id}/file?thumb=true`} alt="" />
                  <span>{assetName(assets, id).slice(0, 8)}</span>
                </button>
                <button type="button" className="ad-refx" data-x={id} onClick={() => adSet({ refs: st.refs.filter((x) => x !== id) })}>
                  ✕
                </button>
              </span>
            ))}
            {st.picker && (
              <div className="ad-picker">
                <div className="ad-picker-h">
                  选择参考图（点击加入/移除）
                  <button type="button" className="gbtn" id="ad-picker-up" onClick={() => fileRef.current && fileRef.current.click()}>
                    ⬆ 上传
                  </button>
                </div>
                <div className="ad-picker-grid">
                  {assets.some((x) => x.kind === "image") ? (
                    assets
                      .filter((x) => x.kind === "image")
                      .map((x) => (
                        <button
                          type="button"
                          key={x.id}
                          className={"ad-pick" + (st.refs.includes(x.id) ? " on" : "")}
                          data-pick={x.id}
                          onClick={() => togglePick(x.id)}
                        >
                          <img loading="lazy" src={`/api/assets/${x.id}/file?thumb=true`} alt="" />
                          <span>{assetName(assets, x.id).slice(0, 10)}</span>
                        </button>
                      ))
                  ) : (
                    <span className="ad-dim">库内暂无图片</span>
                  )}
                </div>
              </div>
            )}
          </div>
          {(st.talk.msgs.length > 0 || st.talk.busy) && (
            <div className="ad-talk ct-thread">
              {st.talk.msgs.map((m, mi) =>
                m.role === "user" ? (
                  <div className="ct-u" key={mi}>{m.text}</div>
                ) : m.role === "err" ? (
                  <div className="ct-err" key={mi}>{m.text}</div>
                ) : (
                  <div className={"ct-a " + m.state} key={mi}>
                    <div className="ct-note">{m.note || "已按指令改写提示词"}</div>
                    <details>
                      <summary>查看改写后的提示词</summary>
                      <div className="ct-text ad-talk-prompt">{m.text}</div>
                    </details>
                    {m.state === "pending" ? (
                      <div className="ct-acts">
                        <button type="button" className="gbtn pri" id={`ad-apply-${mi}`} disabled={gen} onClick={() => void adApplyTalk(mi, true)}>
                          {gen ? "生成中…" : `应用并生成 ➤ ${yuan(adCost(models, model))}`}
                        </button>
                        <button type="button" className="gbtn" disabled={gen} onClick={() => void adApplyTalk(mi, false)}>弃用</button>
                      </div>
                    ) : (
                      <div className={"ct-state " + m.state}>{m.state === "applied" ? "已应用并生成" : "已弃用"}</div>
                    )}
                  </div>
                ),
              )}
              {st.talk.busy && <div className="ct-busy">AI 正在理解编辑指令…</div>}
            </div>
          )}
          <textarea
            className="ad-comp-prompt"
            id="ad-comp-prompt"
            placeholder="说说想怎么改这张图，如：把背景换成海边、光线暖一点…（发送后 AI 改写提示词，确认再出图）"
            value={st.talk.draft}
            onChange={(e) => adSet({ talk: { ...st.talk, draft: e.target.value } })}
            onKeyDown={(e) => {
              // ⌘/Ctrl+Enter 发送编辑指令（Enter 仍为换行）
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                e.preventDefault();
                void adRevise();
              }
            }}
          />
          <div className="ad-comp-bar">
            <select id="ad-model" value={model} onChange={(e) => adSet({ model: e.target.value })}>
              {ms.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.id}
                </option>
              ))}
            </select>
            <select id="ad-spec" value={st.size} onChange={(e) => adSet({ size: e.target.value })}>
              {AD_SIZES.map(([v, lb]) => (
                <option key={v} value={v}>
                  {`${lb} · ${v.replace("*", "×")}`}
                </option>
              ))}
            </select>
            <span className="spacer" />
            <button type="button" className="gbtn pri" id="ad-send" disabled={gen || st.talk.busy} onClick={() => void adRevise()}>
              {st.talk.busy ? "理解中…" : gen ? "生成中…" : "➤ 发送指令"}
            </button>
            <input type="file" accept="image/*" id="ad-ref-input" className="hidden" ref={fileRef} onChange={onRefFile} />
          </div>
        </div>
      </div>
    </div>
  );
}
