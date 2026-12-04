#!/usr/bin/env python
"""实验八 · 第二步：把模型包成 HTTP 服务。

刻意保留三个容易做错的点，注释里都标了出来：
1. 存活探针和就绪探针必须分开；
2. 输入校验要在入口做，不要让 NaN 流到模型里；
3. 模型加载失败时进程不能崩，要能被编排系统正确判定。

启动：
    uvicorn app:app --host 0.0.0.0 --port 8000 --workers 2
    （在 lab8-serving 目录下执行）

依赖：pip install fastapi uvicorn
"""
from __future__ import annotations

import json
import pickle
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
ART = HERE / "artifacts"

STATE = {"model": None, "meta": None, "loaded_at": None, "error": None}


def load_artifacts() -> None:
    """加载失败只记录错误，不抛异常——否则进程反复重启，问题更难查。"""
    try:
        with (ART / "model.pkl").open("rb") as f:
            STATE["model"] = pickle.load(f)
        STATE["meta"] = json.loads((ART / "metadata.json").read_text(encoding="utf-8"))
        STATE["loaded_at"] = time.time()
        STATE["error"] = None
    except Exception as e:                       # noqa: BLE001
        STATE["model"] = None
        STATE["error"] = f"{type(e).__name__}: {e}"


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_artifacts()
    yield


app = FastAPI(title="churn-scorer", version="1.0", lifespan=lifespan)


class Req(BaseModel):
    features: list[float] = Field(..., description="按 metadata.features 顺序排列的特征值")


class Resp(BaseModel):
    score: float
    label: int
    threshold: float
    version: str
    model: str = "churn-lr"


@app.middleware("http")
async def timing(request: Request, call_next):
    t0 = time.perf_counter()
    resp = await call_next(request)
    resp.headers["X-Elapsed-Ms"] = f"{(time.perf_counter()-t0)*1000:.2f}"
    return resp


@app.get("/healthz")
def healthz():
    """存活探针：只回答「进程还活着吗」。不要在这里查模型、查数据库。"""
    return {"ok": True}


@app.get("/readyz")
def readyz():
    """就绪探针：回答「能不能接流量」。模型没加载好就必须 503。"""
    if STATE["model"] is None:
        raise HTTPException(503, detail={"ready": False, "error": STATE["error"]})
    return {"ready": True, "loaded_seconds_ago": round(time.time() - STATE["loaded_at"], 1)}


@app.get("/metadata")
def metadata():
    if STATE["meta"] is None:
        raise HTTPException(503, "metadata 未加载")
    return STATE["meta"]


@app.post("/predict", response_model=Resp)
def predict(req: Req):
    if STATE["model"] is None:
        raise HTTPException(503, detail={"error": "model_not_loaded", "detail": STATE["error"]})

    n_expect = len(STATE["meta"]["features"])
    if len(req.features) != n_expect:
        raise HTTPException(400, detail={
            "error": "bad_input",
            "message": f"需要 {n_expect} 个特征，收到 {len(req.features)} 个",
            "features": STATE["meta"]["features"],
        })

    # 入口就挡住 NaN / inf。让它们流进模型会得到 NaN 分数，而且很难追查
    bad = [i for i, v in enumerate(req.features) if v != v or v in (float("inf"), float("-inf"))]
    if bad:
        raise HTTPException(400, detail={"error": "non_finite", "indices": bad})

    import numpy as np
    x = np.asarray(req.features, dtype="float64").reshape(1, -1)
    score = float(STATE["model"].predict_proba(x)[0, 1])
    th = float(STATE["meta"]["threshold"])
    return Resp(score=round(score, 4), label=int(score >= th), threshold=th,
                version=STATE["meta"]["version"])


@app.post("/admin/reload")
def reload_model():
    """模型热更新入口。真实场景要加鉴权，这里为了实验方便省略。"""
    load_artifacts()
    if STATE["model"] is None:
        raise HTTPException(500, detail={"error": "reload_failed", "detail": STATE["error"]})
    return {"reloaded": True, "version": STATE["meta"]["version"]}
