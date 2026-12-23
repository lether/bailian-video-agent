/* 生成剧本静态样张页 web/mock-script.html：真实渲染函数 + 真实样式 + 虚构样例数据，不调用模型。
 * 用法：在项目根目录执行 node scripts/gen_mock_script.js（加 --text 同时打印每镜的纯文本）。
 * 改了剧本页排版或渲染函数后需重新执行。
 * 页面不写内联脚本：服务端对 html 启用 CSP（script-src 'self'），内联脚本会被浏览器拦掉；
 * 文本域高度靠样式里的 field-sizing: content 随内容撑开。 */
const fs = require("fs"), path = require("path"), vm = require("vm");
const ROOT = path.join(__dirname, "..");
const css = fs.readFileSync(path.join(ROOT, "web/style.css"), "utf8");
const lines = fs.readFileSync(path.join(ROOT, "web/app.js"), "utf8").split("\n");
while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
if (/^init\(\)\.catch\(/.test(lines[lines.length - 1])) lines.pop(); else console.log("WARN: 启动调用未剥离");
let src = lines.join("\n");

/* 样例：虚构「拾光旧书店」两场戏 10 镜 33 秒（机位取值来自 camera-hints 词库；一镜一个说话人，台词写进画面里人物开口的动作节点上） */
const B = (o) => Object.assign({ scene: "", shot_size: "", angle: "", shot_function: "", camera_move: "", action: "",
  speaker: "", emotion: "", dialogue_or_narration: "", ambience: "", sfx: "", duration_sec: 4, transition: "" }, o);
const street = "雨后巷子的滴水声，远处车流的低鸣", clock = "老式挂钟的滴答声";
const beats = [
  B({ scene: "旧书店门口", shot_size: "远景", angle: "平视", shot_function: "建立镜头", camera_move: "固定",
    action: "傍晚雨后的窄巷，摄影机架在巷口、高 2 米，约 30 米长的巷子尽头是旧书店的木框玻璃门。湿石板路把暖橙色霓虹（约 3000K）拉成一条反光带，屋檐每隔两秒滴下一滴水；画面右侧，一位老人坐在店门旁的藤椅上。",
    ambience: street, sfx: "霓虹灯管通电的轻微嗡响", duration_sec: 4 }),
  B({ scene: "旧书店门口", shot_size: "中景", angle: "平视", camera_move: "跟移",
    action: "摄影机在人物右后方 1.5 米、高 1.4 米，随林拾（齐肩短发，米色风衣，右肩帆布包）以每秒约 1.2 米的步速横移。她在藤椅前三步处停下，藤椅上的陈伯（六十多岁，藏青开衫，手边一只搪瓷缸）抬起头。",
    ambience: "雨后巷子的滴水声", sfx: "脚步踩过浅水洼的溅水声", duration_sec: 3 }),
  B({ scene: "旧书店门口", shot_size: "中景", angle: "平视", camera_move: "固定",
    action: "双人镜头，摄影机在两人侧前方 2 米、高 1.5 米，两人分居画面左右三分之一处。陈伯放下搪瓷缸，扶着扶手要起身。\n陈伯（沙哑，带笑）：小拾，回来啦。钥匙我替你留了三年。\n膝盖直到一半，他又坐了回去。",
    speaker: "陈伯", emotion: "沙哑，带笑", dialogue_or_narration: "小拾，回来啦。钥匙我替你留了三年。",
    ambience: "雨后巷子的滴水声", sfx: "藤椅受力的吱呀声", duration_sec: 4 }),
  B({ scene: "旧书店门口", shot_size: "近景", angle: "平视", shot_function: "反应镜头", camera_move: "固定",
    action: "林拾的近景。她没有看陈伯，视线落在门把手上；右手拇指在帆布包带上来回蹭了两下，包带被蹭出一道浅折痕。\n林拾（声音发干）：陈伯，我不一定会开店。\n话说完，她的视线才慢慢抬向陈伯。",
    speaker: "林拾", emotion: "声音发干", dialogue_or_narration: "陈伯，我不一定会开店。",
    ambience: "雨后巷子的滴水声", duration_sec: 3 }),
  B({ scene: "旧书店门口", shot_size: "近景", angle: "平视", camera_move: "固定",
    action: "陈伯的近景。他把搪瓷缸往前推了约 10 厘米，缸底在桌面上蹭出一圈水渍；他抬眼看向画面外的林拾，眼角的皱纹挤在一起。\n陈伯（笑）：店开不开随你，钥匙得拿着。",
    speaker: "陈伯", emotion: "笑", dialogue_or_narration: "店开不开随你，钥匙得拿着。",
    ambience: "雨后巷子的滴水声", sfx: "搪瓷缸底摩擦木桌面的声音", duration_sec: 3 }),
  B({ scene: "旧书店门口", shot_size: "特写", angle: "俯角", shot_function: "插入镜头", camera_move: "固定",
    action: "俯拍小木桌。一只年轻的手伸进画面，拿起桌上的黄铜钥匙（表面一道旧划痕），顺手覆在老人的手背上握了一下。",
    ambience: street, sfx: "钥匙落进掌心的轻响", duration_sec: 3, transition: "dissolve" }),
  B({ scene: "旧书店内", shot_size: "全景", angle: "平视", shot_function: "建立镜头", camera_move: "右摇",
    action: "店内纵深约 8 米，摄影机架在入口处、高 1.6 米，从左墙书架（高 2.4 米，松木板，第三层缺了一格）向右摇 60 度扫到柜台。柜台上一盏绿罩台灯亮着（约 2700K），灯下压着一张泛黄纸条，浮尘在灯光里缓慢飘动。",
    ambience: clock + "，台灯灯管的轻微电流声", duration_sec: 4 }),
  B({ scene: "旧书店内", shot_size: "中景", angle: "平视", shot_function: "过肩", camera_move: "固定",
    action: "从林拾右肩后 1 米处过肩拍柜台，柜台后的墙上挂着一幅褪色的合影。她伸出右手拿起纸条，指腹在纸面压出一道折痕，手停在半空约 1 秒。",
    ambience: clock, sfx: "纸张被拿起的轻响", duration_sec: 3 }),
  B({ scene: "旧书店内", shot_size: "特写", angle: "平视", camera_move: "固定",
    action: "纸条占满画面，手写钢笔字「钥匙留给你，店也留给你。」，墨迹在第九个字处洇开一小片，纸面边缘有约 3 厘米的毛边。\n林拾（内心）：爷爷……",
    speaker: "林拾", emotion: "内心", dialogue_or_narration: "爷爷……",
    ambience: clock, duration_sec: 3 }),
  B({ scene: "旧书店内", shot_size: "大特写", angle: "平视", shot_function: "反应镜头", camera_move: "固定",
    action: "林拾的眼睛占满画面，右眼眼角积起一滴泪，在台灯的暖光里反射出一个绿色光点；泪珠滑下约 1 厘米后停在下眼睑。",
    ambience: clock, sfx: "一声很轻的抽气", duration_sec: 3, transition: "fadeblack" }),
];
const content = { manifest: {
  characters: [{ name: "林拾", detail: "二十八岁，齐肩短发，米色风衣，右肩帆布包" },
    { name: "陈伯", detail: "六十多岁，藏青开衫，店门旁的藤椅，手边一只搪瓷缸" }],
  scenes: [{ name: "旧书店门口", detail: "傍晚，雨后，暖橙霓虹" }, { name: "旧书店内", detail: "傍晚，绿罩台灯，松木书架" }],
  props: [{ name: "黄铜钥匙", detail: "表面一道旧划痕" }, { name: "搪瓷缸", detail: "缸口有热气" }, { name: "泛黄纸条", detail: "手写钢笔字" }],
} };
src += "\n;(function(){try{ state.script = " + JSON.stringify({ script_id: "mock", content }) + "; state.scriptWork = " + JSON.stringify(beats) +
  "; state.scriptTalk = {}; renderScriptBody(); globalThis.__mock = { html: document.querySelector('#screenplay').innerHTML, previews: state.scriptWork.map(spBeatText)," +
  " legacy: spBeatText({ action: '只有动作', speaker: '旁白', emotion: '', dialogue_or_narration: '旧稿旁白' })," +
  " roundtrip: state.scriptWork.map(function (b) { var o = {}; BEAT_TEXT_FIELDS.forEach(function (k) { o[k] = b[k] || ''; }); spParseBeatText(spBeatText(o), o); return o; }), fields: BEAT_TEXT_FIELDS }; }" +
  " catch (e) { globalThis.__mock = { error: String((e && e.stack) || e) }; } })();\n";

/* 最小 DOM：元素只存 innerHTML / 文本，选择器按字符串缓存 */
function mkEl(tag) {
  return { tagName: String(tag || "div").toUpperCase(), innerHTML: "", textContent: "", value: "", className: "", style: {}, dataset: {}, children: [],
    scrollTop: 0, scrollHeight: 0, clientHeight: 0, offsetTop: 0, offsetHeight: 0, _q: {},
    appendChild(c) { this.children.push(c); return c; }, addEventListener() {}, removeEventListener() {}, focus() {}, remove() {},
    setAttribute() {}, getAttribute() { return null; }, scrollTo() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 800, height: 600, bottom: 600, right: 800 }; },
    get classList() { return { add() {}, remove() {}, contains() { return false; }, toggle() {} }; },
    querySelector(s) { return this._q[s] || (this._q[s] = mkEl("div")); }, querySelectorAll() { return []; } };
}
const docQ = {};
const KW = new Set("await yield let const var function class return if else for while do switch case break continue new delete typeof instanceof in of this null true false undefined void throw try catch finally default extends super import export static get set async enum".split(" "));
const blank = vm.createContext({});
const sandbox = {};   // document 在标识符兜底之后再赋值，否则会被万能桩覆盖
for (const id of new Set(src.match(/[A-Za-z_$][\w$]*/g))) {
  if (KW.has(id)) continue;
  let t; try { t = vm.runInContext("typeof " + id, blank); } catch (e) { continue; }
  sandbox[id] = t === "undefined" ? (function mk() { const p = new Proxy(function () {}, { get(_, k) { if (k === "then" || k === Symbol.iterator) return undefined; return p; }, set() { return true; }, apply() { return p; }, construct() { return p; } }); return p; })() : vm.runInContext(id, blank);
}
delete sandbox.globalThis; delete sandbox.__mock;
sandbox.document = { createElement: mkEl, body: mkEl("body"), addEventListener() {}, querySelectorAll() { return []; },
  querySelector: (s) => docQ[s] || (docQ[s] = mkEl("div")) };
