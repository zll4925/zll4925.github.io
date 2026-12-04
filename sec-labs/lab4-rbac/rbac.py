#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验四：RBAC 求值与提权链。

把第 16 章的「三个维度都匹配才通过」和「并集不是拒绝优先」
实现成一个可运行的求值器，再画一张提权图找路径。

对应第 16 章。
"""
from __future__ import annotations

import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _common import rule, table, ok, bad, warn  # noqa: E402


# ---------------------------------------------------------------- 数据模型
@dataclass
class Rule:
    api_groups: list[str]
    resources: list[str]
    verbs: list[str]
    resource_names: list[str] | None = None

    def matches(self, group: str, resource: str, verb: str, name: str = "") -> bool:
        if not _hit(self.api_groups, group):
            return False
        if not _hit(self.resources, resource):
            return False
        if not _hit(self.verbs, verb):
            return False
        if self.resource_names is not None and name not in self.resource_names:
            return False
        return True


def _hit(patterns: list[str], value: str) -> bool:
    return "*" in patterns or value in patterns


@dataclass
class Role:
    name: str
    namespace: str | None          # None 表示 ClusterRole
    rules: list[Rule] = field(default_factory=list)


@dataclass
class Binding:
    name: str
    role_name: str
    subjects: list[tuple[str, str, str]]   # (kind, namespace, name)
    namespace: str | None                   # None 表示 ClusterRoleBinding


# ---------------------------------------------------------------- 求值器
class Authorizer:
    def __init__(self, roles: list[Role], bindings: list[Binding]):
        self.roles = {r.name: r for r in roles}
        self.bindings = bindings

    def _bound_roles(self, subject: tuple[str, str, str], namespace: str) -> list[Role]:
        """收集这个主体在指定命名空间里能用的所有 Role。

        - RoleBinding 只在该命名空间生效，且能引用 Role 或 ClusterRole
        - ClusterRoleBinding 全集群生效，只能引用 ClusterRole
        """
        kind, ns, name = subject
        out = []
        for b in self.bindings:
            if (kind, ns, name) not in b.subjects:
                continue
            role = self.roles.get(b.role_name)
            if role is None:
                continue
            if b.namespace is None:
                # ClusterRoleBinding：角色必须是 ClusterRole
                if role.namespace is None:
                    out.append(role)
            else:
                # RoleBinding：只在本命名空间生效
                if b.namespace != namespace:
                    continue
                out.append(role)
        return out

    def can(self, subject, verb: str, resource: str,
            namespace: str = "default", group: str = "", name: str = "") -> bool:
        for role in self._bound_roles(subject, namespace):
            for r in role.rules:
                if r.matches(group, resource, verb, name):
                    return True
        return False

    def explain(self, subject, verb, resource, namespace="default", group=""):
        """返回所有命中的规则，用来看「为什么能」。"""
        hits = []
        for role in self._bound_roles(subject, namespace):
            for r in role.rules:
                if r.matches(group, resource, verb):
                    hits.append(role.name)
        return hits


# ---------------------------------------------------------------- 集群配置
def build_cluster():
    roles = [
        # 普通业务 SA：只能读自己命名空间的 configmap
        Role("app-reader", "prod", [
            Rule([""], ["configmaps"], ["get", "list"]),
        ]),
        # 监控 SA：读 pods 和 metrics
        Role("monitor", "prod", [
            Rule([""], ["pods", "pods/log"], ["get", "list", "watch"]),
            Rule(["metrics.k8s.io"], ["pods"], ["get", "list"]),
        ]),
        # CI 的 SA：能创建 Pod（这是最危险的一条）
        Role("ci-runner", "prod", [
            Rule([""], ["pods"], ["create", "delete", "get", "list"]),
            Rule([""], ["pods/exec"], ["create"]),
        ]),
        # 一个「看起来很无害」的角色：能读 secret 的一个
        Role("config-reader", "prod", [
            Rule([""], ["secrets"], ["get"], resource_names=["app-config"]),
        ]),
        # 集群管理员
        Role("cluster-admin", None, [
            Rule(["*"], ["*"], ["*"]),
        ]),
        # 节点运维：能 patch nodes
        Role("node-ops", None, [
            Rule([""], ["nodes"], ["get", "list", "patch", "update"]),
        ]),
    ]

    bindings = [
        Binding("app-reader-b", "app-reader",
                [("ServiceAccount", "prod", "api")], "prod"),
        Binding("monitor-b", "monitor",
                [("ServiceAccount", "prod", "prometheus")], "prod"),
        Binding("ci-b", "ci-runner",
                [("ServiceAccount", "prod", "ci")], "prod"),
        Binding("config-b", "config-reader",
                [("ServiceAccount", "prod", "worker")], "prod"),
        # 注意：没有把 cluster-admin 绑给任何人
        Binding("node-ops-b", "node-ops",
                [("ServiceAccount", "kube-system", "node-agent")], None),
    ]
    return Authorizer(roles, bindings)


# ---------------------------------------------------------------- 提权图
# 节点：能力；边：从 A 能到 B
ESCALATION = {
    "verb:pods/create": ["cap:run-any-image"],
    "cap:run-any-image": ["cap:hostpath-mount"],
    "cap:hostpath-mount": ["cap:node-root"],
    "cap:node-root": ["cap:kubelet-creds"],
    "cap:kubelet-creds": ["role:cluster-admin"],
    "verb:pods/exec": ["cap:exec-in-pod"],
    "cap:exec-in-pod": ["cap:steal-sa-token"],
    "cap:steal-sa-token": ["cap:node-root"],
    "verb:secrets/get": ["cap:read-secret"],
    "cap:read-secret": ["cap:steal-sa-token"],
    "verb:nodes/patch": ["cap:schedule-anywhere"],
    "cap:schedule-anywhere": ["cap:node-root"],
}


def find_path(graph: dict, start: str, target: str):
    q = deque([start])
    prev = {start: None}
    while q:
        n = q.popleft()
        if n == target:
            path = []
            while n is not None:
                path.append(n)
                n = prev[n]
            return path[::-1]
        for m in graph.get(n, []):
            if m not in prev:
                prev[m] = n
                q.append(m)
    return None


def main():
    rule("RBAC 求值：谁能做什么，以及怎么连到 cluster-admin")
    az = build_cluster()

    # ---------- 行为矩阵 ----------
    rule("一、四个 ServiceAccount 的实际权限")

    subjects = [
        ("api",        ("ServiceAccount", "prod", "api")),
        ("prometheus", ("ServiceAccount", "prod", "prometheus")),
        ("ci",         ("ServiceAccount", "prod", "ci")),
        ("worker",     ("ServiceAccount", "prod", "worker")),
    ]
    # 最后一列测的是「读名为 app-config 的 secret」，用来体现 resourceNames 的限制
    checks = [
        ("读 cm", "get", "configmaps", "", ""),
        ("读 pods", "list", "pods", "", ""),
        ("建 pod", "create", "pods", "", ""),
        ("exec", "create", "pods/exec", "", ""),
        ("读任意 secret", "get", "secrets", "", ""),
        ("读 app-config", "get", "secrets", "", "app-config"),
        ("删 pod", "delete", "pods", "", ""),
    ]

    rows = []
    for name, subj in subjects:
        row = [name]
        for _, verb, res, grp, nm in checks:
            row.append("✓" if az.can(subj, verb, res, "prod", grp, nm) else "·")
        rows.append(row)

    table(["SA"] + [c[0] for c in checks], rows,
          aligns=["l"] + ["l"] * len(checks))
    print("\n  worker 能读 secret，但只有 app-config 这一个——这就是 resourceNames 的作用。")

    # ---------- 为什么能 ----------
    rule("二、「为什么能」：命中的规则")

    ci = ("ServiceAccount", "prod", "ci")
    for verb, res in [("create", "pods"), ("create", "pods/exec")]:
        hits = az.explain(ci, verb, res, "prod")
        print(f"  ci 能 {verb} {res} → 命中角色 {hits}")

    # 跨命名空间：RoleBinding 不生效
    print()
    print(f"  ci 在 default 命名空间能 create pods 吗？ "
          f"{az.can(ci, 'create', 'pods', 'default')}")
    print(f"  → RoleBinding 只在 prod 生效，换个命名空间就没了")

    # ---------- 提权路径 ----------
    rule("三、从「能建 Pod」到「集群管理员」")

    paths = {
        "ci（能 create pods）": "verb:pods/create",
        "prometheus（能 exec）": "verb:pods/exec",
        "worker（能读 secret）": "verb:secrets/get",
    }
    found_any = False
    for label, start in paths.items():
        p = find_path(ESCALATION, start, "role:cluster-admin")
        if p:
            found_any = True
            print(f"\n  {label}")
            print("    " + " → ".join(p))

    # ---------- 断言 ----------
    rule("四、验收")

    results = []
    results.append(("api 只能读 configmap",
                    az.can(subjects[0][1], "get", "configmaps", "prod")
                    and not az.can(subjects[0][1], "create", "pods", "prod")))
    results.append(("prometheus 能读 pods 不能建",
                    az.can(subjects[1][1], "list", "pods", "prod")
                    and not az.can(subjects[1][1], "create", "pods", "prod")))
    results.append(("ci 能建 pod 和 exec",
                    az.can(ci, "create", "pods", "prod")
                    and az.can(ci, "create", "pods/exec", "prod")))
    results.append(("worker 只能读指定的那一个 secret",
                    az.can(subjects[3][1], "get", "secrets", "prod", name="app-config")
                    and not az.can(subjects[3][1], "get", "secrets", "prod", name="db-password")))
    results.append(("RoleBinding 不跨命名空间",
                    not az.can(ci, "create", "pods", "default")))
    results.append(("没人被绑到 cluster-admin",
                    not any(az.can(s, "*", "*", "prod") for _, s in subjects)))
    results.append(("提权路径存在",
                    found_any))

    passed = 0
    for name, good in results:
        if good:
            ok(name); passed += 1
        else:
            bad(name)

    # ---------- 结论 ----------
    rule("三个结论")
    print("  · 每个 SA 的权限单独看都合理：CI 要建 Pod 跑构建，监控要 exec 抓数据。")
    print("    但把它们连起来，每一条都是通往 node root 的路。")
    print("  · resourceNames 是最被低估的字段。worker 能读 secret，")
    print("    但只限于 app-config 这一个，读不到 db-password。")
    print("  · RoleBinding 的作用域是命名空间。跨命名空间访问不会「部分生效」，")
    print("    而是完全失效——这既是限制，也是隔离的依据。")
    print()
    warn("K8s RBAC 没有 deny。想「除了 secret 之外都能读」是做不到的，"
         "只能列白名单。")
    print(f"\n  {passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
