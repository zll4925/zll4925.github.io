# 部署到 GitHub Pages

这份文档记录本站如何发布到 GitHub，以及后续怎么加新文档。

访问地址：**https://zll4925.github.io/**

---

## 一、仓库结构

```
仓库根目录
├── index.html                  ← 首页（访问入口）
├── ops-portal/index.html       ← 搜索门户
├── <book>/                     ← 17 本书，每本一个目录
│   ├── <书名>.html             ← 单文件 HTML，双击可读
│   ├── template.html           ← 构建模板（不发布）
│   ├── build.py                ← 构建脚本
│   └── src/*.md                ← 章节源文件
├── <xxx>-labs/                 ← 实验目录
├── build_site.py               ← 生成 _site/（发布目录）
├── check_links.py              ← 站内链接自检
├── make_pdf.py                 ← 生成 PDF（PDF 不进 Git）
├── rebuild_portal.py           ← 重建门户搜索索引
├── .github/workflows/pages.yml ← 自动部署
└── .gitignore                  ← 排除 PDF、_site、缓存
```

**关键点：GitHub Pages 发布的不是仓库根目录，而是 `build_site.py` 生成的 `_site/`。**
这样 `.py` 脚本、构建模板、运行时产物都不会被公开成网页。

---

## 二、首次部署（一次性操作）

### 第 1 步：清空现有仓库

仓库 `zll4925/zll4925.github.io` 原是 Hexo 博客，已备份到 `C:\workfile\_backup\`（含 repo.zip 与解压后的完整副本）。

```bash
cd C:\workfile
git clone https://github.com/zll4925/zll4925.github.io.git
cd zll4925.github.io
git rm -rf .
git commit -m "chore: 清空仓库，准备发布技术知识库"
git push origin main
```

### 第 2 步：本地初始化并推送

在 `C:\workfile\workbuddy_workspace` 下执行（把 `你的用户名` 换成实际的）：

```bash
git init
git branch -M main

# 先确认 PDF 没被加进去
git add -A
git status --short | grep -c '\.pdf$'    # 应该输出 0

git commit -m "init: 技术知识库 17 本书 + 门户 + 部署配置"

git remote add origin https://github.com/zll4925/zll4925.github.io.git
git push -u origin main
```

**第一次 push 会要凭据。** GitHub 已经不支持密码，要用 Personal Access Token：

1. 打开 <https://github.com/settings/tokens> → Generate new token (classic)
2. 勾选 `repo` 和 `workflow` 两个 scope
3. 生成后复制 token（只显示一次）
4. push 时 Username 填你的用户名，Password **粘贴 token**

> 想免得每次输密码，配 SSH key 更省事：<https://github.com/settings/keys>

### 第 3 步：打开 Pages

1. 仓库页 → **Settings** → 左侧 **Pages**
2. **Source** 选 **GitHub Actions**（不是 "Deploy from a branch"）
3. 保存

### 第 4 步：触发部署

往 `main` 推任何 commit 都会触发。也可以手动：

仓库页 → **Actions** → 左侧 `Deploy to GitHub Pages` → 右上 **Run workflow**

等 1~2 分钟，Actions 里出现绿色勾，地址就是：
**https://zll4925.github.io/**

---

## 三、日常更新

### 改了某本书的内容

```bash
cd C:\workfile\workbuddy_workspace\model-book
python build.py                    # 重新生成 HTML
cd ..
python rebuild_portal.py           # 重建门户搜索索引
python build_site.py               # 本地预演发布（可选）
python check_links.py _site        # 检查链接（可选）

git add -A
git commit -m "model-book: 修正第 38 章显存估算"
git push
```

推送后 1~2 分钟自动上线。

### 加一本新书

1. 建目录 `<新书>-book/`，复用任一本书的 `build.py` 和 `template.html`
2. 写 `src/*.md`，逐个 `python build.py`
3. 在 `build_site.py` 的 `BOOKS` 列表里加上目录名
4. 在 `rebuild_portal.py` 的 `BOOKS` 列表里加上
5. 在根 `index.html` 里加一张书卡
6. 跑 `rebuild_portal.py` → 更新首页统计 → `build_site.py`
7. commit & push

### 重新发布 PDF（如果以后想发）

PDF 不进 Git，用 GitHub Releases 托管：

```bash
# 建一个 tag 并上传 PDF
gh release create v1.0 --title "v1.0 PDF 全集" *.pdf */[!t]*.pdf
```

然后把 `build_site.py` 里的 PDF 置灰逻辑改成指向 Release 下载地址即可。

---

## 四、本地预览

```bash
python build_site.py
cd _site
python -m http.server 8080
```

浏览器打开 <http://localhost:8080>。
（一定要用 http 服务打开，`file://` 下部分 JS 功能会受限。）

---

## 五、常见问题

**Q: Actions 报错 "Pages is not enabled"？**
Settings → Pages → Source 必须选 **GitHub Actions**，不能选 branch。

**Q: 页面 404，但 Actions 是绿的？**
等 1~2 分钟 CDN 生效。仍然 404 就检查 Settings → Pages 里显示的 URL 是否和你要访问的一致。

**Q: 中文文件名会不会有问题？**
不会。GitHub Pages 支持 UTF-8 路径。已验证 4600+ 条站内链接全部可达。

**Q: 仓库体积？**
不含 PDF 约 17 MB（HTML 8.7 MB + markdown 源码 + 脚本）。加 `.git` 历史后首次 clone 约 20 MB。

**Q: 想绑自己的域名？**
1. 在仓库根加一个 `CNAME` 文件，内容是你的域名（如 `docs.example.com`）
2. 域名 DNS 加一条 CNAME 记录指向 `zll4925.github.io`
3. Settings → Pages → Custom domain 填入并勾选 Enforce HTTPS

GitHub 会自动签发 Let's Encrypt 证书。

**Q: 想让搜索引擎收录 / 不被收录？**
不要收录：仓库根加 `robots.txt`，内容 `User-agent: *\nDisallow: /`。
要收录：什么都不用做，但建议加 sitemap。

---

## 六、这套流程做了什么保证

`build_site.py` + `check_links.py` 在每次部署前自动跑：

- 只发布 HTML 和必要资源，不泄漏构建脚本与源模板
- 首页里指向 PDF 的链接自动置灰，不会出现 404
- 4517 条站内链接全部校验，有一条坏链 CI 就红
- 生成 `.nojekyll`，避免 GitHub Pages 的 Jekyll 忽略特殊目录

这套检查在本地和 CI 里跑的是同一个脚本，所以**本地能过，线上就能过**。
