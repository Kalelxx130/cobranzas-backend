from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.auth_routes import router as auth_router
from app.payroll_email_routes import router as payroll_email_router
from app.payroll_routes import router as payroll_router
from app.routes import router

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(
    title="Backend de Gestión de Cobranzas MINSA",
    description="Sistema administrativo con PostgreSQL como fuente principal de datos.",
    version="0.1.0",
)
app.include_router(auth_router)
app.include_router(router)
app.include_router(payroll_router)
app.include_router(payroll_email_router)


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
