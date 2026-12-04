# 第 24 章　多模态:文本之外的世界

<!-- part: 第五部分 · 大模型 -->

前面所有章节都只处理一种数据:文本。这一章开始处理图像、音频、视频。

多模态的核心问题只有一个:**怎么让"一张猫的照片"和"猫"这个词,在同一个空间里靠近?** 解决了这个问题,文本模型的一切能力(检索、问答、推理)就能直接作用于图像。

这一章讲三条主线:对比学习怎么把两个模态对齐、ViT 为什么能取代 CNN、以及扩散模型怎么从噪声里"雕"出图像。

## 24.1 为什么不能简单地把图也 tokenize 完事

最直白的想法:把图片切成 patch,当 token 喂给 Transformer,和文本拼在一起训练。这正是 VLM(Vision Language Model)的做法,但**它解决不了"对齐"问题**。

```text
做法 A:直接拼(早期做法)
  [IMG_patch_1 ... IMG_patch_576][文本 token...]
  → 需要海量图文对才能学到"这些 patch 对应那些词"
  → 而且模型内部没有独立的"视觉语义",只是把图像当成了另一种文本

做法 B:先对齐,再接(现代主流)
  图像 → 视觉编码器 → 视觉 embedding(在独立的对比学习空间里训好)
  文本 → 文本编码器 → 文本 embedding(同一个空间)
  两个 embedding 可以直接算相似度
  → 这就是 CLIP
```

CLIP 的革命性在于:**它让"零样本分类"成为可能**。给它一张从没见过的图片,你把候选类别的名字写成句子("a photo of a dog" / "a photo of a cat"),算图文相似度,谁高就是谁。不需要任何训练数据。

## 24.2 CLIP:对比学习,一种"自己造标签"的监督

CLIP 的训练目标只有一个:**一个 batch 里,配对的图文相似度要高,不配对的都要低。**

```text
一个 batch(比如 32768 对):

        T1    T2    T3    T4  ← 文本 embedding
  I1  [ 1.0   0.1   0.1   0.1]   对角线是正样本
  I2  [ 0.1   1.0   0.1   0.1]   其他全是负样本
  I3  [ 0.1   0.1   1.0   0.2]
  I4  [ 0.1   0.1   0.2   1.0]

  loss = 交叉熵(每行 softmax) + 交叉熵(每列 softmax),取平均
       = 图像找文本 + 文本找图像,双向对称
```

关键洞察:**负样本不用人工标注,同一个 batch 里其他样本的文本天然就是负样本。** 这叫 **in-batch negatives**,是自监督的一种形式。

```python
import torch
import torch.nn.functional as F

def clip_loss(img_emb, txt_emb, temperature=0.07):
    """img_emb, txt_emb 都是 (B, D),已做 L2 归一化"""
    logits = img_emb @ txt_emb.T / temperature       # (B, B)
    labels = torch.arange(len(img_emb), device=img_emb.device)

    loss_i2t = F.cross_entropy(logits, labels)         # 图找文
    loss_t2i = F.cross_entropy(logits.T, labels)       # 文找图
    return (loss_i2t + loss_t2i) / 2
```

就这 8 行。CLIP 的全部创新在**数据规模**(4 亿图文对)和**工程细节**,不在算法复杂度。

### 那个"温度"参数为什么重要

`temperature` 控制 softmax 的锐度。CLIP 用的是**可学习的对数温度**,而且有上限(0.01 初始,clamp 到 100):

```python
# CLIP 原实现
self.logit_scale = nn.Parameter(torch.ones([]) * np.log(1 / 0.07))

logits = img_emb @ txt_emb.T * self.logit_scale.exp()
```

为什么要 clamp?因为如果让温度自由变小(让 softmax 变锐),loss 会降到很低——但模型学到的不是"更好的表示",而是"更自信地判断"。**这是典型的 loss 造假**:损失漂亮了,表示质量没提升。

