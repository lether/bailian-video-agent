/* 安全 Markdown 渲染：先全量转义再解析，无第三方依赖；支持标题/列表/表格/代码块(带复制)/引用/链接 */
import { esc } from "./util";

export function mdInline(s: string): string {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, "$1<i>$2</i>")
    .replace(/~~([^~]+)~~/g, "<del>$1</del>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
}

export function mdToHtml(src: unknown): string {
  const lines = String(src ?? "").replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  let para: string[] = [], list: "ul" | "ol" | null = null;
  const flushP = () => {
    if (para.length) {
      out.push("<p>" + para.map(mdInline).join("<br>") + "</p>");
      para = [];
    }
  };
  const flushL = () => {
    if (list) {
      out.push(`</${list}>`);
      list = null;
    }
  };
  const flush = () => {
    flushP();
    flushL();
  };
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const fence = raw.match(/^\s*```([\w+-]*)\s*$/);
    if (fence) {
      flush();
      const buf: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) buf.push(lines[i++]);
      out.push(
        `<div class="codeblock"><div class="cb-head"><span>${esc(fence[1] || "text")}</span>` +
          `<button class="cb-copy" type="button">复制</button></div><pre><code>${esc(buf.join("\n"))}</code></pre></div>`,
      );
      continue;
    }
    const line = esc(raw);
    if (!line.trim()) {
      flush();
      continue;
    }
    const h = line.match(/^(#{1,4})\s+(.+)$/);
    if (h) {
      flush();
      const lv = Math.min(h[1].length + 2, 6);
      out.push(`<h${lv}>${mdInline(h[2])}</h${lv}>`);
      continue;
    }
    if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      flush();
      out.push("<hr>");
      continue;
    }
    if (/^&gt;\s?/.test(line)) {
      flush();
      const buf = [line.replace(/^&gt;\s?/, "")];
      while (i + 1 < lines.length && /^&gt;\s?/.test(esc(lines[i + 1]))) buf.push(esc(lines[++i]).replace(/^&gt;\s?/, ""));
      out.push("<blockquote>" + buf.map(mdInline).join("<br>") + "</blockquote>");
      continue;
    }
    const ul = line.match(/^\s*[-*+]\s+(.+)$/), ol = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (ul || ol) {
      flushP();
      const kind = ul ? "ul" : "ol";
      if (list !== kind) {
        flushL();
        out.push(`<${kind}>`);
        list = kind;
      }
      out.push("<li>" + mdInline((ul || ol)![1]) + "</li>");
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[i + 1]) && lines[i + 1].includes("-")) {
      flush();
      const cells = (r: string) =>
        r
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => mdInline(c.trim()));
      const head = cells(line);
      i += 2;
      const body: string[][] = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) body.push(cells(esc(lines[i++])));
      i--;
      out.push(
        "<table><thead><tr>" + head.map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>" +
          body.map((r) => "<tr>" + r.map((c) => `<td>${c}</td>`).join("") + "</tr>").join("") + "</tbody></table>",
      );
      continue;
    }
    flushL();
    para.push(line);
  }
  flush();
  return out.join("");
}
