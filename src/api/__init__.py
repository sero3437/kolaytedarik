# "src.api" paketinden FastAPI uygulama fabrikasını dışa aktarır.
from src.api.app import create_app

__all__ = ["create_app"]
