import importlib
from logger import setupLoggers

info_logger, error_logger = setupLoggers()



def connect_exchange(exchange_name, public, secret):
    """
    Dynamically import the exchange module and initialize the client.
    """
    # try:
    module = importlib.import_module(f"exchange.{exchange_name.lower()}")
    # print(module)
    ExchangeClass = getattr(module, exchange_name.capitalize())
    # print(ExchangeClass)
    client = ExchangeClass(public, secret)
    # print(self.client)
    return client
    # except Exception as e: