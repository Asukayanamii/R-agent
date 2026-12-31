"""无文件、网络或执行权限的纯文本变换协议。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Spec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Example(Spec):
    source: str = Field(max_length=500)
    expected: str = Field(max_length=500)


class ToolSpec(Spec):
    name: str = Field(pattern="^[a-z][a-z0-9_]{1,35}$")
    title: str = Field(min_length=1, max_length=80)
    steps: list[
        Literal["strip", "upper", "lower", "sort_lines", "unique_lines", "count", "lookup"]
    ] = Field(min_length=1, max_length=8)
    examples: list[Example] = Field(min_length=1, max_length=8)
    entries: dict[str, str] = Field(default_factory=dict, max_length=64)

    def run(self, text: str):
        if len(text) > 8192:
            raise ValueError("输入过长")
        for op in self.steps:
            match op:
                case "strip":
                    text = text.strip()
                case "upper":
                    text = text.upper()
                case "lower":
                    text = text.lower()
                case "sort_lines":
                    text = "\n".join(sorted(text.splitlines()))
                case "unique_lines":
                    text = "\n".join(dict.fromkeys(text.splitlines()))
                case "count":
                    text = str(len(text))
                case "lookup":
                    text = self.entries.get(text, "")
            if len(text) > 8192:
                raise ValueError("输出过长")
        return text

    @model_validator(mode="after")
    def checked(self):
        if bool(self.entries) != ("lookup" in self.steps) or any(
            len(k) > 100 or len(v) > 500 for k, v in self.entries.items()
        ):
            raise ValueError("请检查查表项")
        if any(self.run(e.source) != e.expected for e in self.examples):
            raise ValueError("未通过样例测试")
        return self
