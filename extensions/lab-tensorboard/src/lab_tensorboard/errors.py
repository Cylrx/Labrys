"""Actionable errors with exit codes matching the Labrys command contract."""

from __future__ import annotations

from typing import Any


class LabTensorBoardError(Exception):
    """Report an operational failure with a stable process exit code.

    Exit codes align with Labrys:
      2   invalid CLI arguments or options
      3   session or authorization failure
      4   operational or configuration failure
      8   unexpected internal failure
      130 interrupted by user
    """

    def __init__(
        self,
        message: str,
        code: int = 4,
        *,
        target: dict[str, Any] | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.target = target
        self.data = data
