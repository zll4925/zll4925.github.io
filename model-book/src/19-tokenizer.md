# 第 19 章　分词:被低估的关键环节

<!-- part: 第五部分 · 大模型 -->

分词器(Tokenizer)是模型里唯一"不参与训练"的部分,但它决定了模型能看到什么。很多奇怪的现象——数不对数、不会拼写、中文比英文贵——根源都在分词。

## 19.1 三种分词方案

| 方案 | 做法 | 词表 | 问题 |
|---|---|---|---|
| **字符级** | 每个字符一个 token | 几千 | 序列太长 |
| **词级** | 每个词一个 token | 几十万 | 未登录词无法处理 |
| **子词级** | 高频词整体,低频词拆片段 | 3 万～15 万 | **主流方案** |

子词分词的核心思想:**用有限的词表覆盖无限的词。** 常见词整体保留(高效),罕见词拆成片段(不死)。

三种主流算法:

**① BPE(Byte Pair Encoding)**

从字符开始,反复合并出现频率最高的相邻对。

```text
初始:  l o w e r
统计:  (e,r) 出现最多 → 合并成 er
       l o w er
继续:  (l,o) → lo,(lo,w) → low
结果:  low er
```

GPT 系列、LLaMA 都用 BPE 的变体。

**② WordPiece**

和 BPE 类似,但合并标准是"似然提升最大"而不是频率最高。BERT 用它。

**③ SentencePiece / Unigram**

把分词当成一个概率模型,选"总概率最高"的切分。不依赖空格,对中文、日文友好。T5、ALBERT 用它。

**关键区别:是否按字节(byte)处理。**

```text
字符级 BPE:词表里是字符,遇到没见过的字符 → [UNK](信息丢失)
字节级 BPE:词表里是字节(0-255),任何字符都能表示 → 永不 OOV
```

**现代大模型全部用字节级 BPE**,因为它能处理任意 Unicode、任意 emoji、任意二进制数据,永远不会出现 `[UNK]`。

## 19.2 中文为什么"更贵"

这是个非常实际的问题。同一个意思,中文和英文的 token 数差多少?

```python
from transformers import AutoTokenizer

tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-7B")
for s in ["今天天气不错", "The weather is nice today",
          "人工智能", "artificial intelligence"]:
    print(f"{len(tok(s).input_ids):3d}  {s}")
```

典型结果:

| 文本 | token 数 |
|---|---|
| 今天天气不错 | 4 |
| The weather is nice today | 6 |
| 人工智能 | 2 |
| artificial intelligence | 3 |

**中文平均 1 字 ≈ 1～1.5 token,英文 1 词 ≈ 1.3 token。** 而中文一个词通常 2 个字,所以同样的信息量,中文的 token 数常常更多。

原因很直接:**主流词表的训练语料以英文为主**,中文的高频词覆盖不足,很多词被拆成单字甚至字节。

```text
"机器学习" → ['机器', '学习']        2 token,还行
"梯度下降" → ['梯', '度', '下', '降']  4 token,被拆碎了
"卷积神经网络" → ['卷', '积', '神经', '网络']  4 token
```

**这对工程的实际影响:**

- **成本**:同样的内容,中文可能贵 1.5～2 倍;
- **上下文**:128K 上下文的模型,中文实际只能放 8 万字左右;
- **效果**:拆碎之后,模型对专业术语的"整体感"变弱。

**好消息是**:新一代中文优化模型(如 Qwen 系列)词表 15 万+,中文压缩率明显改善,常用词基本整体成 token。选模型时,如果主要处理中文,优先选中文语料占比高的。

::: warn
**别用 token 数估算字数。** 做成本预算时,必须用实际的分词器跑一遍真实数据。凭"1 个字 = 1 token"估算,在专业领域可能差 2 倍,预算直接爆掉。
:::

## 19.3 特殊 token:模型的"控制字符"

除了普通文本,词表里还有一批特殊 token,它们承担控制功能:

| Token | 作用 | 用在哪 |
|---|---|---|
| `<s>` / `</s>` | 序列开始/结束 | LLaMA |
| `<pad>` | 填充到等长 | 批处理 |
| `<unk>` | 未知词 | 字符级模型 |
| `<\|im_start\|>` | 对话轮次开始 | Qwen、ChatML |
| `<\|im_end\|>` | 对话轮次结束 | 同上 |
| `<\|endoftext\|>` | 文档分隔 | GPT |
| `<\|user\|>` / `<\|assistant\|>` | 角色标记 | 多种 |

**对话模板(Chat Template)就是这些特殊 token 的排列规则。** 同一个模型,模板用错会导致效果大幅下降:

```python
# Qwen 的 ChatML 格式
messages = [
    {"role": "system", "content": "你是一个运维专家"},
    {"role": "user", "content": "磁盘满了怎么办"},
]

text = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
print(text)
```

输出类似:

