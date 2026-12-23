from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class DataFilterRule(BaseModel):
    column: str = Field(min_length=1, max_length=120)
    operator: Literal["eq", "neq", "gt", "gte", "lt", "lte", "contains"] = "eq"
    value: Any = None


class DataQueryRequest(BaseModel):
    filters: list[DataFilterRule] = Field(default_factory=list, max_length=10)
    sort_by: Optional[str] = Field(default=None, max_length=120)
    sort_desc: bool = False
    group_by: Optional[str] = Field(default=None, max_length=120)
    agg_column: Optional[str] = Field(default=None, max_length=120)
    agg_func: Literal["count", "sum", "avg", "min", "max"] = "count"
    limit: int = Field(default=50, ge=1, le=200)


class DataCleanRequest(BaseModel):
    operations: list[Literal["drop_duplicates", "trim_whitespace", "fill_missing"]] = Field(default_factory=list)
    fill_value: str = Field(default="", max_length=100)
    preview_limit: int = Field(default=25, ge=1, le=100)


class DataChartRequest(BaseModel):
    chart_type: Literal["bar", "histogram", "line"] = "bar"
    x_column: str = Field(min_length=1, max_length=120)
    y_column: Optional[str] = Field(default=None, max_length=120)
    bins: int = Field(default=8, ge=2, le=20)
    top_n: int = Field(default=12, ge=2, le=30)


class DataCompareRequest(BaseModel):
    file_id_a: str
    file_id_b: str


class DataAskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
