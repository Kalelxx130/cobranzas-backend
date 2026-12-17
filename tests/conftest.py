import pytest
from starlette.requests import Request

from app.main import app
from app.security import ROLE_ADMIN, require_session


@pytest.fixture(autouse=True)
def authenticated_api_requests():
    def test_admin_session(request: Request):
        user = {"username": "test-admin", "role": ROLE_ADMIN}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = test_admin_session
    yield
    app.dependency_overrides.clear()
