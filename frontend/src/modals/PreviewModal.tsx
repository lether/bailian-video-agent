/* 预览弹层（#preview-modal）：按内容分四种——素材预览（图片且打开过工作台时为精修工作台）、任务失败详情、花费账本、Skills 工艺库。
   弹层只开一份（状态仓库里的 preview）：关闭走 closePreview，它会一并关掉「选择语音」弹窗并停止试听 */
import { useEffect, useRef, useState, type ChangeEvent, type ReactNode } from "react";
import { assetById } from "../assetModel";
import { AssetEditorView } from "./AssetEditorView";
import { closePreview } from "../preview";
import { skillCreate, skillDelete, skillToggle, skillUpload } from "../skills";
import { store } from "../state";
import { useStore } from "../store";
import { shortId, yuan } from "../util";

export function PreviewModal() {
  const got = useStore(store, (s) => {
    const p = s.preview;
    const a = p && p.kind === "asset" ? assetById(s.assets, p.aid) : null;
    return { p, a, editor: !!(p && p.kind === "asset" && s.ad && s.ad.aid === p.aid) }; // 工作台只对同一张图打开
  });
  const { p, a } = got;
  const editor = got.editor && !!a && a.kind === "image"; // 工作台只精修图片
  // 素材已被删除：关掉弹层
  useEffect(() => {
    if (p && p.kind === "asset" && !a) closePreview();
  }, [p, a]);

  if (!p) return null;
  let title = "预览";
  let body: ReactNode = null;
  let download = "";
  if (p.kind === "task") {
    const t = store.get().tasks.find((x) => x.task_id === p.tid);
    title = `任务失败 · ${shortId(p.tid)}`;
    body = (
      <div className="errdetail">
        <div className="row">
          <b>错误码</b>
          <span>{(t && t.error_code) || "未知"}</span>
        </div>
        <div className="row">
          <b>详情</b>
          <span>{(t && t.error_msg) || "—"}</span>
        </div>
        <div className="row">
          <b>模型</b>
          <span>{(t && t.model_id) || "—"}</span>
        </div>
        <div className="row">
          <b>状态</b>
          <span>{t ? t.status : "—"}</span>
        </div>
        <div className="row">
          <b>预估花费（含10%余量）</b>
          <span>{yuan(t ? t.cost_est_cents : 0)}</span>
        </div>
        <div className="hint">可在右侧对话说「重试这一镜」或调整提示词/参数后重新生成；预估仅作报价参考，实际扣费以百炼账单为准。</div>
      </div>
    );
  } else if (p.kind === "ledger") {
    const entries = (p.data && p.data.entries) || [];
    title = "花费账本";
    body = (
      <div className="ledger">
        <div className="sum">
          已花费 <b>{yuan(p.data ? p.data.spent_cents : 0)}</b> · {entries.length} 笔
        </div>
        {entries.length ? (
          <table>
            <thead>
              <tr>
                <th>时间</th>
                <th>模型</th>
                <th>规格</th>
                <th title="按单价表估算并含 10% 余量，仅作报价参考">预估（含余量）</th>
                <th title="按单价表 × 实际规格记账，不含预估余量；实际扣费以百炼账单为准">记账（按单价表）</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((e: any, i: number) => (
                <tr key={i}>
                  <td>{String(e.created_at || "").slice(5, 16).replace("T", " ")}</td>
                  <td>{e.model_id || ""}</td>
                  <td>{JSON.stringify(e.spec || {}).slice(0, 60)}</td>
                  <td>{yuan(e.est_cents)}</td>
                  <td>{yuan(e.actual_cents)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="hint">暂无花费记录</div>
        )}
        <div className="hint">口径说明：预估含 10% 余量，仅作报价参考；顶栏「已花费」与「记账」列按单价表计算（不含余量），实际扣费以百炼账单为准。</div>
      </div>
    );
  } else if (p.kind === "skills") {
    title = "Skills 工艺库";
    body = <SkillsBody rows={p.rows} />;
  } else if (a) {
    title = a.description || shortId(a.id);
    download = `/api/assets/${a.id}/file`;
    const url = download;
    body = editor ? (
      <AssetEditorView a={a} />
    ) : a.kind === "video" ? (
      <video src={url} controls autoPlay />
    ) : a.kind === "image" ? (
      <img src={url} alt="" />
    ) : (
      <audio src={url} controls autoPlay />
    );
  }

  return (
    <div
      className="modal"
      id="preview-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) closePreview();
      }}
    >
      <div className={"modal-card" + (editor ? " ad-mode" : "")}>
        <div className="modal-head">
          <b id="preview-title">{title}</b>
          <span className="spacer" />
          {download && (
            <a className="gbtn" id="preview-download" href={download} download>
              ⬇ 下载
            </a>
          )}
          <button type="button" className="icobtn" id="preview-close" onClick={closePreview}>
            ✕
          </button>
        </div>
        <div className={"modal-body" + (editor ? " ad-body" : "")} id="preview-body">
          {body}
        </div>
      </div>
    </div>
  );
}

/* Skills 工艺库：启停、上传、新建、删除（内置工艺可停用不可删）；新建表单的展开与输入是界面本地状态 */
function SkillsBody({ rows }: { rows: any[] }) {
  const [form, setForm] = useState(false);
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");
  const [content, setContent] = useState("");
  const uploadRef = useRef<HTMLInputElement | null>(null);
  const onUpload = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (f) void skillUpload(f);
  };
  const submit = async () => {
    if (await skillCreate(name.trim(), desc.trim(), content)) {
      setForm(false);
      setName("");
      setDesc("");
      setContent("");
    }
  };

  return (
    <div className="skills" id="skills-body">
      <div className="sk-bar">
        <span className="sk-hint">启用的 Skill 进 System 目录，Agent 按需加载正文与参考文件；内置工艺可停用不可删。</span>
        <span className="spacer" />
        <button type="button" className="gbtn" id="sk-upload-btn" onClick={() => uploadRef.current && uploadRef.current.click()}>
          ⬆ 上传 .md / .zip
        </button>
        <button type="button" className="gbtn pri" id="sk-new-btn" onClick={() => setForm(!form)}>
          ＋ 新建 Skill
        </button>
        <input type="file" id="sk-upload-input" accept=".md,.zip" hidden ref={uploadRef} onChange={onUpload} />
      </div>
      <div className={"sk-form" + (form ? "" : " hidden")} id="sk-form">
        <input id="sk-name" placeholder="名称（字母/数字/中文/连字符，如 my-style）" value={name} onChange={(e) => setName(e.target.value)} />
        <input id="sk-desc" placeholder="一句话描述（Agent 据此判断何时加载）" value={desc} onChange={(e) => setDesc(e.target.value)} />
        <textarea
          id="sk-content"
          rows={6}
          placeholder="Skill 正文（Markdown 工艺规范，无需 frontmatter，系统自动生成）"
          value={content}
          onChange={(e) => setContent(e.target.value)}
        />
        <div className="row">
          <button type="button" className="gbtn pri" id="sk-save" onClick={() => void submit()}>
            保存
          </button>
          <button type="button" className="gbtn" id="sk-cancel" onClick={() => setForm(false)}>
            取消
          </button>
        </div>
      </div>
      <div className="sk-list">
        {rows.length
          ? rows.map((s) => (
              <div className={"sk-row" + (s.enabled ? "" : " off")} data-name={s.name} key={s.name}>
                <label className="switch" title={s.enabled ? "停用：不进 System 目录且拒加载" : "启用"}>
                  <input type="checkbox" data-act="toggle" checked={!!s.enabled} onChange={(e) => void skillToggle(s.name, e.target.checked)} />
                  <i />
                </label>
                <div className="sk-main">
                  <div className="sk-name">
                    {s.name}
                    <span className={"sk-badge" + (s.custom ? " custom" : "")}>{s.custom ? "自定义" : "内置"}</span>
                  </div>
                  <div className="sk-desc">{s.description || "（无描述）"}</div>
                </div>
                {s.custom && (
                  <button type="button" className="gbtn sk-del" data-act="del" onClick={() => void skillDelete(s.name)}>
                    删除
                  </button>
                )}
              </div>
            ))
          : "暂无 Skill"}
      </div>
    </div>
  );
}
