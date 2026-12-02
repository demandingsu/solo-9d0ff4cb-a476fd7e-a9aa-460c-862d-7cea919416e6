"""请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator

from . import config


class ReviewIn(BaseModel):
    review: str = Field(..., min_length=1, max_length=config.REVIEW_MAX_LEN,
                        description="评语正文（凭指派号提交）")
    score: Optional[int] = Field(None, ge=config.SCORE_MIN, le=config.SCORE_MAX,
                                 description="可选评分 0-100")

    @field_validator("review")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("评语不能为空")
        return v


class ReassignIn(BaseModel):
    exiting_judge_id: str = Field(..., min_length=1, max_length=32,
                                  description="要换掉的评委编号，如 J6")
    dry_run: bool = Field(False, description="只计算并返回方案，不落库、不撤号")


class FilmCreateIn(BaseModel):
    id: Optional[str] = Field(None, min_length=1, max_length=16,
                              pattern=r"^[A-Za-z0-9_-]+$", description="可选编号；缺省自动生成")
    title: str = Field(..., min_length=1, max_length=100)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("片名不能为空")
        return v


class JudgeCreateIn(BaseModel):
    id: Optional[str] = Field(None, min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=60)
    capacity: int = Field(..., ge=1, le=30, description="评片上限（活跃指派数上限）")
    eligible_film_ids: list[str] = Field(default_factory=list, description="可评片目编号列表")

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("评委姓名不能为空")
        return v


class JudgeUpdateIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    capacity: Optional[int] = Field(None, ge=1, le=30)
    eligible_film_ids: Optional[list[str]] = None


class AssignmentCreateIn(BaseModel):
    film_id: str = Field(..., min_length=1, max_length=16)
    judge_id: str = Field(..., min_length=1, max_length=32)