::: warn
**对比学习的三个必踩坑:**

1. **batch 太小,负样本不够。** 对比学习的效果几乎线性依赖 batch size。CLIP 用 32768,你如果只能用 256,效果会差很多。解法:**MoCo 式的动量队列**,把历史 batch 的 embedding 存进队列当负样本。

2. **假负样本(false negative)。** batch 里有两张不同的猫图,它们互为负样本——但语义上其实很像。这会误导模型。大规模数据下这个问题不可避免,只能靠大 batch 稀释。

3. **温度不 clamp → loss 下降但表示退化。** 前面说了,不重复。
:::

### 零样本分类怎么用

```python
import torch
from transformers import CLIPModel, CLIPProcessor

model = CLIPModel.from_pretrained("openai/clip-vit-large-patch14").eval()
proc = CLIPProcessor.from_pretrained("openai/clip-vit-large-patch14")

# 关键:类别名要写成"prompt 模板",不是裸词
classes = ["猫", "狗", "汽车", "飞机"]
templates = ["一张{}的照片", "{}", "这是{}"]
texts = [t.format(c) for c in classes for t in templates]

with torch.no_grad():
    img = proc(images=[img], return_tensors="pt").to("cuda")
    txt = proc(text=txts, return_tensors="pt", padding=True).to("cuda")
    img_emb = model.get_image_features(**img)
    txt_emb = model.get_text_features(**txt)
    img_emb = img_emb / img_emb.norm(dim=-1, keepdim=True)
    txt_emb = txt_emb / txt_emb.norm(dim=-1, keepdim=True)

    sim = (img_emb @ txt_emb.T).squeeze(0)          # (num_texts,)
    # 同一类别的多个模板取平均
    sim = sim.view(len(classes), len(templates)).mean(-1)
    pred = classes[sim.argmax()]
```

**prompt 模板不是玄学,是有实测数据的。** CLIP 论文里,加模板比裸词在 ImageNet 上高 3~5 个点。原因很实际:训练时配对的文本是完整句子("a photo of a dog"),裸词 "dog" 落在训练分布之外。**这叫 train-test distribution mismatch,在多模态里到处都是。**

## 24.3 ViT:把图像当成一句话

Vision Transformer 的想法简单到粗暴:**把图片切成 16×16 的 patch,每个 patch 拉平成一个向量,当作一个 token。**

```text
一张 224×224×3 的图
  ↓ 切成 14×14 = 196 个 patch,每块 16×16×3 = 768 维
  ↓ 每个 patch 过一个线性层投影到 D 维
[cls] [p1] [p2] ... [p196]  + 位置编码
  ↓ 标准的 Transformer Encoder(12 层)
  ↓ 取 [cls] 位置的输出做分类
```

```python
import torch, torch.nn as nn

class PatchEmbed(nn.Module):
    def __init__(self, img_size=224, patch=16, in_ch=3, dim=768):
        super().__init__()
        self.n_patches = (img_size // patch) ** 2
        # 关键:用 conv 实现切块+投影,比手动 reshape 快得多
        self.proj = nn.Conv2d(in_ch, dim, kernel_size=patch, stride=patch)

    def forward(self, x):
        x = self.proj(x)                 # (B, dim, H/p, W/p)
        x = x.flatten(2).transpose(1, 2) # (B, n_patches, dim)
        return x
```

`nn.Conv2d(kernel=patch, stride=patch)` 这一步很妙——它等价于"切块 + 线性投影",但用了一次高效的卷积算子,而不是 Python 循环。

### ViT 为什么早期打不过 CNN

ViT 论文里有个著名结论:**在 ImageNet-1K(130 万张)上训,ViT 打不过 ResNet;在 ImageNet-21K(1400 万张)上训,ViT 就超过了。**

原因是 Transformer **没有归纳偏置(inductive bias)**:

