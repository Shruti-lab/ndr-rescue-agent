"""Dellivery NDR Rescue Agent."""


def main() -> None:
    """Console entry point: serve the API on the configured (non-wildcard) bind host."""
    import uvicorn

    from .config import get_settings

    settings = get_settings()
    uvicorn.run("ndr_rescue_agent.main:create_app", factory=True, host=settings.bind_host, port=settings.port)
