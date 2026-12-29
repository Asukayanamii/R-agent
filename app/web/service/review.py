"""只有正常结束且证据完整的审查允许提交。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    severity: Literal["blocking", "major", "suggestion"]
    detail: str = Field(min_length=1)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["PASS", "FIX"]
    summary: str = Field(min_length=1)
    findings: list[Finding]


FORMAT = (
    "只返回 JSON 对象，字段为 verdict（PASS 或 FIX）、summary（非空审查依据）、"
    "findings（数组，每项含 severity 和 detail）。severity 只能为 blocking、major、suggestion。"
    "有阻塞或主要问题时必须 FIX。"
)


def verdict(content, reason):
    if reason != "stop":
        return "FIX"
    try:
        review = Review.model_validate_json(content, strict=True)
    except ValidationError:
        return "FIX"
    if not review.summary.strip() or any(item.severity != "suggestion" for item in review.findings):
        return "FIX"
    return review.verdict
