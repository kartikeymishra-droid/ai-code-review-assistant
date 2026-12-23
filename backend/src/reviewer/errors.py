"""The two kinds of failure the job layer distinguishes."""


class ReviewError(Exception):
    """Messages must be safe to store and show: no response bodies, code or secrets."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TransientError(ReviewError):
    """Worth trying again later."""

    def __init__(self, code: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(code, message)
        self.retry_after = retry_after


class PermanentError(ReviewError):
    """Trying again without a change would fail the same way."""


class RejectedByGitHub(PermanentError):
    """HTTP 422: the request was understood and refused, so nothing was created."""
