from fastapi import FastAPI 
from fastapi.middleware.cors import CORSMiddleware 
from app.core.config import settings 

from app.routes.datasets import router as datasets_router 
from app.routes.auth import router as auth_router
from app.core.exceptions import register_exception_handlers 

app = FastAPI(
    title = "DataLens AI API",
    version = "1.0.0", 
) 

register_exception_handlers(app) 

from app.core.database import Base, engine
from app.models.dataset import Dataset
from app.models.user import User
from app.models.conversation import Conversation, Message

try:
    Base.metadata.create_all(bind=engine)
    from sqlalchemy import text

    with engine.connect() as conn:
        conn.execute(text("ALTER TABLE datasets ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE CASCADE;"))
        conn.execute(text("ALTER TABLE datasets ADD COLUMN IF NOT EXISTS file_content TEXT;"))
        conn.execute(text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE SET NULL;"))
        conn.commit()
except Exception as exc:
    if settings.is_deployed:
        # In production a missing database means logins can't work, so
        # crash the deploy (Render shows it red and emails you) instead of
        # silently running on throwaway file storage.
        raise RuntimeError(
            f"Cannot connect to PostgreSQL. Check DATABASE_URL on Render. Details: {exc}"
        ) from exc
    print(f"[Database] WARNING: PostgreSQL unavailable, using local file storage for development: {exc}")

app.add_middleware(
    CORSMiddleware,
    allow_origins = settings.cors_origins, 
    allow_origin_regex = r"https://.*\.vercel\.app|http://localhost:.*|http://127\.0\.0\.1:.*",
    allow_credentials = True,
    allow_methods = ["*"],
    allow_headers = ["*"],
) 

app.include_router(
    datasets_router,
    prefix = "/api/datasets",
    tags = ["Datasets"], 
) 

app.include_router(
    auth_router,
    prefix = "/api/auth",
    tags = ["Authentication"],
) 

@app.get("/") 
def root() :
    return {
        "message" : "DataLens AI API is running" 
    }


if __name__ == "__main__":
    import os
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port)