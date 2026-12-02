"""请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


# --------------------------------------------------------------------------- #
# 单次领阅链接
# --------------------------------------------------------------------------- #

class ReviewLinkIssueIn(BaseModel):
    """秘书按片号签发领阅链接。该片必须两份评语都已收齐。"""

    film_id: str = Field(
        ..., min_length=1, max_length=16,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="片号，如 F01；该片的两条指派都须已提交评语",
    )


class ClaimIn(BaseModel):
    """片方凭链接领取时提交客户端生成的领取编号。

    规范字段为 ``claim_id``；同时兼容常见别名（claim_number / receipt_id 等），
    方便不同客户端/演示脚本对接。
    """

    model_config = ConfigDict(extra="allow")

    claim_id: Optional[str] = Field(
        None, min_length=1, max_length=128,
        description="客户端生成的领取编号；同一链接只认第一个成功领取的编号，"
                    "回包丢失后用同一编号重试可拿回首次领取的内容",
    )

    def resolved_claim_id(self) -> Optional[str]:
        candidates: list[object] = [self.claim_id]
        extras = self.model_extra or {}
        for key in (
            "claim_number", "claim_no", "claimId", "claim_id_number",
            "receipt_id", "receipt_no", "receipt_code", "claim_code",
            "claim_key", "idempotency_key", "code",
        ):
            candidates.append(extras.get(key))
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None


class ClaimOut(BaseModel):
    """领取回包：只含片名与两份评语原文，不含评委/评分/指派号等任何其他信息。"""

    film_title: str = Field(..., description="片名")
    review_texts: list[str] = Field(
        ..., min_length=2, max_length=2,
        description="两份评语原文（按指派号升序）",
    )


class ReviewLinkOut(BaseModel):
    """签发/查询链接的秘书视图（不含评语内容；评语只在领取回包中给出）。"""

    token: str
    film_id: str
    status: str
    claim_id: Optional[str] = None
    created_at: Optional[str] = None
    claimed_at: Optional[str] = None
    revoked_at: Optional[str] = None
    revoke_reason: Optional[str] = None
    claim_path: str
    claim_url: str
