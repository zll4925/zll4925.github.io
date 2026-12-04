# 第 25 章　合成数据:产能与毒性的拉锯

<!-- part: 第五部分 · 大模型 -->

真实数据快用完了。这个判断现在几乎是共识:高质量网页文本在 2026 年前后就要被各家爬完一遍,而人类标注的成本是线性的、无法扩展。

于是整个行业转向合成数据。但合成数据有个诡异的性质:**它能极大提升特定能力,也能在几轮迭代后把模型训废。** 这章讲清楚它在什么条件下有用,以及那个"模型崩溃"到底是怎么发生的。

## 25.1 三种合成数据,目标完全不同

先把概念分清,否则很容易把"用大模型造数据"当成一件事。

```text
① 指令合成(Self-Instruct 一类)
   目的:扩充指令微调数据
   做法:让强模型根据种子任务,自己生成新任务 + 答案
   现状:标配,几乎所有开源 instruct 模型都用

② 蒸馏数据(data distillation)
   目的:把大模型的能力转移到小模型
   做法:用强模型的输出当标签,训小模型
   风险:法律争议 + 能力上限被封印

③ 过程数据(process / reasoning data)
   目的:教模型"怎么想"而不是"答什么"
   做法:生成带完整推理链的样本(CoT)
   现状:o1/R1 之后成为主流,但极难做对
```

三者共同的底层逻辑:**强模型是一个"标签生成器",它的输出质量决定了合成数据的上限。**

## 25.2 Self-Instruct:最经典的指令合成

思路 6 步,简单到可以在 200 行内实现:

```text
① 准备 175 条人工种子指令(覆盖不同任务类型)
② 让模型根据种子"生成新指令"
③ 判断新指令是否与已有指令重复(rouge < 0.7)
④ 过滤:不是分类任务、不是过长、不是"让 AI 无法回答"
⑤ 让模型为指令生成输入(可选)和输出
⑥ 过滤输出:拒绝"抱歉我不能"这类无效回答
```

```python
import json, random
from rouge_score import rouge_scorer

PROMPT_GEN = """你是一个任务生成器。下面是已有的任务列表:

{existing}

请生成 8 条全新的、与上面完全不同类型的中文任务指令。
要求:
- 每条指令必须是一个完整的、人类会真实提出的请求
- 覆盖不同领域和任务类型
- 不要重复已有任务的句式
- 只输出 JSON 数组,每项一个字符串,不要解释
"""

def generate_instructions(client, existing, n_batches=50, batch=8):
    scorer = rouge_scorer.RougeScorer(["rougeL"], use_stemmer=False)
    new = []

    for _ in range(n_batches):
        seed = random.sample(existing, min(8, len(existing)))
        resp = client.chat(PROMPT_GEN.format(existing="\n".join(f"- {s}" for s in seed)))
        try:
            cands = json.loads(resp)
        except json.JSONDecodeError:
            continue

        for c in cands:
            # 关键:和"全部已有"比,不只是 seed
            if max((scorer.score(c, e)["rougeL"].fmeasure for e in existing), default=0) > 0.7:
                continue
            if len(c) < 8 or len(c) > 300:
                continue
            if c.startswith(("抱歉", "对不起", "我无法")):
                continue
            existing.append(c)
            new.append(c)

    return new
```

**这个 200 行的东西就是 Self-Instruct 的全部。** Alpaca 的 52K 数据就是这么造出来的,成本 500 美元。

::: tip
**一句话记住**:合成指令数据的质量,80% 取决于**去重**和**多样性**,20% 才是生成模型本身。**500 条高度多样的指令,胜过 5 万条换汤不换药的。**
:::

## 25.3 拒绝采样:从"能生成"到"生成对的"

指令合成的最大问题:**模型会生成错的答案,而且看不出来。** 拒绝采样(rejection sampling)解决这个。

```text
① 同一道题,让模型采样 N 次(N=8~64)
② 用一个验证器检查每个答案(答案对错 / 是否通过测试 / 奖励模型打分)
③ 只保留"通过验证"的样本用于训练

采样次数越多,能筛出的高质量样本越少,但质量越高。
```

```python
def rejection_sample(model, verifier, problems, n_samples=16, keep_top=1):
    """数学题场景:用答案匹配做验证"""
    good = []
    for p in problems:
        candidates = []
        for _ in range(n_samples):
            resp = model.generate(p["question"], temperature=0.8)
            ans = extract_final_answer(resp)
            if ans is None:
                continue
            candidates.append({
                "question": p["question"],
                "solution": resp,
                "answer": ans,
                "correct": normalize(ans) == normalize(p["gold"]),
            })

        correct = [c for c in candidates if c["correct"]]
        # 关键:只保留"通过率适中"的题
        # 全对 → 太简单,没有学习信号
        # 全错 → 模型学不会,纯噪声
        rate = len(correct) / n_samples
        if 0.1 < rate < 0.9:
            good.extend(correct[:keep_top])

    return good
```

