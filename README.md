# 技术知识库 · 十七本书 + 七套实验

一个完全离线的技术知识库，**不依赖任何外部服务**，双击 `index.html` 就能打开。

---

## 一、怎么打开

### 方式一：直接双击（最简）

双击根目录的 `index.html`，浏览器会打开首页。

所有页面都是**单文件 HTML**，CSS 和 JS 全部内联，不需要服务器、不需要联网、不需要安装任何东西。

### 方式二：起一个本地服务（可选，体验更好）

某些浏览器对 `file://` 协议有额外限制（比如剪贴板 API 需要 HTTPS 或 localhost）。如果「复制代码」按钮不工作，起一个本地服务：

```bash
# Python 3（推荐，无需安装）
cd 技术知识库目录
python -m http.server 8080

# 然后浏览器打开
http://localhost:8080
```

```bash
# 或者用 Node.js
npx serve .
```

### 方式三：放到内网服务器共享

因为**全部是相对路径**，可以直接把整个目录丢到任意 web 服务器的任意路径下：

```bash
# Nginx 示例
cp -r 技术知识库 /usr/share/nginx/html/kb
# 访问 http://your-server/kb/
```

目录可以改名、可以嵌套任意层级，链接不会坏。

---

## 二、目录结构

```
.
├── index.html            ← 首页，从这里进入
├── ops-portal/
│   └── index.html        ← 全文检索（415 章 / 3849 节 都建了索引）
│
├── it-ops-book/          ← 17 本书，每本一个目录
├── docker-book/
├── k8s-book/
├── model-book/
├── prom-book/
├── mysql-book/
├── nginx-book/
├── sec-book/
├── dr-book/
├── storage-book/
├── middleware-book/
├── k8s-cp-book/
├── chaos-book/
├── win-book/
├── xc-book/
├── jvm-book/
└── netdev-book/
    ├── xxx.html          ← 编译产物，用来读
    ├── xxx.pdf           ← PDF 版，用来打印
    ├── build.py          ← 构建脚本
    ├── template.html     ← 页面模板
    └── src/              ← Markdown 源文件，用来改
        ├── 00-intro.md
        ├── 01-xxx.md
        └── ...
│
├── ops-labs/             ← 7 套实验仓库
├── docker-labs/
├── model-labs/
├── prom-labs/
├── mysql-labs/
├── nginx-labs/
└── sec-labs/
│
└── pack.py               ← 打包脚本
```

---

## 三、阅读功能

| 功能 | 怎么用 |
|---|---|
| **全文检索** | 首页搜索框，或按 `/` 聚焦。跨 17 本书记忆 |
| **返回首页** | 每本书顶栏有 3 个入口：左侧箭头、右侧「首页」按钮、侧栏底部 |
| **阅读设置** | 顶栏 `Aa` 按钮：正文字号 / 行宽 / 代码字号 / 主题，实时生效 |
| **主题切换** | 顶栏 `◐ 主题`，或阅读设置里切 |
| **章节跳转** | 键盘 `←` `→` 翻章 |
| **复制代码** | 代码块右上角「复制」 |
| **阅读进度** | 自动记住每本书读到第几章，首页会显示「继续阅读」 |
| **打印 / PDF** | 侧栏底部「打印 / 存 PDF」，专门的打印样式 |

---

## 四、怎么改内容

书的内容源文件是 `src/*.md`，**改 Markdown 再重新编译**，不要直接改 HTML（会被覆盖）。

```bash
cd netdev-book
# 编辑 src/05-firewall.md ...
python build.py
# 输出：网络设备与机房运维手册.html
```

### Markdown 约定

```markdown
<!-- part: 一、物理层 -->        ← 必须放文件第一行，声明所属部分
# 第 1 章　标题                  ← 章标题，用全角空格 U+3000

## 1.1 小节                      ← 二级标题，进侧栏导航
### 1.1.1 子小节                 ← 三级标题

::: tip 一句话记住               ← 四种提示框
内容
:::
```

提示框四种类型：`tip`（一句话记住）、`warn`（小心踩坑）、`note`（补充说明）、`do`（动手试试）。

代码块用三个反引号加语言名，`text` 或不写语言会渲染成浅色卡片（用于 ASCII 图、命令输出）。

---

## 五、怎么重新打包

改完内容后，在根目录跑：

```bash
python pack.py              # 完整包（含源文件，约 20 MB）
python pack.py --readonly   # 只读包（只含 HTML/PDF，约 15 MB）
python pack.py --list       # 只看清单，不打包
```

产物会生成在**上一级目录**，文件名带时间戳。

---

## 六、迁移到另一台电脑

### 情况 1：只是想读

直接复制整个文件夹（或解压 zip），双击 `index.html`。**不需要装 Python，不需要联网。**

推荐用 U 盘或网盘传，93 MB 左右。

### 情况 2：想继续编辑内容

除了上面的文件，还需要 **Python 3.7+**（`build.py` 只用了标准库，无需 pip install）。

验证：

```bash
python --version     # 应该 ≥ 3.7
cd netdev-book && python build.py
```

### 情况 3：想重新生成 PDF

需要 **Google Chrome**（或 Edge / Chromium）。`build.py` 不生成 PDF，PDF 是用 Chrome 无头模式打印出来的：

```bash
chrome --headless=new --disable-gpu --no-pdf-header-footer \
       --virtual-time-budget=60000 \
       --print-to-pdf=out.pdf \
       "file:///绝对路径/xxx.html"
```

注意 `file:///` 后面要是**绝对路径**，Windows 下把 `\` 换成 `/`。

---

## 七、常见问题

**Q：双击打开后，搜索框按回车没反应？**
门户搜索需要 JS 正常执行。如果浏览器装了严格的脚本拦截插件（如 NoScript），需要放行本地文件。

**Q：复制代码按钮点了没反应？**
`navigator.clipboard` 在 `file://` 下可能被浏览器禁用。用「方式二」起本地服务即可。

**Q：PDF 里代码块的换行乱了？**
PDF 是用 Chrome 打印的，代码块会自动折行。要改字号可以调 `template.html` 里 `@media print` 的 `pre.code code{font-size:11.5px}`。

**Q：能不能只带走某一本书？**
可以。每本书的目录是自包含的，单独拷 `netdev-book/` 出去，双击里面的 HTML 就能读。只是「返回首页」按钮会失效（指向不存在的 `../index.html`），其余功能正常。

**Q：能装到手机上读吗？**
可以。放到服务器上，手机浏览器访问即可。窄屏已经做过适配（顶栏折叠、表格横向滚动、代码块自适应）。
