#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验一：页分裂模拟 —— 自增主键 vs 随机主键 vs UUID

对应第 3 章。这个实验推翻了一个常见说法。

常见说法是"随机主键导致更多页分裂"。实测下来：
**分裂次数几乎一样**（每个页装满都要分一次），
差别在**每次分裂移动多少行**——顺序插入移动 0 行，随机插入移动半页。

真正被放大的是"写入放大"和"磁盘占用"，不是"分裂次数"。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _common import (PAGE_SIZE, BPlusTree, auto_inc_keys, bad, fanout,  # noqa: E402
                     human_bytes, kv, ok, ordered_uuid_keys, random_keys,
                     rows_per_page, rule, table, tree_height)

N = 100_000
ROW_BASE = 100          # 除主键外的行内容（user_id/status/amount/created_at...）
N_SECONDARY = 3         # 假设表上有 3 个二级索引
IDX_COL = 12            # 每个二级索引的索引列平均字节数


def run_case(name: str, keys, key_size: int) -> dict:
    cap = rows_per_page(ROW_BASE + key_size)
    t = BPlusTree(leaf_cap=cap, key_size=key_size)
    for k in keys:
        t.insert(k)
    s = t.stats()

    # 二级索引：叶子存「索引列 + 主键」
    idx_entry = IDX_COL + key_size
    idx_rows_per_page = rows_per_page(idx_entry)
    idx_pages = int(N / (idx_rows_per_page * 0.9)) * N_SECONDARY

    s.update({
        "name": name, "key_size": key_size, "cap": cap,
        "clustered_bytes": s["total_pages"] * PAGE_SIZE,
        "index_pages": idx_pages,
        "index_bytes": idx_pages * PAGE_SIZE,
        "bytes": s["total_pages"] * PAGE_SIZE + idx_pages * PAGE_SIZE,
        "moved_per_insert": s["moves"] / N,
    })
    return s


def main() -> int:
    rule("实验一：页分裂模拟（10 万行，行内容 100 字节，3 个二级索引）")
    print(f"  页 {PAGE_SIZE // 1024}KB，每页行数 = (16KB − 200B) / (行内容 + 主键)")
    print("  分裂策略：尾部追加时左页保持满；中间插入时 50/50 分裂\n")

    cases = [
        run_case("自增 BIGINT", auto_inc_keys(N), 8),
        run_case("有序 UUIDv7", ordered_uuid_keys(N), 16),
        run_case("随机 BIGINT", random_keys(N), 8),
        run_case("随机 UUID", random_keys(N, seed=7), 36),
    ]

    rule("① 聚簇索引（主表）")
    table(
        ["主键类型", "键长", "每页行数", "叶子页", "填充率", "分裂次数", "移动行数", "树高"],
        [[c["name"], f'{c["key_size"]}B', c["cap"], f'{c["leaf_pages"]:,}',
          f'{c["fill"] * 100:.1f}%', f'{c["splits"]:,}', f'{c["moves"]:,}',
          c["height"]] for c in cases],
        aligns=["l", "r", "r", "r", "r", "r", "r", "r"],
    )

    base = cases[0]
    print()
    kv("自增填充率", f'{base["fill"] * 100:.1f}%', "尾部追加，左页不腾空间")
    kv("随机填充率", f'{cases[2]["fill"] * 100:.1f}%', "理论值 ln2 ≈ 69.3%")
    kv("分裂次数比（随机/自增）",
       f'{cases[2]["splits"] / base["splits"]:.2f}×',
       "几乎相同 —— 每个页装满都要分一次")

    rule("② 真正的差别：写入放大")
    table(
        ["主键类型", "每次插入移动的行", "写放大倍数", "说明"],
        [[c["name"], f'{c["moved_per_insert"]:.3f}',
          f'{c["moved_per_insert"] / max(1e-9, base["moved_per_insert"]):.0f}×'
          if base["moved_per_insert"] > 0 else "∞",
          "追加到末尾，不移动" if c["moved_per_insert"] == 0
          else "分裂时移动半页"] for c in cases],
        aligns=["l", "r", "r", "l"],
    )
    print("\n  自增主键移动 0 行 —— 它的分裂是「开新页」，不是「搬家」。")
    print("  随机主键每次插入平均要搬半页，这才是随机主键慢的根本原因。")

    rule("③ 磁盘占用（含二级索引）")
    table(
        ["主键类型", "聚簇索引", "3 个二级索引", "合计", "相对自增"],
        [[c["name"], human_bytes(c["clustered_bytes"]),
          human_bytes(c["index_bytes"]), human_bytes(c["bytes"]),
          f'{c["bytes"] / base["bytes"]:.2f}×'] for c in cases],
        aligns=["l", "r", "r", "r", "r"],
    )
    print("\n  二级索引的叶子节点存「索引列 + 主键」，所以主键长度会乘以索引个数。")
    print(f"  UUID 比 BIGINT 多 28 字节 × {N_SECONDARY} 个索引 = "
          f"{human_bytes(28 * N_SECONDARY * N)} 的额外开销。")

    rule("④ 树高：为什么大表也只有 3~4 层")
    for c in cases:
        kv(f'{c["name"]} 扇出', f'{fanout(c["key_size"]):,}')
    print("\n  1 亿行时的树高：")
    rows = []
    for c in cases:
        leaves = int(100_000_000 / c["cap"] / max(0.5, c["fill"]))
        rows.append([c["name"], f'{leaves:,}', tree_height(leaves, fanout(c["key_size"])),
                     f'{fanout(c["key_size"]):,}'])
    table(["主键类型", "叶子页数", "树高", "扇出"], rows, aligns=["l", "r", "r", "r"])

    rule("⑤ 结论")
    print("  · 「随机主键导致更多页分裂」这个说法不准确。分裂次数几乎一样，")
    print("    因为每个页装满都要分一次。真正的差别是分裂时移动多少行。")
    print("  · 自增主键的分裂是「开新页」，代价 O(1)；随机主键的分裂是「搬半页」，")
    print("    代价 O(页容量)，这就是写入放大的来源。")
    print("  · 填充率 100% vs 69% 直接变成磁盘占用差 1.4 倍。")
    print("  · 主键长度会被每个二级索引复制一份，UUID 的 36 字节是隐藏成本。")
    print("  · 树高在所有情况下都是 3~4 层 —— 扇出足够大，树高对数据量不敏感。")

    rule("验收")
    checks = [
        ("自增填充率 > 95%", base["fill"] > 0.95),
        ("随机填充率落在 65%~72%", 0.65 < cases[2]["fill"] < 0.72),
        ("自增主键分裂时移动 0 行", base["moves"] == 0),
        ("随机主键每次插入移动 > 0.4 页",
         cases[2]["moved_per_insert"] > 0.4),
        ("随机 BIGINT 磁盘 > 自增的 1.25 倍",
         cases[2]["bytes"] > base["bytes"] * 1.25),
        ("UUID 磁盘 > 自增的 1.6 倍", cases[3]["bytes"] > base["bytes"] * 1.6),
        ("所有树高 ≤ 4", all(c["height"] <= 4 for c in cases)),
    ]
    passed = sum(1 for _, cond in checks if cond)
    for desc, cond in checks:
        (ok if cond else bad)(desc)
    print(f"\n  {passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
