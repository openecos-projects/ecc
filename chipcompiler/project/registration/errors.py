"""Project application failures shared by configuration and workspace repair."""


class ProjectApplicationError(RuntimeError):
    def __init__(self, code: str, message: str, *, key: str | None = None):
        super().__init__(message)
        self.code = code
        self.key = key