**那个 `0.1 < rate < 0.9` 是全文最实用的一行。** 它实现的是**课程学习**的思想:

- 通过率 0/16 → 这题对模型太难,给正确答案它也学不会(可能连格式都错)
- 通过率 16/16 → 这题它已经会了,训了没收益
- 通过率 3/16 → 刚好在"能力边界上",学习信号最强

DeepSeek-R1 的冷启动数据、Llama-3 的数学数据,都用了这个思路。

::: warn
**拒绝采样的三个致命陷阱:**

1. **验证器比模型弱,就白干了。** 如果你用一个 7B 模型当验证器,去筛 70B 模型的输出,验证器会把对的判错、错的判对。**验证器必须至少和生成器同级别,或者用确定性验证(单测、答案匹配)。**

2. **`temperature` 太低,采样全一样。** 采样 16 次但 temperature=0.1,16 个答案几乎相同,拒绝采样退化成了"自证"。要 0.7~1.0。

3. **只保留正确答案,丢掉了"错误但推理有价值"的样本。** 有些错误推理链的中间步骤是对的,难错在最后一步算术。这类样本在 DPO(偏好学习)里极其宝贵——**正例和负例的差别越微妙,学习信号越强。**
:::

## 25.4 蒸馏:合法与不合法之间

用 GPT-4 的输出训自己的模型,是行业公开的秘密。但界线在哪里?

```text
灰色区:用 API 输出训练模型
  · OpenAI / Anthropic 的服务条款通常禁止"用输出训练竞争模型"
  · 但很难举证,而且很多公司用的是匿名流量
  · 商业上极普遍,法律上悬而未决

相对安全区:
  · 用自己的模型生成数据,训自己的模型(自蒸馏)
  · 用开源模型(Llama、Qwen)生成数据
  · 用强模型生成"任务"而不是"答案",答案自己算(比如数学题)
```

技术上,蒸馏有三种形态:

| 形态 | 传递什么 | 数据效率 | 效果上限 |
|---|---|---|---|
| **硬标签** | 只有最终答案 | 低 | 受限于答案质量 |
| **软标签** | 完整概率分布 | 高 | 更好,但需要 logits |
| **推理链** | 中间步骤 | 中 | 小模型能学到"过程" |

```python
def distill_loss(student_logits, teacher_logits, T=4.0):
    """经典 KD:软标签损失 + 硬标签损失"""
    soft = F.kl_div(
        F.log_softmax(student_logits / T, dim=-1),
        F.softmax(teacher_logits / T, dim=-1),
        reduction="batchmean") * (T ** 2)      # 乘 T² 补偿梯度缩放
    return soft
```

**`T` 是温度,`T²` 那个补偿项是必须的**:温度升高会让梯度变小 `T²` 倍,不补回来学习率就不匹配了。这个细节在论文里一句话带过,但漏写了训不动。

::: warn
**蒸馏小模型有个"能力封印"效应。**

小模型的容量装不下大模型的全部能力。如果你用大模型的数据训小模型,**小模型会学到大模型的"表达方式"但学不到"能力"**——结果是一个说话像 GPT-4、实际推理很弱的小模型。

更糟的情况叫 **capacity gap**:学生太小,可能还不如直接在真实数据上训。研究(Llama-3 论文)发现,**蒸馏数据要和真实数据混合**,比例大约 1:1 到 1:2,纯合成会掉点。
:::

## 25.5 模型崩溃:合成数据最危险的副作用

这是这一章最重要的部分。

**现象**:用模型 A 生成的数据训模型 B,B 再用生成的数据训 C,如此往复几轮,模型输出会退化——不是变差一点,是**分布坍缩**。

```text
第 0 代:输出分布覆盖真实分布,有各种罕见词、复杂句式
第 1 代:罕见词减少,句式开始趋同
第 2 代:明显的"模型味"——套话、"首先"/"其次"/"综上所述"
第 3 代:方差趋零,所有回答长得一样,甚至开始输出乱码
```

为什么?因为每一代都在**采样**。采样会系统性丢掉分布的尾部:

```text
真实分布:  ▁▃▅███▅▃▁      (有长尾)
第1代:     ▁▃▅███▅▃▁ 但尾部变薄
第2代:      ▁▃▅███▅▃▁  尾部几乎消失,中间隆起
第3代:          ███        坍缩成一个尖峰
```

**每一次"用生成数据训练",都是对分布做一次非线性压缩。** 误差不会自我纠正,只会累积。