| | CNN | ViT |
|---|---|---|
| 局部性 | 卷积核只看邻域,天然有 | 需要从数据里学 |
| 平移等变 | 天然有 | 需要位置编码 + 数据 |
| 参数量 | 少(b 权值共享) | 多(每个位置独立) |

**归纳偏置是"免费的先验知识",数据少时价值巨大,数据多时反而成为限制。** 这就是 ViT 的完整故事。

::: tip
**一句话记住**:数据量大用 Transformer,数据量小用 CNN。**归纳偏置是缺数据时的救命稻草,数据够了就变成天花板。**
:::

## 24.4 扩散模型:从噪声里一步步雕刻

这是图像生成的主流范式(DALL·E 2、Stable Diffusion、Midjourney 都是)。原理比想象中简单。

### 两个过程

```text
前向过程(加噪,无需学习):
  x₀ (清晰图) → x₁ (加一点噪) → x₂ → ... → x_T (纯噪声)
  定义:x_t = √(ᾱ_t) · x₀ + √(1-ᾱ_t) · ε,   ε ~ N(0, I)
  T = 1000 步,ᾱ_t 从 1 单调降到 ~0

反向过程(去噪,需要学习):
  x_T (纯噪声) → x_{T-1} → ... → x₀ (清晰图)
  训练一个网络 ε_θ(x_t, t) 预测"这一步加了什么噪声"
```

训练目标出奇地简单:

```python
def train_step(model, x0):
    t = torch.randint(0, T, (x0.size(0),), device=x0.device)

    # 按公式直接算出 x_t,不需要一步步加噪
    a_bar = alpha_bar[t].view(-1, 1, 1, 1)
    noise = torch.randn_like(x0)
    x_t = a_bar.sqrt() * x0 + (1 - a_bar).sqrt() * noise

    # 让网络预测这个 noise
    pred = model(x_t, t)
    return F.mse_loss(pred, noise)
```

**注意:训练时只做一次加噪,不循环。** 这是 DDPM 的关键工程简化——用闭式公式直接跳到任意 t,而不是真的迭代 1000 次。

### 采样:反向走 1000 步

```python
@torch.no_grad()
def sample(model, shape=(1, 4, 64, 64)):
    x = torch.randn(shape, device="cuda")
    for t in reversed(range(T)):
        tt = torch.full((shape[0],), t, device="cuda", dtype=torch.long)
        eps = model(x, tt)
        # DDPM 的采样公式(简化)
        alpha, a_bar = alphas[t], alpha_bar[t]
        x = (x - (1 - alpha) / (1 - a_bar).sqrt() * eps) / alpha.sqrt()
        if t > 0:
            x = x + sigma[t] * torch.randn_like(x)
    return x
```

1000 步太慢,所以有了 **DDIM**:同样的训练目标,但采样时确定性跳跃,20~50 步就够。

```python
# diffusers 里一行切换
pipe.scheduler = DDIMScheduler.from_config(pipe.scheduler.config)
pipe(num_inference_steps=25)   # 而不是 1000
```

再往前是 **Latent Diffusion**(Stable Diffusion 的核心):不在 512×512×3 像素空间做,而是先用 VAE 压到 64×64×4 的潜空间,在那里扩散。

```text
像素空间扩散:  512×512×3 = 786K 维  →  每步计算量巨大
潜空间扩散:     64×64×4 = 16K 维    →  小 48 倍

代价:VAE 的重建损失(细节会糊一点)
收益:能消费级显卡上跑起来
```

**这是 Stable Diffusion 能开源、能普及的工程关键。** 算法上没有任何创新,纯是"换个地方算"。

::: warn
**扩散模型的"控制"是难点,不是生成。**
- **文本控制**:靠 cross-attention 注入文本 embedding(CLIP 编码)
- **结构控制**:ControlNet,复制一份 UNet 编码器,额外输入边缘/深度/姿态图
- **风格一致性**:IP-Adapter、LoRA

