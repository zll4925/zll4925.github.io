# 第 16 章　流水线实战:从 push 到自动部署

流水线的形状,基本是固定的。你学会一条,换任何工具都是"翻译一遍"。

## 标准流水线的七道关

```
① 检出代码  →  ② 构建  →  ③ 单元测试  →  ④ 代码/镜像扫描
                                              ↓
⑧ 生产发布  ←  ⑦ 部署测试环境  ←  ⑥ 推送镜像  ←  ⑤ 打包
```

每一道关都有明确的"失败就停",这是流水线最核心的价值:**让错误在 5 分钟内被发现,而不是在半夜三点被用户发现。**

## 示例一:GitLab CI

在仓库根目录放一个 `.gitlab-ci.yml`,push 即生效:

```yaml
stages: [build, test, package, deploy]

variables:
  IMAGE: registry.cn-hangzhou.aliyuncs.com/shop/order-api:$CI_COMMIT_SHORT_SHA

cache:                          # 缓存依赖,第二次跑快很多
  paths: [.m2/repository/]

build:
  stage: build
  image: maven:3.9-eclipse-temurin-21
  script:
    - mvn -B clean package -DskipTests
  artifacts:                    # 产物传给后续阶段
    paths: [target/*.jar]
    expire_in: 1 day

test:
  stage: test
  image: maven:3.9-eclipse-temurin-21
  script:
    - mvn -B test
  coverage: '/Total.*?([0-9]{1,3})%/'    # 顺便提取覆盖率

package:
  stage: package
  image: docker:27
  services: [docker:27-dind]
  script:
    - echo "$REGISTRY_PASSWORD" | docker login -u "$REGISTRY_USER" --password-stdin registry.cn-hangzhou.aliyuncs.com
    - docker build -t $IMAGE .
    - docker push $IMAGE

deploy_staging:
  stage: deploy
  image: bitnami/kubectl:1.31
  script:
    - kubectl set image deploy/order-api api=$IMAGE -n staging
    - kubectl rollout status deploy/order-api -n staging --timeout=180s
  only: [main]                  # 只有主干才部署

deploy_prod:
  stage: deploy
  script:
    - kubectl set image deploy/order-api api=$IMAGE -n prod
  when: manual                  # 生产要点一下(持续交付)
  only: [main]
```

几个必须理解的细节:

- **`$CI_COMMIT_SHORT_SHA` 做镜像标签** —— 每个提交一个不可变版本,**出了问题能准确知道是哪个 commit**(比 `1.4.2` 有用得多)。
- **`artifacts`** —— 把编译产物传给下一阶段,避免重复构建。
- **`cache`** —— 缓存 Maven/npm 依赖,构建时间从 3 分钟降到 40 秒。
- **`when: manual`** —— 这就是"持续交付"里那个人工闸门。
- **`rollout status --timeout`** —— **发布后必须验证**,失败要让流水线红掉,而不是"发出去了就不管"。

## 示例二:GitHub Actions

概念完全对应,只是语法不同:

```yaml
name: build-and-deploy
on:
  push:
    branches: [main]

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with: { java-version: '21', cache: maven }
      - run: mvn -B clean package
      - name: Build image
        run: |
          echo "${{ secrets.REGISTRY_PASSWORD }}" | docker login registry.cn-hangzhou.aliyuncs.com -u ${{ secrets.REGISTRY_USER }} --password-stdin
          docker build -t ${{ vars.IMAGE }}:${{ github.sha }} .
          docker push ${{ vars.IMAGE }}:${{ github.sha }}
```

**注意 `secrets.` 的用法**——这是唯一正确的放密码方式,永远不要把它写在 YAML 明文里。GitHub 的 secret 显示为 `***`,日志里也不会泄露。

## 示例三:Jenkins(老牌,但还在大量使用)

Jenkins 用 `Jenkinsfile`(Groovy 语法),核心是 `pipeline / stages / steps`:

```groovy
pipeline {
  agent any
  stages {
    stage('Build') { steps { sh 'mvn -B clean package' } }
    stage('Test')  { steps { sh 'mvn -B test' } }
    stage('Image') { steps { sh "docker build -t $IMAGE . && docker push $IMAGE" } }
    stage('Deploy'){ steps { sh "kubectl set image deploy/order-api api=$IMAGE -n prod" } }
  }
  post {
    failure { slackSend channel: '#ops', message: "构建失败: ${env.JOB_NAME}" }
  }
}
```

Jenkins 的优势是**插件生态和自由度**,劣势是**维护成本高**(插件打架、Master 变慢、Groovy 难写)。新项目更推荐 GitLab CI 或 GitHub Actions——**流水线即代码,和仓库天然一体**。

## 四条让流水线"好用"的工程实践

**① 快**。开发者等 20 分钟的流水线,最后一定被绕过。目标:**PR 流水线 10 分钟内出结果**。手段:缓存、并行、只跑受影响的模块。

**② 一次构建,多处部署**。测试环境和生产环境必须用**同一个镜像**,只在部署时注入不同配置。否则"测试环境好的、生产坏了"会永远纠缠你。

**③ 流水线本身也要版本化**。`.gitlab-ci.yml` 进仓库、能 review、能回滚。别在网页上点来点去配置——那是无法复现的"雪花环境"。

**④ 失败要吵**。构建失败自动发群消息,并且**谁弄红的谁修**。放任红色流水线挂两天,整个团队就会开始习惯"反正它一直是红的"。

::: warn 三个真实的翻车现场
1. **流水线里用 root 部署、密钥写死在脚本** —— 仓库一泄漏,生产就被人接管。
2. **`kubectl apply` 之后不看结果** —— 流水线绿了,但 Pod 在 CrashLoop,因为没人验证。
3. **回滚脚本从没测过** —— 真出事时发现回滚要 40 分钟,比修复还慢。
:::

::: tip 一句话记住
流水线的水平,不看它有多花哨,只看两件事:**从提交到上线的耗时**,和**失败时能不能一键退回**。
:::

::: do 动手试试
用 GitHub Actions(公开仓库免费)搭一条最小流水线:push 时自动跑你的测试,然后构建一个 Docker 镜像推到 Docker Hub。故意把测试改错一次,看它变红。
:::