```python
# 量化这个退化:看 token 分布的熵
def output_diversity(texts):
    from collections import Counter
    all_ngrams = []
    for t in texts:
        all_ngrams.extend(t[i:i+5] for i in range(len(t) - 4))
    c = Counter(all_ngrams)
    total = sum(c.values())
    probs = [v / total for v in c.values()]
    import math
    return -sum(p * math.log(p) for p in p if p > 0)   # 熵,越低越坍缩
```

### 三个可信的缓解措施

```text
① 保留真实数据锚点
   每轮训练必须混入足量真实数据(经验值 ≥ 30%)。
   真实数据是"分布的地锚",没有它一定会漂。

② 累积而不是替换
   N 轮迭代不是"用第 N-1 代数据训",
   而是"用真实数据 + 全部历史合成数据一起训"。
   这叫 data accumulation,能显著延缓退化。

③ 每轮都人工抽检分布指标
   监控:生成长度分布、罕见词比例、5-gram 熵、重复率。
   任何一项偏离基线 20% 以上,停手。
```

::: warn
**最反直觉的一点:用小模型生成数据训大模型,崩溃更快。**

直觉上"大模型容量大,能吸收更多",但实际上大模型的分布更尖,更容易被小模型的窄分布带偏。研究里的典型结论是:**用弱模型数据训强模型,结果常常不如不训。**

所以自举(self-improvement)的可靠前提是:**生成数据的模型,必须至少和数据消费者一样强。**
:::

## 25.5 过程数据:教"怎么想"比教"答什么"难十倍

o1 / R1 之后,"带推理链的数据"成了最贵的东西。但这里有个容易混淆的点:

**"把推理过程写出来"和"让模型真的在推理"是两件事。**

```text
做法 A:让人/模型把推理过程写出来 → 当成监督数据
  问题:模型学到的是"生成看起来像推理的文本"
       它没有真的在想,只是模仿推理的句式
  现象:链很长、有"首先/其次/因此",但结论是错的

做法 B:用可验证的奖励信号,让模型自己探索出推理
  做法:RL(PPO/GRPO),答案对给正奖励
  现象:链可能很乱,但结论正确率高
```

```python
# 做法 B 的极简示意(GRPO 思想):同一题采样多条,组内比较
def grpo_step(model, problem, n=8):
    outs = [model.generate(problem, temperature=1.0) for _ in range(n)]
    rewards = torch.tensor([check(ans) for ans in map(extract, outs)])  # 0/1

    # 组内归一化作为优势(不需要 value model,这是 GRPO 的核心简化)
    adv = (rewards - rewards.mean()) / (rewards.std() + 1e-8)

    loss = 0
    for out, a in zip(outs, adv):
        logp = model.logprob(problem, out)
        loss += -a * logp            # 高于平均就鼓励,低于就抑制
    return loss / n
```

**关键洞察:奖励只看最终答案对不对,不看过程。** 如果模型自己发明了一种奇怪的推理方式,只要答案对,就被鼓励。这反而让它能发现人类没想到的解法。

代价是**极度依赖"可验证的答案"**。数学、代码、逻辑题可以;写文案、做策划、答开放性问题上,这套完全不适用。

::: warn
**"过程数据"最危险的陷阱:把模型的幻觉包装成推理链。**

很多团队的做法是:用 GPT-4 生成 10 万条"解题过程",直接监督微调。结果模型学会了"输出一长串推理",但**中间步骤有 30% 是编的**,而且它学会了"即使推理错了,结论也要给一个"。

正确做法:**每一条推理链都必须验证终点**。答案对 → 保留(过程可能不完美但方向对);答案错 → 丢弃或作为负例。不做终点验证的推理链数据,基本是负资产。
:::

## 25.6 具体怎么做:一个可用的指令数据合成流水线

把上面这些拼成一个能跑的东西:

```python
import json, hashlib
from dataclasses import dataclass, asdict

@dataclass
class SynthSample:
    messages: list
    source: str = "synthetic"
    generator: str = ""
    method: str = ""
    verified: bool = False
    hash: str = ""

def build_pipeline(client, seeds, target=50000):
    seen_hash = set()
    out = []

    # ① 出题:用多样化 seed 轮转,避免同质化
    for i in range(0, target, 100):
        batch_seeds = seeds[i % len(seeds): i % len(seeds) + 8]
        if len(batch_seeds) < 8:
            batch_seeds = seeds[:8]
        tasks = gen_tasks(client, batch_seeds, n=100)

        for t in tasks:
            # ② 近重复过滤:精确 hash + 前缀 hash 双保险
            h = hashlib.md5(t["question"].strip().encode()).hexdigest()
            if h in seen_hash or h[:8] in seen_hash:
                continue
            seen_hash.add(h)
            seen_hash.add(h[:8])

            # ③ 分类:哪些能程序验证,哪些只能靠模型
            kind = classify_verifiable(t["question"])

            if kind == "code":
                ans, ok = run_unit_tests(t)          # 确定性验证
            elif kind == "math":
                ans, ok = solve_and_check(t)         # 程序算答案
            else:
                ans, ok = client.answer(t), False    # 只能信模型,标未验证

            if ans is None:
                continue

            out.append(SynthSample(
                messages=[{"role": "user", "content": t["question"]},
                          {"role": "assistant", "content": ans}],
                generator=client.name,
                method=f"self_instruct+{kind}",
                verified=ok,
            ))

    return out
```