这些"加控制"的方法全是事后补的,**没有一个统一理论**。所以文生图里"prompt 不完全听话"是结构性问题,不是调参能解决的。
:::

## 24.5 VLM:现代多模态模型的标准结构

把 CLIP 的视觉编码器、一个投影层、一个 LLM 拼起来,就是现在所有 VLM(Llama-3.2-Vision、Qwen2-VL、GPT-4V)的基本结构:

```text
图像 → ViT → patch embeddings → [投影层] → LLM 的 token 空间
                                              ↓
                                      和文本 token 拼接
                                              ↓
                                          LLM 生成
```

那个**投影层(projector)**是全文最关键的连接件。三种主流设计:

| 方案 | 做法 | 代表 | 特点 |
|---|---|---|---|
| **MLP** | 两层全连接 | LLaVA | 简单有效,最常用 |
| **Q-Former** | 用 query 从视觉特征里"抽取"固定数量 | BLIP-2 | 压缩率高,但训练复杂 |
| **Perceiver Resampler** | 同上,更轻 | Flamingo | 适合多图 |

```python
class LlavaProjector(nn.Module):
    def __init__(self, vision_dim=1024, llm_dim=4096):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(vision_dim, llm_dim),
            nn.GELU(),
            nn.Linear(llm_dim, llm_dim),
        )

    def forward(self, x):          # (B, n_patches, vision_dim)
        return self.mlp(x)          # (B, n_patches, llm_dim)
```

### 训练分两阶段

```text
阶段一:对齐(冻结 ViT 和 LLM,只训 projector)
  数据:595K 图文对(CC3M 过滤版)
  目标:让视觉 embedding 落到 LLM 认得的空间
  学习率:1e-3(高,因为是随机初始化的)

阶段二:指令微调(冻结 ViT,训 projector + LLM)
  数据:150K 多模态指令数据(对话、描述、VQA)
  目标:让模型学会"看图回答问题"
  学习率:2e-5(低,避免破坏 LLM 知识)
```

**为什么第一阶段要冻结 LLM?** 因为 projector 是随机初始化的,它输出的向量对 LLM 来说完全是噪声。如果这时放开 LLM 训练,LLM 会被噪声带偏,原有的语言能力迅速退化。**先用低风险的方式让两边"对上话",再一起微调。**

::: warn
**VLM 最常见的四个问题:**

1. **视觉 token 太多,吃爆上下文。** 一张 336×336 的图切 24×24 = 576 个 patch,一张图就吃掉 576 个 token。多图场景直接超限。解法:pooling 降采样、Q-Former 压缩到 32 个 token。

2. **分辨率不匹配。** ViT 在 224×224 上预训练,遇到 4K 截图会严重糊化——小字全丢。Qwen2-VL 用**动态分辨率**,按原图比例切块,每块 448×448,这是目前最好的解法。

3. **位置编码外推失效。** 训练时 576 个 patch,推理时来了 2000 个,位置编码没见过这么长,性能断崖。需要专门的位置编码插值训练。

4. **OCR 能力被高估了。** 通用 VLM 在密集文本上很弱。如果任务是文档理解,用专门的 DocVLM 或接 OCR 管道,别指望通用模型。
:::

## 24.5 跨模态检索:多模态最落地的应用

不用生成任何东西,只做"用文字搜图"或"用图搜图",这是多模态最快见效的场景。电商、相册、素材库、监控回查,都在用。

