import orjson
from starlette.responses import Response


class GatewayError(Exception):
    """An error the client sees, in OpenAI's shape."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        type_: str = "invalid_request_error",
        param: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status, self.code, self.headers = status, code, headers or {}
        self.body = {"error": {"message": message, "type": type_, "param": param, "code": code}}

    def response(self, headers: dict[str, str]) -> Response:
        return Response(
            orjson.dumps(self.body),
            self.status,
            {**headers, **self.headers},
            media_type="application/json",
        )


def bad_request(message: str, param: str | None = None) -> GatewayError:
    return GatewayError(400, "invalid_request", message, param=param)


def internal_error() -> GatewayError:
    return GatewayError(500, "internal_error", "Internal error", "server_error")
