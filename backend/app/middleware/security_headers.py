"""Baseline browser security headers for all AirWise API responses."""

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class SecurityHeadersMiddleware:
    """Attach defensive browser headers without changing API response bodies."""

    _BASE_HEADERS = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_https = scope.get("scheme") == "https"

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                additions = [
                    (name, value)
                    for name, value in self._BASE_HEADERS
                    if name not in present
                ]
                # HSTS is meaningful only when the client-facing request is HTTPS.
                if is_https and b"strict-transport-security" not in present:
                    additions.append(
                        (b"strict-transport-security", b"max-age=31536000")
                    )
                message = {**message, "headers": headers + additions}
            await send(message)

        await self.app(scope, receive, send_with_security_headers)