```python
import torch, numpy as np
from PIL import Image

class ImageIndex:
    def __init__(self, model, proc, dim=768):
        self.model, self.proc = model, proc
        self.emb = np.zeros((0, dim), dtype=np.float32)
        self.meta = []

    @torch.no_grad()
    def encode_images(self, paths, bs=32):
        out = []
        for i in range(0, len(paths), bs):
            imgs = [Image.open(p).convert("RGB") for p in paths[i:i+bs]]
            inp = self.proc(images=imgs, return_tensors="pt").to("cuda")
            e = self.model.get_image_features(**inp)
            out.append((e / e.norm(dim=-1, keepdim=True)).cpu().numpy())
        return np.concatenate(out)

    def add(self, paths):
        self.emb = np.vstack([self.emb, self.encode_images(paths)])
        self.meta.extend(paths)

    @torch.no_grad()
    def search_text(self, query, topk=10):
        inp = self.proc(text=[query], return_tensors="pt", padding=True).to("cuda")
        q = self.model.get_text_features(**inp)
        q = (q / q.norm(dim=-1, keepdim=True)).cpu().numpy()[0]
        # 内积即余弦相似度(都已归一化)
        scores = self.emb @ q
        idx = np.argsort(-scores)[:topk]
        return [(self.meta[i], float(scores[i])) for i in idx]
```

**百万级以内,numpy 暴力算内积就够快**:1M × 768 的矩阵乘一次 768M FLOP,CPU 上约 0.3 秒。真到亿级才需要 FAISS / Milvus。

::: warn
**跨模态检索的三个工程细节,不注意到就会踩。**

1. **必须用同一个模型编码两端。** 用 CLIP ViT-L 编码图片、CLIP ViT-B 编码文字,结果毫无意义——两者的空间不共享。这个错误在"图片索引用 A 模型、查询用 B 模型"时非常常见。

2. **预处理必须一致。** CLIP 的 `processor` 里有特定的 resize、crop、normalize 参数。图片入库时用官方 processor,查询时手动 `transforms.Resize(224)` 就错位了,相似度全乱。

3. **相似度的绝对值不可解释。** CLIP 的余弦相似度 0.28 算不算"相关"?没有普适标准,取决于模型和数据分布。**必须先在业务数据上标注 100 组,画出分布,再定阈值。**
:::

## 24.6 ViT 的实际使用:不只是分类

ViT 的 `[cls]` token 输出可以当**图像特征**做任何下游任务。但有一个关键区别:

```python
from transformers import ViTModel

vit = ViTModel.from_pretrained("google/vit-base-patch16-224").eval()

with torch.no_grad():
    out = vit(pixel_values=img)

out.last_hidden_state.shape   # (B, 197, 768)  197 = 196 patch + 1 cls
out.pooler_output.shape       # (B, 768)       ← cls token 过一层 tanh

# ① 分类 → 用 cls
# ② 分割/检测 → 用 patch token 还原成 14×14 网格
patches = out.last_hidden_state[:, 1:, :]        # 去掉 cls
feat_map = patches.reshape(B, 14, 14, 768).permute(0, 3, 1, 2)   # (B,768,14,14)
# 这就是 CNN 的特征图,可以直接接 FPN、UPerNet
```

**这个 reshape 是 ViT 能做检测/分割的关键**:patch token 天然保留了空间排列,只要 reshape 回二维网格,就和 CNN 的特征图等价。**ViT 不是"不能用卷积",是"把卷积的位置信息藏在 patch 顺序里"。**

代价是分辨率:**14×14 的特征图对分割太粗了。** 所以分割用 ViT 时通常用更高分辨率输入(512×512 → 32×32),或者用 Swin Transformer(层级结构,天然多尺度)。

## 24.7 扩散模型的控制:为什么"prompt 不听话"

前面说了控制是难点,这里展开讲讲为什么。

扩散模型的 cross-attention 是这样工作的:

```text
UNet 的第 t 层:
  Q = 图像特征(当前噪声图的空间位置)      ← 每步都在变
  K, V = 文本 embedding(CLIP 输出)       ← 固定不变

  attention(Q, K, V) → 每个图像位置"看"哪些词
```

问题在于:**文本没有空间信息,而图像需要知道"哪个词管哪块区域"。**

