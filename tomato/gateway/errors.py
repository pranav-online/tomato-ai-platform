class ApiError(Exception):
    """An error returned to the client in OpenAI's error shape."""

    def __init__(self, status: int, message: str, type_: str, code: str, headers: dict | None = None, param=None):
        super().__init__(message)
        self.status, self.message, self.type, self.code = status, message, type_, code
        self.headers, self.param = headers or {}, param

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "param": self.param, "code": self.code}}


def bad_request(message: str, code: str = "invalid_request", param=None) -> ApiError:
    return ApiError(400, message, "invalid_request_error", code, param=param)


class ProviderError(Exception):
    """One failed provider attempt. `kind` decides what the router does next."""

    def __init__(self, kind: str, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.kind, self.message, self.status, self.retry_after = kind, message, status, retry_after

    # rate_limit: next model. server/timeout/connect: provider is unhealthy. auth: misconfigured. bad_request: maybe our input.
    @property
    def counts_for_breaker(self) -> bool:
        return self.kind in {"server", "timeout", "connect", "auth"}

    @property
    def retry_same(self) -> bool:
        return self.kind in {"server", "connect"}
