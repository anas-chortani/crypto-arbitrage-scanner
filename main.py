from utils.data_types import *
from perp_hedger import Hedger
from logger import setupLoggers
from utils.config_loader import load_config_sync

info_logger, error_logger = setupLoggers()

config = load_config_sync()
bot = Hedger(config)
try:
    bot.run()
except Exception as e:
    error_logger.error(f"error: {e}")