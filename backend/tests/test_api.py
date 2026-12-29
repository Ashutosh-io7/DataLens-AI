from fastapi import status


class TestApiEndpoints:
    """Integration tests for FastAPI endpoints, routing, and request validation."""

    def test_root_endpoint(self, client):
        response = client.get("/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "message" in data
        assert "DataLens AI API" in data["message"]

    def test_health_check_endpoint(self, client):
        response = client.get("/api/datasets/health")
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_503_SERVICE_UNAVAILABLE)
        data = response.json()
        assert "database" in data
        assert "llm_configured" in data

    def test_auth_signup_validation_invalid_email(self, client):
        response = client.post(
            "/api/auth/signup",
            json={"email": "not-a-valid-email", "password": "validPassword123"},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_auth_signup_validation_short_password(self, client):
        response = client.post(
            "/api/auth/signup",
            json={"email": "test@datalens.ai", "password": "123"},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_auth_me_requires_token(self, client):
        response = client.get("/api/auth/me")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_auth_me_rejects_invalid_token(self, client):
        response = client.get(
            "/api/auth/me",
            headers={"Authorization": "Bearer invalid.fake.token"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_upload_rejects_oversized_file(self, client, monkeypatch):
        import uuid
        from types import SimpleNamespace
        from main import app
        from app.core.config import settings
        from app.core.security import get_current_user

        monkeypatch.setattr(settings, "max_upload_mb", 1)
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid.uuid4())
        try:
            big_csv = b"a,b\n" + b"1,2\n" * 300_000  # about 1.2 MB
            response = client.post(
                "/api/datasets/upload",
                files={"file": ("big.csv", big_csv, "text/csv")},
            )
        finally:
            app.dependency_overrides.pop(get_current_user, None)

        assert response.status_code == 413
        assert "too large" in response.json()["detail"].lower()

    def test_health_returns_503_when_database_is_down(self, client, monkeypatch):
        import app.routes.datasets as datasets_routes

        def broken_session():
            raise RuntimeError("database is down")

        monkeypatch.setattr(datasets_routes, "SessionLocal", broken_session)
        response = client.get("/api/datasets/health")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["database"] == "disconnected"
