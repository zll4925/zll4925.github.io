#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 src/*.md 编译成一本单文件电子书 book.html"""
import os, re, html, glob

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
OUT = os.path.join(ROOT, "WindowsServer与AD运维手册.html")


def inline(t: str) -> str:
    t = html.escape(t, quote=False)
    codes = []

    def rep(m):
        codes.append(m.group(1))
        return "\x00%d\x00" % (len(codes) - 1)

    t = re.sub(r"`([^`]+)`", rep, t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<em>\1</em>", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: '<code class="ic">%s</code>' % codes[int(m.group(1))], t)
    return t


def code_block(lang: str, body: str) -> str:
    lines = []
    for ln in body.split("\n"):
        esc = html.escape(ln, quote=False)
        if re.match(r"^\s*#", ln) or (lang == "sql" and re.match(r"^\s*--", ln)):
            esc = '<span class="cm">%s</span>' % esc
        lines.append(esc)
    if lang in ("", "text", "plain"):
        # 无语言标记 / text：多为 ASCII 图、公式、命令输出，用浅色卡片，去掉顶部装饰栏
        return '<pre class="code plain"><code>%s</code></pre>' % "\n".join(lines)
    cls = "code code-" + lang
    head = '<div class="codebar"><span class="dot"></span><span class="lang">%s</span></div>' % lang
    return '<pre class="%s">%s<code>%s</code></pre>' % (cls, head, "\n".join(lines))


CALLOUT = {"tip": ("一句话记住", "tip"), "note": ("补充说明", "note"),
           "warn": ("小心踩坑", "warn"), "do": ("动手试试", "do")}


def split_row(line: str):
    """按 | 拆分表格行,但不拆行内代码里的 |"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells, buf, incode = [], [], False
    for ch in s:
        if ch == "`":
            incode = not incode
            buf.append(ch)
        elif ch == "|" and not incode:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    cells.append("".join(buf).strip())
    return cells


def md_to_html(text: str, prefix: str = ""):
    lines = text.split("\n")
    out, i, n = [], 0, len(lines)
    heads = []
    hcount = [0]
    in_list = None  # 'ul' | 'ol'
    para = []

    def flush_para():
        nonlocal para
        if para:
            out.append("<p>%s</p>" % inline(" ".join(para)))
            para = []

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</%s>" % in_list)
            in_list = None

    while i < n:
        ln = lines[i]
        s = ln.strip()

        # 代码块
        if s.startswith("```"):
            flush_para(); close_list()
            lang = s[3:].strip()
            i += 1
            buf = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i]); i += 1
            i += 1
            out.append(code_block(lang, "\n".join(buf)))
            continue

        # 提示框
        m = re.match(r"^:::\s*(\w+)\s*(.*)$", s)
        if m:
            flush_para(); close_list()
            kind = m.group(1).lower()
            title = m.group(2).strip()
            i += 1
            buf = []
            while i < n and lines[i].strip() != ":::":
                buf.append(lines[i]); i += 1
            i += 1
            label, cls = CALLOUT.get(kind, ("提示", kind))
            title = title or label
            body_html, _ = md_to_html("\n".join(buf).strip())
            out.append('<div class="callout %s"><div class="c-title">%s</div>%s</div>'
                       % (cls, inline(title), body_html))
            continue

        # 空行
        if not s:
            flush_para(); close_list(); i += 1; continue

        # 分隔线
        if re.match(r"^---+$", s):
            flush_para(); close_list(); out.append('<hr class="sep">'); i += 1; continue

        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            flush_para(); close_list()
            lvl = len(m.group(1))
            txt = m.group(2).strip()
            hcount[0] += 1
            hid = ("%s-h%d" % (prefix, hcount[0])) if prefix else ("h%d" % hcount[0])
            if lvl <= 3:
                heads.append((lvl, txt, hid))
            out.append('<h%d id="%s">%s</h%d>' % (lvl, hid, inline(txt), lvl))
            i += 1
            continue

        # 表格
        if s.startswith("|") and i + 1 < n and re.match(r"^\|[\s:\-\|]+\|$", lines[i + 1].strip()):
            flush_para(); close_list()
            cells = split_row(s)
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(split_row(lines[i]))
                i += 1
            th = "".join("<th>%s</th>" % inline(c) for c in cells)
            tb = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % inline(c) for c in r) for r in rows)
            out.append('<div class="tbl"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (th, tb))
            continue

        # 引用
        if s.startswith(">"):
            flush_para(); close_list()
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip().lstrip(">").strip()); i += 1
            out.append('<blockquote>%s</blockquote>' % "".join("<p>%s</p>" % inline(b) for b in buf if b))
            continue

        # 列表
        m = re.match(r"^[-*]\s+(.*)$", s)
        m2 = re.match(r"^\d+\.\s+(.*)$", s)
        if m or m2:
            flush_para()
            want = "ul" if m else "ol"
            if in_list != want:
                close_list()
                out.append("<%s>" % want)
                in_list = want
            item = m.group(1) if m else m2.group(1)
            indent = len(ln) - len(ln.lstrip())
            cls = ' class="sub"' if indent >= 2 else ""
            out.append("<li%s>%s</li>" % (cls, inline(item)))
            i += 1
            continue

        # 普通段落
        close_list()
        para.append(s)
        i += 1

    flush_para(); close_list()
    return "\n".join(out), heads


def parse_file(path, prefix=""):
    raw = open(path, encoding="utf-8").read()
    part = ""
    m = re.search(r"<!--\s*part:\s*(.+?)\s*-->", raw)
    if m:
        part = m.group(1)
        raw = raw.replace(m.group(0), "")
    body, heads = md_to_html(raw.strip(), prefix)
    t = re.search(r"<h1[^>]*>(.*?)</h1>", body)
    title = t.group(1) if t else os.path.basename(path)
    return {"part": part, "title": re.sub(r"<[^>]+>", "", title), "body": body,
            "heads": [h for h in heads if h[0] == 2], "file": os.path.basename(path)}


def main():
    files = sorted(glob.glob(os.path.join(SRC, "*.md")))
    chs = [parse_file(f, "ch%02d" % i) for i, f in enumerate(files)]
    nav, sections = [], []
    last_part = None
    for idx, c in enumerate(chs):
        if c["part"] and c["part"] != last_part:
            nav.append('<div class="nav-part">%s</div>' % c["part"])
            last_part = c["part"]
        cid = "ch%02d" % idx
        sub = "".join('<a class="nav-h2" href="#%s">%s</a>' % (h[2], h[1].replace("`", "")) for h in c["heads"])
        nav.append('<a class="nav-ch" data-id="%s" href="#%s">%s</a>%s'
                   % (cid, cid, c["title"], '<div class="nav-subs">%s</div>' % sub if sub else ""))
        sections.append('<section class="chapter" id="%s">%s</section>' % (cid, c["body"]))

    titles = [c["title"] for c in chs]
    cover = """
<div class="cover">
  <div class="cover-kicker">从一台加入域的服务器 · 到一次域控全挂的上午</div>
  <h1 class="cover-title">Windows Server<br><span>与 AD 运维</span></h1>
  <p class="cover-sub">AD 的逻辑结构 · LDAP 与 Kerberos · 域控部署与 FSMO · 站点与复制 · DNS 是 AD 的命 · 组策略 · 认证协议与加固 · 文件服务与 DFS · 证书服务 · 高可用与恢复</p>
  <p class="cover-desc">"重启一下试试"是 Windows 运维最常被嘲笑的一句话，也是它最常有效的一句话——因为多数人不清楚那些服务之间的依赖顺序。AD 不是一个服务，是一套认证基础设施：DNS 错了它起不来，时间偏了它认证失败，复制断了它悄悄不一致。这本书把这些依赖一条条拆开。</p>
  <a class="cover-btn" href="#ch00">开始阅读 →</a>
  <div class="cover-meta">%d 章 · 7 个部分 · 配套实验与速查表</div>
</div>
""" % len(chs)

    toc, lastp = [], None
    for idx, c in enumerate(chs):
        if c["part"] and c["part"] != lastp:
            toc.append('<div class="toc-part">%s</div>' % c["part"])
            lastp = c["part"]
        t = re.sub(r"^第\s*\d+\s*章\s*", "", c["title"])
        toc.append('<a class="toc-ch" href="#ch%02d"><span class="n">%s</span><span class="t">%s</span></a>'
                   % (idx, ("%02d" % idx), t))
    toc_html = ('<div class="toc-page"><div class="toc-kicker">CONTENTS</div>'
                '<h2 class="toc-title">目录</h2><div class="toc-grid">%s</div></div>' % "\n".join(toc))

    tpl = open(os.path.join(ROOT, "template.html"), encoding="utf-8").read()
    page = (tpl.replace("{{TOC}}", toc_html)
               .replace("{{NAV}}", "\n".join(nav))
               .replace("{{SECTIONS}}", "\n".join(sections))
               .replace("{{COVER}}", cover)
               .replace("{{TITLES}}", __import__("json").dumps(titles, ensure_ascii=False)))
    open(OUT, "w", encoding="utf-8").write(page)
    total = sum(len(c["body"]) for c in chs)
    print("OK chapters=%d chars=%d -> %s" % (len(chs), total, OUT))


if __name__ == "__main__":
    main()