```text
<|im_start|>system
你是一个运维专家<|im_end|>
<|im_start|>user
磁盘满了怎么办<|im_end|>
<|im_start|>assistant
```

**注意最后的 `<|im_start|>assistant`**:这是"轮到你了"的信号。少了它,模型不知道自己该说话,可能继续生成用户的话。

::: warn
**微调时最常见的错误:训练和推理用了不同的模板。**

训练时用 `apply_chat_template`,推理时手写 prompt,格式不一致 → 模型效果暴跌,但你不知道原因。**永远用同一个函数生成 prompt,训练和推理共用。**
:::

## 19.4 词表大小:一个被忽视的权衡

| 词表大小 | 优点 | 缺点 |
|---|---|---|
| 3 万(LLaMA-2) | 嵌入层小,训练快 | 中文压缩率差 |
| 12.8 万(LLaMA-3) | 多语言好,序列短 | 嵌入层大,输出层计算贵 |
| 15 万+(Qwen) | 中文优秀 | 同上 |

**权衡在于:**

```text
词表大 → 同样文本的 token 数少 → 序列短 → 注意力计算省
       → 但输出层是 (d_model × vocab),计算和显存都增加
```

输出层的计算量是 `B × T × d_model × vocab`。词表从 3 万涨到 15 万,这一层慢 5 倍。所以在**短序列**场景,大词表反而更慢;在**长序列**场景,大词表因为序列短而更快。

**这就是为什么不同模型选择不同词表——它是根据目标场景调过的。**

## 19.5 分词导致的四个"模型怪癖"

理解了分词,很多看似"模型很笨"的现象就有解释了:

**① 数不清字数**

```text
问:strawberry 里有几个 r?
模型:2 个(错,是 3 个)
```

因为 "strawberry" 在词表里是 1 个 token(`straw` + `berry` 或整体),模型看到的是一个符号,不是 10 个字母。它没有"字符"这个概念。

**② 不会拼写、不会做字符级操作**

同理,"把 hello 倒过来"这种任务,对模型来说是在操作一个不可见的内部表示,而不是字符序列。

**③ 数字比较出错**

```text
问:9.11 和 9.9 哪个大?
模型:9.11(错)
```

因为 "9.11" 可能被切成 `9`, `.`, `11` 三个 token,模型看到的是离散符号,不是连续的数值。这也是为什么让模型做数学题要用思维链,逼它把推理过程写出来。

**④ 中文成语、专有名词被拆碎**

"魑魅魍魉"这种生僻词会被拆成多个字节 token,模型很难学到它的整体含义。

**缓解手段:**

| 问题 | 手段 |
|---|---|
| 数数/字符操作 | 让它先拆成字符列表,或用代码工具 |
| 数学计算 | 思维链、代码解释器 |
| 生僻词 | 微调时补充该领域语料 |

## 19.6 自己训练一个分词器

如果你要在特定领域(比如医学、法律)训练模型,可能需要自己的分词器,让领域术语整体成 token。

```python
from tokenizers import Tokenizer, models, trainers, pre_tokenizers, decoders

tok = Tokenizer(models.BPE(unk_token="<unk>"))
tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
tok.decoder = decoders.ByteLevel()

trainer = trainers.BpeTrainer(
    vocab_size=32000,
    special_tokens=["<pad>", "<s>", "</s>", "<unk>"],
    min_frequency=2,
    show_progress=True,
)

tok.train(files=["corpus/*.txt"], trainer=trainer)
tok.save("my-tokenizer.json")
```

**关键参数 `vocab_size` 怎么定?**

- 单语言、通用:3 万～5 万;
- 多语言:10 万～15 万;
- 领域专用(术语多):5 万～8 万,但要用领域语料训练。

**验证分词器质量的方法:算压缩率。**

```python
def compression_ratio(tok, texts):
    total_chars = sum(len(t) for t in texts)
    total_tokens = sum(len(tok.encode(t).ids) for t in texts)
    return total_chars / total_tokens

# 中文通用语料:1.2～1.6 算正常
# 领域语料:如果只有 0.8,说明术语被拆碎了
```

**压缩率低于 1.0 意味着"一个汉字变成一个以上的 token"**,这是明显的效率损失。

::: tip
**一句话记住**:分词器是模型的"眼睛",**它看不到字符,只看到 token**。所有"模型很笨"的怪现象,先问一句"它看到的到底是什么"。
:::

::: do
**用同一个模型测三件事。**

1. 拿 1000 字中文和对应的英文翻译,分别算 token 数,得出中英比;
2. 找 20 个你所在领域的专业术语,看它们被切成几个 token,列出被拆碎的;
3. 用 `apply_chat_template` 生成一次完整 prompt,打印出来,确认格式符合预期。

第 2 步的结果通常会让你意外——很多你以为"很常见"的术语,模型其实是拆开看的。这就是它在专业领域"不够专业"的一个技术原因。
:::
