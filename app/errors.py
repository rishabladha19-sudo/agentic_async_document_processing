class AppError(Exception):
    code = "app_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class RetryableJobError(AppError):
    code = "retryable_error"


class NonRetryableJobError(AppError):
    code = "non_retryable_error"


class MalformedDocumentError(NonRetryableJobError):
    code = "malformed_document"


class TokenBudgetExceededError(NonRetryableJobError):
    code = "token_budget_exceeded"


class ValidationError(NonRetryableJobError):
    code = "validation_error"
