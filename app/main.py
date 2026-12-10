from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.compiler import RuleCompiler
from app.pipeline import process_event
from app.session import SessionManager
from app.validation import ValidationError, parse_and_validate_event


def create_app(compiler: RuleCompiler | None = None) -> FastAPI:
    app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)
    rule_compiler = compiler if compiler is not None else RuleCompiler()
    manager = SessionManager(
        processor=process_event,
        compiler_fn=rule_compiler.compile_ruleset,
    )
    app.state.session_manager = manager
    app.state.compiler = rule_compiler

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse(status_code=200, content={"status": "ok"})

    @app.post("/decide")
    async def decide(request: Request) -> JSONResponse:
        raw = await request.body()
        try:
            payload = parse_and_validate_event(raw)
            session = manager.get_or_create_for_event(payload)
            status, body = await session.submit(payload)
            return JSONResponse(status_code=status, content=body)
        except ValidationError as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.code})
        except Exception:
            # Safety net: Problem Statement §5.1 forbids unhandled 500s.
            return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    return app


app = create_app()