产出的 `verified` 字段极其重要:

```text
verified=True   的样本 → 可以直接用,甚至可以用来做 RL 的正例
verified=False  的样本 → 只能和真实数据混合使用,比例不超过 20%
```

## 25.7 质量与产能的取舍:一张决策表

| 场景 | 该用什么 | 为什么 |
|---|---|---|
| 扩充分类能力 | 规则 + 模板合成 | 分类任务边界清晰,模板就够 |
| 数学/代码能力 | 拒绝采样 + 程序验证 | 可验证,能做到接近 100% 正确 |
| 多轮对话/角色扮演 | 强模型生成 + 人工抽检 | 无法验证,只能靠人看 |
| 领域知识注入 | **不要合成**,用 RAG | 合成会引入幻觉,而且无法发现 |
| 格式/模板遵循 | 程序生成 | 格式是确定的,不如直接程序拼 |
| 长文本写作 | 人机协作,少量 | 完全合成会崩,大量人工成本高 |

**最重要的一条:领域事实性知识永远不要用合成数据教。** 模型编出来的"专业知识"看起来极其可信,但错的地方你不知道,训进去就固化了。这类需求应该走 RAG(第 28 章),让知识留在外部检索里。

## 25.8 高质量合成数据的四条实操建议

如果只记四件事,记这四条:

**① 让模型生成"可验证"的东西**

```text
能验证的:代码(跑单测)、数学(答案匹配)、
         结构化输出(JSON schema)、SQL(执行)
不能验证的:创意写作、观点表达、开放式分析

→ 前者可以放心大规模合成,后者必须人工。

分工:可验证任务用合成数据做到极致,
      不可验证任务保持人工标注,别碰合成。
```

**② 用"任务生成"代替"答案生成"**

```python
# ✗ 让模型既出题又答题 → 答案错就全错,无法发现
# ✓ 让模型出题,答案用确定性程序算

prompt = "生成一道三位数乘法的应用题,输出 JSON: {question, a, b}"
task = model.generate(prompt)
task["answer"] = task["a"] * task["b"]     # 自己算,保证正确
```

**这一招能把数学题合成的正确率从 85% 提到 100%**,而且成本更低(不用生成推理链)。

**③ 多样性优先于数量**

```text
1000 条真正多样的指令 > 100 万条"请解释一下X"的变体

测多样性的最简办法:
  把指令 embedding 后做 KMeans,看各簇的大小分布。
  如果最大的簇占 40% 以上,说明多样性不够。
```

**④ 合成数据必须打标**

```python
sample = {
    "messages": [...],
    "source": "synthetic",              # ← 必须标
    "generator": "Qwen2.5-72B",
    "method": "self_instruct_v2",
    "date": "2026-11-20",
    "verified": True,                    # 是否经过验证器
}
```

**不标记来源的合成数据,会在半年后变成一个无法排查的黑洞。** 你只会知道"模型变差了",但查不出是哪批数据造成的。

## 25.7 本章小结

```text
1. 三种合成数据目标不同:指令扩充、能力蒸馏、过程学习。
   别混为一谈。

2. Self-Instruct 的全部就是"生成 + 去重 + 过滤"。
   去重和多样性决定质量,不取决于生成模型多强。

3. 拒绝采样的价值在于保留"通过率适中"的样本。
   全对和全错都没有学习信号。

4. 蒸馏要混真实数据(1:1 到 1:2)。纯合成训小模型,
   会造出"说话像 GPT-4、能力很弱"的怪胎。

5. 模型崩溃是真的,根源是采样丢尾部。
   解法:真实数据锚点 ≥30% + 累积而非替换 + 监控分布指标。

6. 生成数据的模型不能比消费数据的模型弱,否则训了不如不训。

7. 优先合成"可验证"的内容。任务让模型出,答案用程序算。
```

下一章讲模型的"瘦身":训练好的大模型怎么塞进更小的显存、更慢的硬件里跑起来,同时不掉太多点。蒸馏只是其中一种手段。
