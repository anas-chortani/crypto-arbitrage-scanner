import logging

def setupLoggers():
    info_logger = logging.getLogger('info_logger')
    info_logger.setLevel(logging.INFO)

    info_handler = logging.FileHandler('logs/info.log')
    info_handler.setLevel(logging.INFO)
    info_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    if not info_logger.hasHandlers():
        info_logger.addHandler(info_handler)

    error_logger = logging.getLogger('error_logger')
    error_logger.setLevel(logging.ERROR)

    error_handler = logging.FileHandler('logs/error.log')
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    if not error_logger.hasHandlers():
        error_logger.addHandler(error_handler)

    return info_logger, error_logger