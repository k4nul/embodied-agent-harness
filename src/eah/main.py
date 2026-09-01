"""ASGI import target."""

from eah.api import create_app
from eah.config import load_settings
from eah.logging import configure_logging

settings = load_settings()
configure_logging(settings.log_level, settings.json_logging)
app = create_app(settings)

__all__ = ["app", "create_app"]
