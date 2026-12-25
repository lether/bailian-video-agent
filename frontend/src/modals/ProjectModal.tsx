/* 项目弹窗（#project-modal）：上方新建 / 修改表单（名称、画幅、分辨率），下方已有项目列表（点击切换，行尾「修改」改名称与规格）。
   表单值写在状态仓库的 pm 里，提交走 submitProjectForm（见 project.ts） */
import { useEffect, useRef } from "react";
import { ASPECTS, RESOLUTIONS, closeProjectModal, openProjectModal, pmSet, submitProjectForm, switchProject } from "../project";
import { store } from "../state";
import { useStore } from "../store";
import { yuan } from "../util";

export function ProjectModal() {
  const pm = useStore(store, (s) => s.pm);
  const projects = useStore(store, (s) => s.projects);
  const pid = useStore(store, (s) => s.pid);
  const nameRef = useRef<HTMLInputElement | null>(null);
  const opened = !!pm;
  const edit = !!pm && pm.mode === "edit";
  const editPid = pm ? pm.editPid : null;
  // 打开时聚焦名称输入框；修改模式全选，方便直接改名
  useEffect(() => {
    const el = nameRef.current;
    if (!opened || !el) return;
    el.focus();
    if (edit) el.select();
  }, [opened, edit, editPid]);
  if (!pm) return null;

  const prices = pm.prices || {};
  return (
    <div
      className="modal"
      id="project-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeProjectModal();
      }}
    >
      <div className="modal-card proj-card">
        <div className="modal-head">
          <b id="pm-title">{edit ? "修改项目" : "新建项目"}</b>
          <span className="voice-sub" id="pm-sub">
            {edit ? "改名称、画幅或分辨率；之后新生成的内容按新规格出片" : "每个项目的镜头、素材与成片互相独立"}
          </span>
          <span className="spacer" />
          <button type="button" className="icobtn" id="pm-close" onClick={closeProjectModal}>
            ✕
          </button>
        </div>
        <form
          className="pm-form"
          id="pm-form"
          autoComplete="off"
          onSubmit={(e) => {
            e.preventDefault();
            void submitProjectForm();
          }}
        >
          <label className="pm-field">
            <span className="pm-label">项目名称</span>
            <input
              type="text"
              id="pm-name"
              maxLength={200}
              placeholder="给这个视频起个名字，如：产品宣传片"
              value={pm.name}
              onChange={(e) => pmSet({ name: e.target.value })}
              ref={nameRef}
            />
          </label>
          <div className="pm-field">
            <span className="pm-label">画幅</span>
            <div className="pm-opts" id="pm-aspect">
              {ASPECTS.map(([v, label, w, h]) => {
                const k = 22 / Math.max(w, h); // 比例小图标：长边 22px
                return (
                  <button type="button" key={v} className={"pm-opt" + (pm.aspect === v ? " on" : "")} data-aspect={v} onClick={() => pmSet({ aspect: v })}>
                    <span className="pm-box" style={{ width: Math.round(w * k) + "px", height: Math.round(h * k) + "px" }} />
                    <span className="pm-opt-t">
                      <b>{v}</b>
                      <i>{label}</i>
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
          <div className="pm-field">
            <span className="pm-label">分辨率</span>
            <div className="pm-opts" id="pm-resolution">
              {RESOLUTIONS.map(([v, label]) => {
                const price = prices[v];
                return (
                  <button type="button" key={v} className={"pm-opt" + (pm.resolution === v ? " on" : "")} data-resolution={v} onClick={() => pmSet({ resolution: v })}>
                    <span className="pm-opt-t">
                      <b>{v}</b>
                      <i>
                        {label}
                        {price ? ` · 约 ${yuan(price)}/秒` : ""}
                      </i>
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
          <div className="pm-actions">
            <span className="pm-hint" id="pm-hint">
              {edit ? "保存后，之后新生成的镜头与成片按新规格出片；已生成的视频不变。" : "每个项目的镜头、素材与成片互相独立；画幅与分辨率之后可在项目设置里修改。"}
            </span>
            <button
              type="button"
              className={"gbtn" + (edit ? "" : " hidden")}
              id="pm-cancel"
              onClick={() => void openProjectModal()}
            >
              取消修改
            </button>
            <button type="submit" className="gbtn pri" id="pm-submit" disabled={pm.saving}>
              {edit ? "保存修改" : "创建项目"}
            </button>
          </div>
        </form>
        <div className="pm-list-head">
          <span>已有项目</span>
          <span id="pm-count">{projects.length ? `${projects.length} 个` : ""}</span>
        </div>
        <div className="pm-list" id="pm-list">
          {projects.length ? (
            projects.map((p) => {
              const cur = p.project_id === pid;
              return (
                <div className={"pm-row" + (cur ? " on" : "")} data-pid={p.project_id} key={p.project_id} onClick={() => void switchProject(p.project_id)}>
                  <div className="pm-row-main">
                    <div className="pm-row-name">
                      {p.name}
                      {cur && <span className="pm-cur">当前</span>}
                    </div>
                    <div className="pm-row-sub">
                      {`${p.aspect} · ${p.resolution} · ${p.shots} 个镜头${p.composed ? ` · ${p.composed} 个成片` : ""}`}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="gbtn pm-edit"
                    data-edit={p.project_id}
                    onClick={(e) => {
                      e.stopPropagation(); // 不触发整行的「切换项目」
                      void openProjectModal(p.project_id);
                    }}
                  >
                    修改
                  </button>
                </div>
              );
            })
          ) : (
            <div className="pm-empty">还没有其他项目：在上方填写名称即可新建</div>
          )}
        </div>
      </div>
    </div>
  );
}
