import logging

from engine.api.app import create_app
from engine.config import get_settings

logging.basicConfig(
    level=get_settings().log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
app = create_app()
