"""内置界面协议只传递文本、数字与固定交互选项。"""

from typing import Literal

from pydantic import Field, model_validator

from app.plugins.tool_spec import Spec


class Panel(Spec):
    name: str = Field(pattern="^[a-z][a-z0-9_]{1,35}$")
    title: str = Field(min_length=1, max_length=80)
    columns: list[str] = Field(min_length=2, max_length=8)
    rows: list[list[str | float]] = Field(min_length=1, max_length=100)
    metric: int = Field(ge=1, le=7)
    summary: Literal["sum", "mean", "max"] = "sum"
    editable: bool = True

    @model_validator(mode="after")
    def shape(self):
        size = len(self.columns)
        if (
            self.metric >= size
            or len(set(self.columns)) != size
            or any(not c.strip() or len(c) > 50 for c in self.columns)
        ):
            raise ValueError("列名或数值列无效")
        for row in self.rows:
            if len(row) != size or not isinstance(row[self.metric], float):
                raise ValueError("请核对列数和数值列")
            for cell in row:
                if isinstance(cell, str):
                    if len(cell) > 300:
                        raise ValueError("单元格过长")
                elif not abs(cell) <= 1e12:
                    raise ValueError("数值超出范围")
        return self


def apply(ctx):
    ctx.provide("panel_schema", Panel)


plugin = dict(name="builtin/panels", apply=apply)
