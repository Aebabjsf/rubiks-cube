import os
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
django_asgi_app = get_asgi_application()

from django.conf import settings
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
from channels.auth import AuthMiddlewareStack
import duels.routing

allowed_ws_origins = list(getattr(settings, 'CORS_ALLOWED_ORIGINS', []))
for host in getattr(settings, 'ALLOWED_HOSTS', []):
    if host and host != '*':
        allowed_ws_origins.extend([f'http://{host}', f'https://{host}'])

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": OriginValidator(
        AuthMiddlewareStack(
            URLRouter(
                duels.routing.websocket_urlpatterns
            )
        ),
        allowed_ws_origins or ['*'],
    ),
})
