# -*- coding: utf-8 -*-
"""
按仓库中实际存在的 PDF 文件，启用或禁用 index.html 里的 PDF 下载链接。

用法:
    python fix_pdf_links.py          # 磁盘上有的 PDF -> 保留链接，没有的 -> 转成灰色不可点
    python fix_pdf_links.py --strip  # 全部移除 PDF 按钮（只发 HTML 时用）

设计说明:
    不删除 <a> 标签，而是加 class="pdf off" 并去掉 href。
    这样 CSS 能把它渲染成灰色说明文字，用户不会点到 404，
    将来 PDF 传上去以后重跑一次脚本就自动恢复。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(ROOT, 'index.html')

PAT = re.compile(r'<a class="pdf" href="([^"]+\.pdf)">PDF</a>')

def main():
    strip_all = '--strip' in sys.argv
    html = open(INDEX, encoding='utf-8').read()

    kept, disabled = 0, 0

    def repl(m):
        nonlocal kept, disabled
        rel = m.group(1)
        if strip_all or not os.path.exists(os.path.join(ROOT, rel)):
            disabled += 1
            return ('<span class="pdf off" title="PDF 暂未发布">'
                    'PDF 未发布</span>')
        kept += 1
        return m.group(0)

    new = PAT.sub(repl, html)

    # 补一条 CSS（只在首次运行时插入）
    if 'class="pdf off"' in new and '.pdf.off' not in new:
        css = (
            '.pdf.off{opacity:.45;cursor:default;pointer-events:none;'
            'text-decoration:none;font-size:13px}'
        )
        new = new.replace('</style>', '  ' + css + '\n</style>', 1)

    open(INDEX, 'w', encoding='utf-8').write(new)
    print('PDF 链接：保留 %d 个，置灰 %d 个' % (kept, disabled))


if __name__ == '__main__':
    main()
