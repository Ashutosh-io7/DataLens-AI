from typing import Any
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile 
from fastapi.responses import JSONResponse
from pydantic import BaseModel 
from app.services.query_service import answer_question 

from sqlalchemy import text
from app.core.database import SessionLocal
from app.core.config import settings
from app.core.security import get_current_user
from app.models.user import User

from app.services.dataset_service import (
    delete_dataset,
    get_dataset_metadata,
    get_dataset_path,
    list_dataset_metadata,
    profile_dataset,
    read_dataset,
    save_dataset,
)

from app.core.exceptions import (
    DatasetNotFoundError,
    InvalidDatasetError,
    UnsupportedFileTypeError,
)
from app.services.conversation_service import (
    clear_conversation,
    get_all_charts,
    get_or_create_conversation,
    persist_turn,
)

router = APIRouter() 

class QueryRequest(BaseModel):
    question: str
    context: dict[str, Any] | None = None 


def _ensure_owner(metadata: dict, current_user: User) -> None:
    """A dataset only belongs to the user who uploaded it — including
    datasets uploaded before accounts existed, which now belong to no one
    and stay hidden until reassigned (see migration note)."""
    if metadata.get("user_id") != str(current_user.id):
        raise DatasetNotFoundError("Dataset not found")


@router.post("/upload")
def upload_dataset(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    if not file.filename:
        raise HTTPException(
            status_code=400,
            detail="No file provided.",
        )

    extension = file.filename.rsplit(".", 1)[-1].lower()

    if extension not in {"csv", "xlsx", "xls"}:
        raise UnsupportedFileTypeError("Only CSV and Excel files are supported.") 

    # Read at most one byte past the limit: enough to know the file is too
    # big, without ever loading a huge upload into memory.
    max_bytes = settings.max_upload_mb * 1024 * 1024
    content = file.file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File is too large. The maximum upload size is {settings.max_upload_mb} MB.",
        )
    if not content:
        raise InvalidDatasetError("The uploaded file is empty.")

    try:

        df = read_dataset(
            filename=file.filename,
            content=content,
        )

        profile = profile_dataset(df)

        metadata = save_dataset(
            filename=file.filename,
            content=content,
            rows = len(df),
            columns = len(df.columns),
            quality_score = profile.get("quality_score"),
            profile = profile,
            user_id = str(current_user.id),
        )

        preview = (
            df.head(10)
            .fillna("")
            .to_dict(orient="records")
        )

        column_types = {
            column: str(dtype)
            for column, dtype in df.dtypes.items()
        }

        return {
            "dataset_id": metadata['dataset_id'],
            "filename": file.filename,
            "rows": len(df),
            "columns": len(df.columns),
            "column_names": df.columns.tolist(),
            "column_types": column_types,
            "preview": preview,
            "profile": profile,
            "created_at": metadata['created_at'], 
        }

    except Exception as exc:
        raise InvalidDatasetError(f"Unable to process dataset: {str(exc)}")


@router.get("/charts") 
def get_charts(limit: int = 60, current_user: User = Depends(get_current_user)): 
    return {"charts": get_all_charts(limit=limit , user_id=str(current_user.id))}

@router.get("/health")
def health_check():
    db_status = "disconnected"
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        db.close()
        db_status = "connected"
    except Exception:
        db_status = "disconnected"

    body = {
        "database": db_status,
        "llm_configured": bool(settings.google_api_key),
        "llm_model": settings.llm_model,
    }
    if db_status != "connected":
        # 503 = "Service Unavailable": lets Render (and any uptime monitor)
        # see that the app is broken, instead of a cheerful 200 OK.
        return JSONResponse(status_code=503, content=body)
    return body

@router.get("/{dataset_id}")
def get_dataset(dataset_id: str, current_user: User = Depends(get_current_user)):
    try:
        metadata = get_dataset_metadata(dataset_id)
        _ensure_owner(metadata, current_user)

        dataset_path = get_dataset_path(dataset_id)
        content = dataset_path.read_bytes()

        df = read_dataset(
            filename=dataset_path.name,
            content=content,
        )

        preview = (
            df.head(100)
            .fillna("")
            .to_dict(orient="records")
        )

        column_types = {
            column: str(dtype)
            for column, dtype in df.dtypes.items()
        }

        profile = profile_dataset(df)

        return {
            "dataset_id": dataset_id,
            "filename": metadata['filename'],
            "rows": len(df),
            "columns": len(df.columns),
            "column_names": df.columns.tolist(),
            "column_types": column_types,
            "preview": preview,
            "profile": profile,
            "created_at": metadata['created_at'], 
        }

    except FileNotFoundError:
        raise DatasetNotFoundError("Dataset not found") 

    except DatasetNotFoundError:
        raise

    except Exception as exc:
        raise InvalidDatasetError(f"Unable to load dataset : {str(exc)}")  

@router.post("/{dataset_id}/query")
def query_dataset(
    dataset_id: str,
    request: QueryRequest,
    current_user: User = Depends(get_current_user),
):
    try:
        metadata = get_dataset_metadata(dataset_id)
        _ensure_owner(metadata, current_user)

        dataset_path = get_dataset_path(dataset_id)
        content = dataset_path.read_bytes()

        df = read_dataset(
            filename=dataset_path.name,
            content=content,
        )

        if not request.question.strip():
            raise HTTPException(
                status_code=400,
                detail="Question cannot be empty.",
            )

        conv = get_or_create_conversation(dataset_id, user_id=str(current_user.id))
        recent_messages = conv.get("messages", [])[-6:] if conv else []

        result = answer_question(
            df,
            request.question,
            context=request.context,
            recent_history=recent_messages,
        )

        # Persist conversation turn (both file fallback and PostgreSQL)
        persist_turn(dataset_id, request.question, result, user_id=str(current_user.id))

        return {
            "dataset_id": dataset_id,
            "question": request.question,
            **result,
        }

    except FileNotFoundError:
        raise DatasetNotFoundError("Dataset not found.")

    except (HTTPException, DatasetNotFoundError):
        raise

    except Exception as exc:
        raise InvalidDatasetError(f"Unable to analyze dataset: {str(exc)}")  

@router.get("/{dataset_id}/conversation")
def get_conversation(dataset_id: str, current_user: User = Depends(get_current_user)):
    metadata = get_dataset_metadata(dataset_id)
    _ensure_owner(metadata, current_user)

    conv = get_or_create_conversation(dataset_id, user_id=str(current_user.id))
    if not conv:
        return {"conversation_id": None, "dataset_id": dataset_id, "messages": []}
    return conv

@router.delete("/{dataset_id}/conversation")
def reset_conversation(dataset_id: str, current_user: User = Depends(get_current_user)):
    metadata = get_dataset_metadata(dataset_id)
    _ensure_owner(metadata, current_user)

    cleared = clear_conversation(dataset_id)
    return {"cleared": cleared}

@router.delete("/{dataset_id}")
def remove_dataset(dataset_id: str, current_user: User = Depends(get_current_user)):
    metadata = get_dataset_metadata(dataset_id)
    _ensure_owner(metadata, current_user)

    deleted = delete_dataset(dataset_id)
    if not deleted:
        raise DatasetNotFoundError("Dataset not found or could not be removed.")
    return {"message": "Dataset successfully deleted.", "dataset_id": dataset_id}

@router.get("")
def get_datasets(current_user: User = Depends(get_current_user)):
    return {
        "datasets": list_dataset_metadata(user_id=str(current_user.id))
    }