#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
知识库打包工具

用法：
    python pack.py              # 打完整包（含源文件，可继续编辑）
    python pack.py --readonly   # 打只读包（只含 HTML/PDF，体积减半）
    python pack.py --list       # 只列清单，不打包

产物：../技术知识库_YYYYMMDD_HHMM.zip
"""
import os, sys, zipfile, datetime, re, glob

ROOT = os.path.dirname(os.path.abspath(__file__))
STAMP = datetime.datetime.now().strftime('%Y%m%d_%H%M')

# 需要打包的目录（按知识库结构）
BOOKS = ['it-ops-book', 'docker-book', 'k8s-book', 'model-book', 'prom-book',
         'mysql-book', 'nginx-book', 'sec-book', 'dr-book', 'storage-book',
         'middleware-book', 'k8s-cp-book', 'chaos-book', 'win-book', 'xc-book',
         'jvm-book', 'netdev-book']
LABS = ['ops-labs', 'docker-labs', 'model-labs', 'prom-labs',
        'mysql-labs', 'nginx-labs', 'sec-labs']
PORTAL = 'ops-portal'

# 只读模式排除的目录/文件
EXCLUDE_READONLY = {'src', 'build.py', 'template.html', '__pycache__'}

UNZIP_TIP = """
==========================================================
  解压前请先读这一段
==========================================================

本压缩包内的文件名含中文（《网络设备与机房运维手册.html》等）。

如果你解压后发现文件名变成乱码（例如「µÀÀµ¦îÕÀÑþ...」），
说明你用的解压工具不支持 UTF-8 文件名，此时页面之间的
链接会全部失效，双击 index.html 也无法跳转。

【推荐做法】任选其一：

  1. 用 7-Zip（免费）解压。右键 → 7-Zip → 提取到当前文件夹。
     下载：https://www.7-zip.org/

  2. 用 Bandizip、WinRAR 新版，都支持 UTF-8。

  3. 用 macOS「归档实用工具」、Linux unzip 7.0+，都没问题。

【不要用】Windows 资源管理器「右键 → 全部解压缩」。
  它对 UTF-8 标志位支持不完整，中文名经常乱码。

【已经乱码了怎么办】
  删掉解压出来的目录，换 7-Zip 重新解压即可。
  原压缩包没有被破坏，不需要重新下载。

==========================================================
解压后双击 index.html 即可阅读，无需安装任何软件、无需联网。
==========================================================
"""



def collect(readonly=False):
    """返回 [(绝对路径, 压缩包内相对路径)]"""
    items = []
    base_files = ['index.html', 'pack.py', 'README.md']
    for f in base_files:
        p = os.path.join(ROOT, f)
        if os.path.exists(p):
            items.append((p, f))

    dirs = BOOKS + LABS + [PORTAL]
    for d in dirs:
        root_d = os.path.join(ROOT, d)
        if not os.path.isdir(root_d):
            print('  跳过（不存在）:', d)
            continue
        for dirpath, dirnames, filenames in os.walk(root_d):
            rel_dir = os.path.relpath(dirpath, ROOT).replace('\\', '/')
            parts = rel_dir.split('/')
            if readonly and any(x in EXCLUDE_READONLY for x in parts):
                continue
            dirnames[:] = [x for x in dirnames if not (readonly and x in EXCLUDE_READONLY)]
            for fn in filenames:
                if fn.endswith(('.pyc', '.pyo')):
                    continue
                if readonly and fn in EXCLUDE_READONLY:
                    continue
                if fn.startswith('~$') or fn.startswith('.'):
                    continue
                fp = os.path.join(dirpath, fn)
                rel = os.path.relpath(fp, ROOT).replace('\\', '/')
                items.append((fp, rel))
    return items


def human(n):
    for u in ['B', 'KB', 'MB', 'GB']:
        if n < 1024:
            return '%.1f %s' % (n, u)
        n /= 1024
    return '%.1f TB' % n


def main():
    readonly = '--readonly' in sys.argv
    listonly = '--list' in sys.argv

    print('=' * 60)
    print('  技术知识库打包' + ('（只读版）' if readonly else '（完整版）'))
    print('=' * 60)

    items = collect(readonly)
    total = sum(os.path.getsize(p) for p, _ in items)
    print('文件数: %d' % len(items))
    print('原始体积: %s' % human(total))

    # 分类统计
    exts = {}
    for p, _ in items:
        e = os.path.splitext(p)[1].lower() or '(无扩展名)'
        exts[e] = exts.get(e, 0) + 1
    print('构成: ' + ', '.join('%s×%d' % (k, v) for k, v in
                              sorted(exts.items(), key=lambda x: -x[1])[:6]))

    if listonly:
        print('\n--- 文件清单（前 40）---')
        for p, rel in items[:40]:
            print('  %-60s %s' % (rel, human(os.path.getsize(p))))
        return

    out = os.path.join(os.path.dirname(ROOT),
                       '技术知识库%s_%s.zip' % ('_只读' if readonly else '', STAMP))
    print('\n打包中...')
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for i, (p, rel) in enumerate(items, 1):
            z.write(p, rel)
            if i % 300 == 0:
                print('  %d/%d' % (i, len(items)), end='\r')
        # 解压提示（文件名含中文，部分工具会乱码）
        z.writestr(zipfile.ZipInfo('!!解压前请读我.txt'),
                   UNZIP_TIP.encode('utf-8'))
    size = os.path.getsize(out)
    print('  %d/%d 完成' % (len(items), len(items)))
    print()
    print('产物: %s' % out)
    print('体积: %s  （压缩率 %.0f%%）' % (human(size), size / total * 100))
    print()
    print('提醒: 包内文件名含中文，请用 7-Zip / Bandizip 解压。')
    print('      Windows 自带"全部解压缩"可能把中文名变成乱码。')


if __name__ == '__main__':
    main()
