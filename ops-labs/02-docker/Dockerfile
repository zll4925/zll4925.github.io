# ============================================================
# 优化版 Dockerfile —— 从 1GB 降到 130MB
# 每一步都在解决一个具体问题，注释里写了"为什么"
# ============================================================

# ---------- 阶段 1：构建 ----------
# 用完整版镜像做构建，它有 gcc 等工具链；最终镜像里不会有它
FROM python:3.12-slim AS builder

WORKDIR /build

# 先只拷依赖清单 —— 利用层缓存：代码改了不用重装依赖
# （本演示没有三方依赖，但真实项目这行能省下几分钟）
COPY requirements.txt* /build/

RUN if [ -f requirements.txt ]; then \
        pip install --no-cache-dir --prefix=/install -r requirements.txt; \
    else \
        mkdir -p /install; \
    fi

# 把 Python 源码预编译成 .pyc，省掉容器启动时的编译时间
COPY app/ /build/app/
RUN python -m compileall -q /build/app

# ---------- 阶段 2：运行 ----------
FROM python:3.12-slim

# 关掉 pyc 写入和输出缓冲，日志能立刻打出来
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    APP_VERSION=1.0.0

WORKDIR /app

# 只拷构建产物，不拷工具链、不拷 apt 缓存
COPY --from=builder /install/ /usr/local/
COPY --from=builder /build/app/ /app/

# 非 root 运行：容器逃逸时攻击者拿到的也只是普通用户
RUN useradd -r -u 10001 -s /sbin/nologin appuser \
 && chown -R appuser:appuser /app
USER 10001

EXPOSE 8000

# 健康检查：让 docker 自己知道容器是不是"活着"
# --start-period 给启动留时间，避免启动慢被误判为不健康
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2).status==200 else 1)"

# 用 exec 形式（JSON 数组），信号才能直达进程，docker stop 才会优雅退出
CMD ["python", "-u", "/app/main.py"]
