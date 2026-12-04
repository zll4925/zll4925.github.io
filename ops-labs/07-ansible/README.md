# 实验 7 · Ansible 自动化配置

对应《IT 运维入门到实战》第 18 章。

**目标**：写一个**幂等**的 playbook —— 跑第二次必须 `changed=0`。这是判断一个人会不会 Ansible 的唯一标准。

---

## 为什么幂等这么重要

```bash
ansible-playbook site.yml     # 第一次：changed=7
ansible-playbook site.yml     # 第二次：changed=0  ← 这才是对的
```

不幂等的脚本会：重跑就重启服务、重跑就追加一行配置、重跑就报"文件已存在"。
**能安全重复执行，才敢在凌晨三点重跑。**

---

## 跑起来

### 方式 A：本机（推荐先这样验证）

```bash
cd 07-ansible
pip install ansible

# 先演练，看它"打算"做什么，不会真的改
ansible-playbook site.yml --check --diff

# 真跑（需要 sudo，因为要装包、改 /etc）
ansible-playbook site.yml

# 再跑一次，观察 changed 数
ansible-playbook site.yml
```

> 本机默认用 `http_port: 8080`，避免和已有服务抢 80 端口。
> 装 nginx 会真的装到你机器上，不想装就用 Docker：
> ```bash
> docker run -d --name ansible-target -p 8080:8080 ubuntu:22.04 sleep infinity
> docker exec ansible-target bash -c "apt update && apt install -y python3 sudo"
> # 然后把 inventory 的 webservers 指向这个容器 IP
> ```

### 方式 B：远程服务器

```bash
# 改 inventory/hosts.yml 里的 IP
ansible all -m ping                  # 先确认能连
ansible-playbook site.yml --limit web1
```

---

## 验证幂等性

```bash
ansible-playbook site.yml | tail -5
# PLAY RECAP 里应该看到：
# localhost : ok=8 changed=0 unreachable=0 failed=0 skipped=2

# 如果 changed 不是 0，用 --check --diff 找出哪个任务在"每次都改"
ansible-playbook site.yml --check --diff | grep -B2 -A5 "changed"
```

---

## 三个必做练习

### 练习 A：改模板，看页面变

```bash
# 改 roles/webserver/templates/index.html.j2，比如加一行
# 然后重跑
ansible-playbook site.yml --tags content
curl localhost:8080 | grep "你加的内容"
```

### 练习 B：故意弄坏配置，看 validate 拦住

```bash
# 在 site.conf.j2 里写一个语法错误，比如把 server 块的大括号删掉
ansible-playbook site.yml --tags config
# 预期：任务失败，报 "nginx: configuration file ... test failed"
# 关键：此时线上的 nginx 配置**没有被覆盖**，服务还在正常跑
```

这就是 `validate:` 的价值 —— **先校验再落盘**，而不是写完发现起不来。

### 练习 C：handler 只触发一次

```bash
# 同时改 site.conf.j2 和 index.html.j2
ansible-playbook site.yml
# 观察输出：两个 template 任务都是 changed，但 "reload nginx" 只出现一次
```

---

## 验收标准

- [ ] 第二次执行 `changed=0`
- [ ] `--check --diff` 能看清每个任务会改什么
- [ ] 模板语法错误时，playbook 失败但线上服务不受影响
- [ ] 能解释 `notify` + `handler` 为什么能避免"改 5 个文件重启 5 次"
- [ ] 能说出 `defaults/main.yml` 和 `vars/main.yml` 的优先级差异

---

## 核心概念速查

| 概念 | 作用 | 坑 |
|---|---|---|
| `tasks` | 按顺序执行的动作 | 顺序错了会失败（先建目录再放文件） |
| `handlers` | 被 notify 后**最后统一执行一次** | 不写 `notify` 就不会触发 |
| `defaults` | 默认变量，优先级最低 | 适合放"可覆盖的默认值" |
| `vars` | 角色变量，优先级高于 defaults | 不该被外部改的放这里 |
| `templates` | Jinja2 渲染 | 变量名拼错不会报错，会渲染成空 |
| `--check` | 只演练不执行 | 依赖前一步结果的任务会误报 |
| `--diff` | 显示文件差异 | 和 `--check` 一起用最有价值 |
| `tags` | 分组执行 | 忘了打 tag 就只能全跑 |
| `validate` | 落盘前校验 | 只对 template/copy 有效 |

---

## 常见报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `MODULE FAILURE ... No module named apt` | 目标机没装 python3-apt | `apt install python3-apt` |
| `Missing sudo password` | 需要密码但没给 | `-K` 参数，交互输入 |
| `UNREACHABLE ... Permission denied` | SSH 密钥没配 | `ssh-copy-id user@host` |
| `couldn't resolve module/action 'community.general.ufw'` | 集合没装 | `ansible-galaxy collection install community.general` |
| 每次都 `changed` | 用了 `shell`/`command` 而不是专用模块 | 换 `apt`/`file`/`template`/`systemd` |
| `Destination directory /etc/nginx/sites-enabled does not exist` | nginx 没装 | 检查任务顺序，装包要在前面 |
| 中文乱码 | 目标机 locale | 加 `environment: {LANG: C.UTF-8}` |

---

## 从 Ansible 到"配置即代码"

Ansible 是**过程式**的（告诉它怎么做），Terraform 是**声明式**的（告诉它要什么）。
两者常配合使用：

```
Terraform  →  创建服务器、网络、负载均衡（基础设施）
Ansible    →  在服务器上装软件、改配置、部署应用（配置）
K8s/GitOps →  应用本身的编排（应用层）
```

下一层抽象是"服务器都不用管了"——这就是容器和 K8s 要解决的问题。
