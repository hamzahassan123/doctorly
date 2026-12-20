import asyncio
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy.engine import make_url
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from doctorly.api.routes.health import router as health_router
from doctorly.api.routes.appointments import router as appointments_router
from doctorly.api.routes.auth import router as auth_router
from doctorly.api.routes.chat import router as chat_router
from doctorly.api.routes.doctors import router as doctors_router
from doctorly.api.routes.staff import router as staff_router
from doctorly.api.routes.preferences import router as preferences_router
from doctorly.core.config import configure_langsmith, configure_logging, get_settings
from doctorly.agents.graph import build_patient_support_graph
from doctorly.services.embeddings import get_embedding_service


def _warm_embedding_model() -> None:
    try:
        get_embedding_service()
    except Exception:  # noqa: BLE001 - startup must not fail on this
        logging.getLogger(__name__).exception("Embedding model warm-up failed")


def create_app() -> FastAPI:
    configure_logging()
    configure_langsmith()
    settings = get_settings()
    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.otel_service_name})
    )
    if settings.otel_exporter_otlp_endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint)
            )
        )
    trace.set_tracer_provider(provider)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database_url = make_url(settings.database_url)
        if database_url.drivername.startswith("postgresql"):
            checkpoint_url = database_url.set(drivername="postgresql").render_as_string(
                hide_password=False
            )
        else:
            raise RuntimeError("LangGraph checkpointing requires PostgreSQL")
        # Load the embedding model in the background so the first knowledge
        # question does not wait for it; a failure here is only logged (the
        # search tool loads it again on demand).
        warmup = asyncio.create_task(asyncio.to_thread(_warm_embedding_model))
        async with AsyncPostgresSaver.from_conn_string(checkpoint_url) as checkpointer:
            await checkpointer.aget_tuple(
                {"configurable": {"thread_id": "__doctorly_schema_check__"}}
            )
            app.state.patient_support_graph = build_patient_support_graph(
                checkpointer=checkpointer
            )
            yield
        warmup.cancel()

    app = FastAPI(title="Doctorly API", lifespan=lifespan)
    cors_origins = [
        origin.strip()
        for origin in settings.cors_origins.split(",")
        if origin.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(chat_router)
    app.include_router(doctors_router)
    app.include_router(appointments_router)
    app.include_router(staff_router)
    app.include_router(preferences_router)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    return app


app = create_app()
