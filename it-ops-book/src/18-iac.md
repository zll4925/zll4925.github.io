# 第 18 章　基础设施即代码:Ansible 与 Terraform

前面几章,我们让"应用"变得可复现了:镜像一构建,处处一样。

但还有一个东西没管住:**机器本身**。服务器上的内核参数、防火墙规则、时区、NTP、用户、目录权限——这些如果靠"登上机器敲命令",那你就永远有一批"祖传服务器":**没人知道它上面被改过什么,也没人敢重装。**

**基础设施即代码(IaC)就是把"机器长什么样"也写成文件,进 git,能 review,能重建。**

## 两种思路:你要"过程"还是"结果"

**命令式(Ansible)**:你写"先装 Nginx,再改配置,再启动"。

```yaml
- name: 安装 nginx
  apt: name=nginx state=present
- name: 启动
  service: name=nginx state=started
```

**声明式(Terraform)**:你写"我要 3 台 4 核 8G 的机器,在杭州可用区"。

```hcl
resource "alicloud_instance" "web" {
  count         = 3
  instance_type = "ecs.c7.xlarge"
}
```

区别在于:**命令式关心"怎么做到",声明式只关心"最终是什么样"。**

两者都必须**幂等**——执行一次和执行十次,结果相同。这是 IaC 能"反复运行而不出事"的根本。

## Ansible:管配置,不用装 agent

Ansible 最大的优点是**无 agent**:只要能 SSH,就能管。这让它在"手上一堆存量机器"的环境里极其好用。

```ini
# inventory.ini —— 机器清单
[web]
10.0.1.21 ansible_user=ops
10.0.1.22 ansible_user=ops

[db]
10.0.1.30 ansible_user=ops
```

```yaml
# site.yml
- hosts: web
  become: yes
  vars:
    domain: shop.com
  tasks:
    - name: 安装基础软件
      apt:
        name: [nginx, curl, chrony]
        state: present
        update_cache: yes

    - name: 时区设为上海
      timezone: name=Asia/Shanghai

    - name: 下发 nginx 配置
      template:
        src: templates/shop.conf.j2
        dest: /etc/nginx/conf.d/shop.conf
        mode: "0644"
      notify: reload nginx          # 只有配置变了才触发重启

  handlers:
    - name: reload nginx
      service: name=nginx state=reloaded
```

```bash
ansible-playbook -i inventory.ini site.yml --check    # 先"空跑"看会改什么
ansible-playbook -i inventory.ini site.yml            # 真正执行
```

`--check` 是个极好的习惯:**先看它打算改什么,再决定要不要执行**。这和 `terraform plan` 是同一个思想。

**`notify/handlers` 是 Ansible 的精髓**:配置没变就不重启服务。这让"每天跑一遍"变成安全的操作,而不是"每次都重启一遍"。

## Terraform:管资源,负责"造机器"

Terraform 管的是**云上资源**:ECS、VPC、负载均衡、数据库、DNS 记录。

```hcl
terraform {
  required_providers {
    alicloud = { source = "aliyun/alicloud", version = "~> 1.230" }
  }
  backend "oss" {                  # state 存到远端,团队共享
    bucket = "shop-tfstate"
    prefix = "prod"
  }
}

resource "alicloud_vpc" "main" {
  vpc_name   = "shop-prod"
  cidr_block = "10.0.0.0/16"
}

resource "alicloud_instance" "web" {
  count              = 3
  instance_name      = "web-${count.index + 1}"
  instance_type      = "ecs.c7.xlarge"
  image_id           = "ubuntu_22_04_x64_20G_alibase"
  vswitch_id         = alicloud_vswitch.pub[0].id
  security_groups    = [alicloud_security_group.web.id]
}
```

```bash
terraform init       # 下载 provider,初始化
terraform plan       # 预览:会新增 3 个、修改 1 个、销毁 0 个
terraform apply      # 确认后执行
terraform destroy    # 销毁(危险,生产要加保护)
```

**`terraform plan` 是 Terraform 最重要的功能。** 它把"我要改基础设施"从"祈祷"变成了"先看一眼 diff"。**永远不要在没看 plan 的情况下 apply。**

::: warn Terraform 的两个致命点
1. **state 文件丢了 = 失去对资源的控制**。Terraform 靠 state 记录"哪些资源是我建的"。丢了它,它就会想"重新建一遍"。所以 state 必须放远端(OSS/S3)并开版本控制。
2. **state 里有明文密码**。数据库密码、密钥都在里面,存储桶权限必须锁死,别提交到 git。
:::

## 两者怎么分工

| | Ansible | Terraform |
|---|---|---|
| 管什么 | **机器里面**(软件、配置、文件) | **机器本身**(云资源、网络、DNS) |
| 方式 | 命令式 + 幂等 | 声明式 + 状态文件 |
| 典型场景 | 装 Nginx、发配置、批量执行 | 开 VPC、扩机器、配 SLB |
| 一句话 | 配置管理 | 资源编排 |

真实项目里通常是:**Terraform 造出机器 → Ansible 把机器配好 → CI/CD 把应用部署上去**。三层各管一段,边界清晰。

再往前走一步,就是 **GitOps**:连"部署"也用 git 触发——仓库里的 YAML 就是集群的最终状态,有个 agent(ArgoCD/Flux)盯着它,不一致就自动同步。**这时候,git 就是唯一的事实来源。**

::: tip 一句话记住
IaC 的核心不是"自动化",是**"可重建"**。当一台机器坏了,你能在 5 分钟内重新造出一模一样的一台,而不是花两天回忆"当初装了什么"。
:::

::: do 动手试试
用 Ansible 做一件真实的小事:把 3 台机器(可以是虚拟机)的时区、NTP、SSH 配置、常用软件一次性配好。要求:**第二次运行时,`--check` 显示"changed=0"**——这就证明你的 playbook 是幂等的。
:::