```text
prompt: "一只白猫坐在红沙发上,窗外下着雪"

模型要知道:
  "白猫" → 图像中间偏左的区域
  "红沙发" → 下半部分
  "雪" → 背景
  "窗外" → 最后面的层次

但 cross-attention 只知道"有这些词",不知道"词在哪儿"。
它必须从海量训练数据里自己学出这个对应关系,
而训练数据里同样的句子配的图千差万别。
```

这就是为什么"属性混淆"那么常见——"红色的立方体在蓝色球左边",生成出来颜色互换。**恒等关系在注意力里是天然模糊的。**

现在的解法分两类:

| 解法 | 思路 | 代表 |
|---|---|---|
| **结构化条件** | 额外给空间图(框、姿态、深度) | ControlNet、GLIGEN |
| **注意力编辑** | 直接干预 cross-attention 的 map | Prompt-to-Prompt、Attention Store |
| **更好的文本编码** | 用 LLM 做更结构化的编码 | 各种 caption 增强 |

```python
# ControlNet 的用法:加一个"骨架条件"
from diffusers import StableDiffusionControlNetPipeline, ControlNetModel
import cv2

controlnet = ControlNetModel.from_pretrained(
    "lllyasviel/control_v11p_sd15_openpose", torch_dtype=torch.float16)

pipe = StableDiffusionControlNetPipeline.from_pretrained(
    "runwayml/stable-diffusion-v1-5", controlnet=controlnet,
    torch_dtype=torch.float16).to("cuda")

# 从参考图提取姿态骨架
pose = openpose_extract(ref_image)      # 骨架图

image = pipe(
    prompt="一位舞者在舞台上跳跃",
    image=pose,                          # 控制条件
    controlnet_conditioning_scale=1.0,   # 越大越"听话"
    num_inference_steps=30,
).images[0]
```

`controlnet_conditioning_scale` 是最关键的旋钮:**调到 0 完全忽略控制,调到 2 会严重过拟合到骨架、画面崩坏。** 0.8~1.0 是常用的平衡点。

## 24.8 多模态评测:比文本难得多

文本评测至少"对错"是明确的。多模态评测的坑更多:

- **图像分辨率影响巨大**:同一个模型,同一张图缩到 224 和保持 1024,准确率能差 15 个点。
- **benchmark 污染更严重**:网络图片很容易在训练集里出现过。
- **开放式生成无法自动评分**:图像描述、视觉问答的自由回答,只能靠人工或 LLM 评判。

```text
实用的多模态评测清单:
  □ 固定输入分辨率,并报告这个值
  □ 分类任务用 top-1,别用 top-5 掩盖问题
  □ 检索任务报告 R@1/R@5/R@10,而不只是平均值
  □ 生成任务必须人工抽检 100 条以上
  □ 一定要测"图像不存在"的对抗样本(模型是否幻觉)
```

**最后一个最重要。** 给模型一张纯噪声图,问"图里有什么",很多 VLM 会编出一个具体场景。**这个指标(hallucination rate on blank images)应该作为上线门槛。**

## 24.7 本章小结

```text
1. 多模态的核心是对齐:让图像和文本落在同一个 embedding 空间。
   CLIP 用对比学习做到,负样本来自 batch 内部,不需要标注。

2. 对比学习吃 batch size。batch 小就用 MoCo 式队列补负样本。
   温度必须 clamp,否则 loss 会造假。

3. ViT 的本质是"把 patch 当 token"。它没有归纳偏置,
   数据少时不如 CNN,数据多时反超。

4. 扩散模型:训练只做一次加噪预测,采样要迭代几十步。
   Latent Diffusion 在潜空间做,是消费级可跑的关键。

5. VLM = ViT + projector + LLM。投影层是关键连接件,
   训练必须分两阶段,先对齐再指令微调。

6. 多模态评测要固定分辨率、抽检生成、必测空图幻觉。
```

下一章讲数据的另一个极端:当真实数据不够时,怎么造数据。合成数据已经从"取巧手段"变成了"核心竞争力",也有它自己的毒性。
