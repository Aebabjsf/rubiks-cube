from django.urls import re_path
from .consumers import DuelConsumer

websocket_urlpatterns = [
    re_path(r'^ws/duel/(?P<room_code>[A-Za-z0-9_-]{1,20})/?$', DuelConsumer.as_asgi()),
]
