# -*- coding: utf-8 -*-
"""
把当前 workspace 打包成一个可以直接部署到 GitHub Pages 的目录（_site/）。

做什么:
  1. 复制所有 HTML（首页、门户、17 本书）
  2. 复制 markdown 源文件与 build 脚本（可选，用 --with-src）
  3. 把首页里指向不存在 PDF 的链接置灰（--strip-pdf 则全部置灰）
  4. 生成 .nojekyll（GitHub Pages 绕过 Jekyll，避免下划线开头的文件被忽略）
  5. 不复制 PDF（体积原因）、不复制实验运行产物、不复制 .workbuddy

用法:
    python build_site.py                # 默认：只发 HTML + 置灰所有 PDF
    python build_site.py --with-src     # 同时把 src/*.md 一起发布（可在线看源码）
"""
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, '_site')

BOOKS = [
    'it-ops-book', 'docker-book', 'k8s-book', 'model-book', 'prom-book',
    'mysql-book', 'nginx-book', 'sec-book', 'dr-book', 'storage-book',
    'middleware-book', 'k8s-cp-book', 'chaos-book', 'win-book', 'xc-book',
    'jvm-book', 'netdev-book',
]
EXTRA_DIRS = ['ops-portal', 'ops-labs', 'model-labs', 'prom-labs',
              'sec-labs', 'mysql-labs', 'nginx-labs', 'docker-labs']

SKIP_EXT = {'.pdf', '.pyc', '.pyo', '.zip', '.log', '.tmp'}
SKIP_DIRS = {'__pycache__', '.git', '.workbuddy', '_site', 'node_modules'}

PDF_PAT = re.compile(r'<a class="pdf" href="([^"]+\.pdf)">PDF</a>')
PDF_OFF = '<span class="pdf off" title="PDF 未随站点发布">PDF 未发布</span>'

# 另外两种不带 class="pdf" 的变体：正文里的 PDF 引用
PDF_PAT2 = re.compile(r'<a href="([^"]+\.pdf)">(打印版\s*<i>PDF</i>|整本\s*<i>PDF</i>)</a>')
PDF_PAT3 = re.compile(r'<a href="([^"]+\.pdf)">(.*?)</a>')


def copy_tree(src, dst, with_src):
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = os.path.relpath(root, ROOT)
        target = os.path.join(OUT, rel)
        os.makedirs(target, exist_ok=True)
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in SKIP_EXT:
                continue
            if ext == '.md' and not with_src:
                continue
            shutil.copy2(os.path.join(root, f), os.path.join(target, f))


def main():
    with_src = '--with-src' in sys.argv

    if os.path.exists(OUT):
        shutil.rmtree(OUT)
    os.makedirs(OUT)

    # 根文件
    for f in ('index.html', 'README.md'):
        p = os.path.join(ROOT, f)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(OUT, f))

    # 各书目录 + 实验目录
    for d in BOOKS + EXTRA_DIRS:
        p = os.path.join(ROOT, d)
        if os.path.isdir(p):
            copy_tree(p, os.path.join(OUT, d), with_src)

    # 首页与门户里的 PDF 链接全部置灰
    total_off = 0
    for rel_html in ('index.html', os.path.join('ops-portal', 'index.html')):
        fp = os.path.join(OUT, rel_html)
        if not os.path.exists(fp):
            continue
        html = open(fp, encoding='utf-8').read()

        n1 = len(PDF_PAT.findall(html))
        html = PDF_PAT.sub(PDF_OFF, html)

        def repl2(m):
            return '<span class="pdf-off-inline">%s（PDF 未发布）</span>' % m.group(2)
        n2 = len(PDF_PAT2.findall(html))
        html = PDF_PAT2.sub(repl2, html)

        def repl3(m):
            label = re.sub(r'<i>[^<]*</i>', '', m.group(2)).strip()
            return '<span class="pdf-off-inline">%s</span>' % label
        n3 = len(PDF_PAT3.findall(html))
        html = PDF_PAT3.sub(repl3, html)

        if '.pdf.off' not in html:
            css = ('.pdf.off{opacity:.45;cursor:default;pointer-events:none;'
                   'text-decoration:none;font-size:13px}'
                   '.pdf-off-inline{opacity:.5;text-decoration:line-through}')
            html = html.replace('</style>', '  ' + css + '\n</style>', 1)

        open(fp, 'w', encoding='utf-8').write(html)
        total_off += n1 + n2 + n3
        print('  %-24s 置灰 %d + %d + %d' % (rel_html, n1, n2, n3))

    # .nojekyll：让 GitHub Pages 不做 Jekyll 处理
    open(os.path.join(OUT, '.nojekyll'), 'w').close()

    # 统计
    total = 0
    count = 0
    for root, dirs, files in os.walk(OUT):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
            count += 1

    print('构建完成 -> _site/')
    print('  文件 %d 个，总 %.1f MB' % (count, total / 1024 / 1024))
    print('  PDF 链接置灰合计 %d 处' % total_off)
    print('  .nojekyll 已生成')


if __name__ == '__main__':
    main()
