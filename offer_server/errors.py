"""Application errors with safe, user-facing messages."""


class APIError(Exception):
    def __init__(self, status, message, code="request_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def require(condition, status, message, code="request_error"):
    if not condition:
        raise APIError(status, message, code)
