from __future__ import annotations

from pydantic import BaseModel, Field


class SubmitRequest(BaseModel):
    sha: str = Field(min_length=1, description="Commit SHA (or ref) from the developer's branch")


class ReportRequest(BaseModel):
    item_id: int
    candidate: str = Field(min_length=1, description="Candidate SHA that was tested")
    success: bool
    detail: str | None = None


_SHA = r"^[0-9a-f]{40}$"


class BundleItem(BaseModel):
    id: int = Field(description="Queue item id")
    candidate: str = Field(pattern=_SHA, description="Candidate SHA to test for this item")


class BundleRequest(BaseModel):
    baseline: str = Field(
        pattern=_SHA,
        description="Main-branch baseline SHA the CI worker already has, with full history",
    )
    items: list[BundleItem] = Field(
        min_length=1, description="Queue items to pack into the bundle"
    )
