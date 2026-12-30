// Shows the AI's Markdown. Everything is built as DOM nodes with textContent, never as
// HTML: an answer can quote a web page, so its text is untrusted. Images are left out
// (loading one would tell its server you read the answer), and links must be http(s).

// An address may hold brackets of its own, as Wikipedia's do: …/Bond_(finance)
const ADDRESS = String.raw`(?:[^()\s]|\([^()\s]*\))+`;
const INLINE = new RegExp(String.raw`(\*\*[^*]+\*\*|\`[^\`]+\`|\[\^\d+\]|\[[^\]]+\]\(${ADDRESS}\)|\*[^*\s][^*]*\*)`);
const LINK = new RegExp(String.raw`^\[([^\]]+)\]\((${ADDRESS})\)$`);
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;

function node(tag, ...children) {
  const n = document.createElement(tag);
  n.append(...children);
  return n;
}

export function safeUrl(raw) {
  try {
    const u = new URL(raw);
    return u.protocol === "https:" || u.protocol === "http:" ? u.href : null;
  } catch { return null; }
}

export function externalLink(url, ...children) {
  const a = node("a", ...children);
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function inline(text, sources) {
  return text.split(INLINE).filter(Boolean).map((part) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return node("strong", ...inline(part.slice(2, -2), sources));
    }
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) return node("code", part.slice(1, -1));
    const ref = /^\[\^(\d+)\]$/.exec(part);
    if (ref) {
      const source = sources[ref[1] - 1], url = source && safeUrl(source.url);
      if (!url) return "";
      const a = externalLink(url, ref[1]);
      a.title = source.title;
      a.setAttribute("aria-label", `Source ${ref[1]}: ${source.title}`);
      return node("sup", a);
    }
    const link = LINK.exec(part);
    if (link) {
      const url = safeUrl(link[2]);
      return url ? externalLink(url, link[1]) : link[1];
    }
    if (part.startsWith("*") && part.endsWith("*") && part.length > 2) {
      return node("em", ...inline(part.slice(1, -1), sources));
    }
    return part;
  });
}

const cells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
const isRule = (line) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line) && line.includes("|");

function table(lines, sources) {
  const head = cells(lines[0]), align = cells(lines[1]).map((c) => c.endsWith(":"));
  const row = (tag, values) => node("tr", ...head.map((_, i) => {
    const c = node(tag, ...inline(values[i] || "", sources));
    if (align[i]) c.className = "num";
    return c;
  }));
  const wrap = node("div", node("table", node("thead", row("th", head)),
    node("tbody", ...lines.slice(2).map((l) => row("td", cells(l))))));
  wrap.className = "md-table";
  wrap.tabIndex = 0;
  return wrap;
}

const BULLET = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;

// A list and the lists indented under its items.
function list(lines, sources) {
  const base = BULLET.exec(lines[0])[1].length;
  const out = node(/\d/.test(BULLET.exec(lines[0])[2]) ? "ol" : "ul");
  for (let i = 0; i < lines.length;) {
    const m = BULLET.exec(lines[i]);
    const item = node("li", ...inline(m ? m[3] : lines[i].trim(), sources));
    const inner = [];
    for (i += 1; i < lines.length; i += 1) {
      const next = BULLET.exec(lines[i]);
      if (next && next[1].length <= base) break;
      if (next || inner.length) inner.push(lines[i]);
      else item.append(" ", ...inline(lines[i].trim(), sources));
    }
    if (inner.length) item.append(list(inner, sources));
    out.append(item);
  }
  return out;
}

export function renderMarkdown(text, sources = []) {
  const out = document.createDocumentFragment();
  const lines = text.replace(/\r/g, "").split("\n");
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (!line.trim()) { i += 1; continue; }
    const take = (while_) => {
      const from = i;
      for (i += 1; i < lines.length && while_(lines[i]); i += 1);
      return lines.slice(from, i);
    };
    if (/^\s*```/.test(line)) {
      const block = take((l) => !/^\s*```/.test(l));
      i += 1;
      out.append(node("pre", node("code", block.slice(1).join("\n"))));
    } else if (/^#{1,6}\s/.test(line)) {
      i += 1;
      out.append(node("h3", ...inline(line.replace(/^#+\s*/, ""), sources)));
    } else if (RULE.test(line)) {
      i += 1;
      out.append(node("hr"));
    } else if (line.includes("|") && lines[i + 1] && isRule(lines[i + 1])) {
      out.append(table(take((l) => l.includes("|")), sources));
    } else if (BULLET.test(line)) {
      out.append(list(take((l) => l.trim() && (BULLET.test(l) || /^\s{2,}/.test(l))), sources));
    } else if (/^\s*>/.test(line)) {
      const quoted = take((l) => /^\s*>/.test(l)).map((l) => l.replace(/^\s*>\s?/, "")).join("\n");
      out.append(node("blockquote", renderMarkdown(quoted, sources)));
    } else {
      const para = take((l) => l.trim() && !/^(#{1,6}\s|\s*>|\s*```)/.test(l) && !BULLET.test(l) && !RULE.test(l)
        && !(l.includes("|") && lines[i + 1] && isRule(lines[i + 1])));
      out.append(node("p", ...inline(para.map((l) => l.trim()).join(" "), sources)));
    }
  }
  return out;
}
