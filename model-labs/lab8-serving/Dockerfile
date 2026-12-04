# 推理服务的镜像。要点：
# 1) slim 基础镜像，不带编译工具链
# 2) 依赖单独 COPY，利用构建缓存
# 3) 非 root 运行
# 4) HEALTHCHECK 打 /healthz，不要打 /readyz
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY artifacts/ ./artifacts/

# 非 root：容器里的 root 和宿主机 root 共享内核
RUN useradd -m -u 10001 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"

# workers 数不要超过 CPU 核数；模型小的时候 2 个通常够
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
