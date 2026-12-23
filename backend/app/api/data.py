from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.database.models import User
from app.database.session import get_db
from app.schemas.data import (
    DataAskRequest,
    DataChartRequest,
    DataCleanRequest,
    DataCompareRequest,
    DataQueryRequest,
)
from app.security.dependencies import get_current_user
from app.services.data_analysis_service import data_analysis_service

router = APIRouter(prefix="/data", tags=["Data Analysis"])


@router.get("/datasets")
def list_datasets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"datasets": data_analysis_service.list_datasets(db, current_user.id)}


@router.post("/{file_id}/profile")
def profile_dataset(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return data_analysis_service.profile_dataset(db, current_user.id, file_id)


@router.post("/{file_id}/query")
def query_dataset(
    file_id: str,
    payload: DataQueryRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return data_analysis_service.query_dataset(
        db,
        current_user.id,
        file_id,
        filters=[f.model_dump() for f in payload.filters],
        sort_by=payload.sort_by,
        sort_desc=payload.sort_desc,
        group_by=payload.group_by,
        agg_column=payload.agg_column,
        agg_func=payload.agg_func,
        limit=payload.limit,
    )


@router.post("/{file_id}/clean")
def clean_dataset_preview(
    file_id: str,
    payload: DataCleanRequest = DataCleanRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return data_analysis_service.preview_cleaning(
        db,
        current_user.id,
        file_id,
        operations=list(payload.operations),
        fill_value=payload.fill_value,
        preview_limit=payload.preview_limit,
    )


@router.post("/{file_id}/chart")
def chart_dataset(
    file_id: str,
    payload: DataChartRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return data_analysis_service.build_chart_series(
        db,
        current_user.id,
        file_id,
        chart_type=payload.chart_type,
        x_column=payload.x_column,
        y_column=payload.y_column,
        bins=payload.bins,
        top_n=payload.top_n,
    )


@router.post("/compare")
def compare_datasets(
    payload: DataCompareRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return data_analysis_service.compare_datasets(
        db, current_user.id, payload.file_id_a, payload.file_id_b
    )


@router.post("/{file_id}/ask")
async def ask_dataset(
    file_id: str,
    payload: DataAskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await data_analysis_service.ask_dataset(
        db, current_user.id, file_id, payload.question
    )