vm.createContext(sandbox);
let loadErr = "";
try { vm.runInContext(src, sandbox, { filename: "app.js" }); } catch (e) { loadErr = e.name + ": " + e.message; }
const m = sandbox.__mock;
if (!m || m.error || loadErr) { console.log("生成失败：", loadErr, m && m.error); process.exitCode = 1; } else {
  const cnt = (re) => (m.html.match(re) || []).length;
  const speakers = beats.filter((b) => b.dialogue_or_narration).map((b) => b.speaker);
  const checks = [
    [cnt(/class="script-beat"/g) === beats.length, beats.length + " 个镜头块"],
    [cnt(/class="script-scene"/g) === new Set(beats.map((b) => b.scene)).size, "场次区块数与地点数一致"],
    [cnt(/class="sp-in sp-body"/g) === beats.length && m.html.includes("镜头 " + beats.length + " — "), "每镜一段纯文本台本，镜序为全片序"],
    [m.html.includes("机位：远景 / 平视 / 建立镜头 / 运镜：固定") && !/\[(环境|音效|台词)\]|sp-tag|sp-track|sp-addbtn/.test(m.html), "纯文本排列：机位是文字，没有标签块与补写按钮"],
    [m.html.includes("环境：") && m.html.includes("音效：") && speakers.every((s) => m.previews.some((p) => p.includes("\n" + s + "（"))), "声音逐条成段：环境 / 音效；各说话人的台词行写在画面里"],
    [m.previews[2].includes("要起身。\n陈伯（沙哑，带笑）：小拾，回来啦。钥匙我替你留了三年。\n膝盖直到一半") && !m.previews.some((p) => /\n\n(?!环境|音效|机位|画面)[^\n：]{1,10}(（[^）\n]*）)?：/.test(p)), "台词融入画面：写在人物开口的动作节点上，不单独成段"],
    [m.legacy === "画面：只有动作\n旁白：旧稿旁白", "旧稿兼容：只存在字段里的台词接在画面末尾"],
    [m.roundtrip.every((o, i) => m.fields.every((k) => (o[k] || "") === (beats[i][k] || ""))), "台本文本回填后与原数据逐字段一致"],
    [m.html.includes("叠化至：") && m.html.includes("淡出至黑："), "场末转场：叠化 / 淡出至黑"],
    [!/shot_hints|淡入|sp-fadein/.test(m.html), "无旧口径残留"],
    [css.includes("field-sizing: content"), "文本域高度由 CSS 随内容撑开：页面不写内联脚本（服务端 CSP 只放行同源脚本）"],
  ];
  for (const [ok, msg] of checks) console.log((ok ? "passed  " : "FAILED  ") + msg);
  const note = "mock 样张 · 数据为虚构「拾光旧书店」两场戏 " + beats.length + " 镜 · 渲染函数与样式即真实剧本页 · 制作台本逐镜一段纯文本：标题行 + 机位 / 画面 / 环境 / 音效，一条一段、空行分隔（机位行景别 / 角度 / 叙事功能 / 运镜全中文）· 台词写进画面里人物开口的动作节点上，不单独成段 · 一镜一个说话人，两人对话由相邻镜头轮流承接 · 场末转场靠右";
  const html = '<!doctype html><html lang="zh"><head><meta charset="utf-8"><title>剧本样张 · mock</title>\n<style>' + css + '</style>\n' +
    '<style>html,body{height:auto;overflow:auto}body{background:#f4f4f2;margin:0}.mock-wrap{max-width:860px;margin:32px auto;background:#fff;border:1px solid #e4e4e0;border-radius:14px;padding:56px 64px}@media (max-width:720px){.mock-wrap{margin:0;padding:32px 20px;border:none;border-radius:0}}\n' +
    '.mock-note{max-width:860px;margin:16px auto 0;font:12px/1.7 "PingFang SC",sans-serif;color:#8a8a92}@media (max-width:720px){.mock-note{margin:12px 20px 0}}</style></head>\n<body><div class="mock-note">' + note +
    '</div>\n<div class="mock-wrap"><div class="screenplay" id="screenplay">' + m.html + '</div></div></body></html>\n';
  fs.writeFileSync(path.join(ROOT, "web/mock-script.html"), html);
  console.log("已写入 web/mock-script.html，" + html.split("\n").length + " 行");
  if (process.argv.includes("--text")) console.log(m.previews.map((p, i) => "—— 镜头 " + (i + 1) + " ——\n" + p).join("\n\n"));
  process.exitCode = checks.every((c) => c[0]) ? 0 : 1;
}
