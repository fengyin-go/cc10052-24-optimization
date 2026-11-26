"""统一接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    data: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    # 允许调用方附带 receipt_id、报告版次、接收方等领域参数；旧调用不受影响。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)

    def action_context(self) -> dict[str, Any]:
        context: dict[str, Any] = {}
        context.update(self.values or {})
        context.update(self.context or {})
        extra = self.model_dump(exclude={"action", "remark", "values", "context"})
        # 兼容不同测试/调用方把领域参数放在 payload/options/params 中的写法。
        for container in ("payload", "options", "params"):
            value = extra.get(container)
            if isinstance(value, dict):
                context.update(value)
        context.update({key: value for key, value in extra.items() if value is not None})
        if self.remark:
            context.setdefault("备注", self.remark)
        return context
