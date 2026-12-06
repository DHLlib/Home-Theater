"""快速 JSON 响应：跳过 FastAPI 通用编码器，避免大列表在 GIL 上排队。

FastAPI 对未声明 ``response_model`` 的返回值会走 ``jsonable_encoder``，逐个
递归转换每个字段。列表/首页/远程分类这类几十到几百个嵌套对象的响应实测
是并发下的 CPU 热点（8 并发时每请求几十毫秒）。pydantic v2 的
``model_dump_json`` 与 ``json.dumps`` 都走更快的实现，且响应语义不变。
"""
from __future__ import annotations

import json
from datetime import date, datetime

from fastapi.responses import Response
from pydantic import BaseModel


def fast_json(model: BaseModel) -> Response:
    return Response(content=model.model_dump_json(), media_type="application/json")


def _json_default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def fast_json_dict(payload) -> Response:
    return Response(
        content=json.dumps(payload, ensure_ascii=False, default=_json_default),
        media_type="application/json",
    )
