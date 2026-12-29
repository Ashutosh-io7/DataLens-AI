from pathlib import Path
from typing import Any
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]

# Keys that must never sign real tokens: the code default, the value from
# .env.example, and empty. Anyone can read these on GitHub.
INSECURE_SECRET_KEYS = {
    "",
    "dev-secret-change-me",
    "your_random_generated_secret_key_here",
}
MIN_SECRET_KEY_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
    )

    app_name: str = "DataLens AI API"
    environment: str = "development"

    cors_origins: list[str] = ["http://localhost:5173"]

    data_dir: Path = BACKEND_DIR / "data"
    database_url: str = "postgresql://postgres:postgres@localhost:5432/datalens_ai" 

    secret_key: str = "dev-secret-change-me" 
    jwt_algorithm: str = "HS256" 
    access_token_expire_minutes: int = 60 * 24 # tokens last 24 hours 
    max_upload_mb: int = 20  # largest CSV/Excel file accepted by /upload

    google_api_key: str = "" 
    gemini_api_key: str = "" 
    llm_model: str = "gemini-3.5-flash-lite" 

    def __init__(self, **values: Any):
        import os
        super().__init__(**values)
        if not self.google_api_key:
            self.google_api_key = self.gemini_api_key or os.getenv("GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY", "")
        self._check_secret_key()

    def _check_secret_key(self) -> None:
        """Refuses to start a deployed server with a guessable JWT secret.
        On a laptop it only warns, so local development stays easy."""
        import os
        is_weak = (
            self.secret_key in INSECURE_SECRET_KEYS
            or len(self.secret_key) < MIN_SECRET_KEY_LENGTH
        )
        if not is_weak:
            return

        is_deployed = self.is_deployed
        message = (
            "SECRET_KEY is missing, a known default, or shorter than "
            f"{MIN_SECRET_KEY_LENGTH} characters. Anyone could forge login tokens. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )
        if is_deployed:
            raise RuntimeError(message)
        print(f"[Config] WARNING: {message}") 


    @property
    def is_deployed(self) -> bool:
        """True on Render (it sets RENDER automatically) or when
        ENVIRONMENT=production. Used to be strict in production but
        forgiving on a developer's laptop."""
        import os
        return self.environment.lower() == "production" or bool(os.getenv("RENDER"))

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def metadata_dir(self) -> Path:
        return self.data_dir / "metadata"

    @property
    def conversations_dir(self) -> Path:
        return self.data_dir / "conversations"


settings = Settings()