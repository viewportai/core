"""The Viewport error model (FOUNDATIONS section 6).

Exceptions mean "you used it wrong" or "the world broke". Outcomes (a failed match, an over-budget run) are values.
Every Viewport package subclasses these, so ``isinstance(err, ViewportError)`` works across packages.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

__all__ = ["DOCS_BASE", "SpecError", "SpecIssue", "ViewportError", "format_issue"]

DOCS_BASE = "https://docs.getviewport.com/errors/"


class ViewportError(Exception):
    """Base class of every Viewport error. ``code`` is stable API, the message is for humans."""

    code: str
    details: Mapping[str, object] | None
    docs_url: str

    def __init__(self, code: str, message: str, *, details: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details
        self.docs_url = f"{DOCS_BASE}{code}"

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else ""


@dataclass(frozen=True, slots=True)
class SpecIssue:
    """One problem in an authored document: where it is and what is wrong."""

    path: str
    """Dotted/bracket path inside the document, ``expect.tools.calls[0].args``. Empty string for the root."""
    code: str
    """Stable reason code, e.g. ``unknown_key``, ``type``, ``required``, ``regex_invalid``."""
    message: str
    suggestion: str | None = None
    """A did-you-mean candidate, e.g. for a misspelled key."""
    file: str | None = None
    line: int | None = None
    """1-based."""
    column: int | None = None
    """1-based, in Unicode code points."""

    def with_location(
        self, *, file: str | None = None, line: int | None = None, column: int | None = None
    ) -> SpecIssue:
        return replace(self, file=file if file is not None else self.file, line=line, column=column)


def format_issue(issue: SpecIssue) -> str:
    """``file:line:column path: message. Did you mean "x"?``"""
    where = ""
    if issue.file is not None:
        where = issue.file
        if issue.line is not None:
            where += f":{issue.line}" + (f":{issue.column}" if issue.column is not None else "")
        where += " "
    hint = f'. Did you mean "{issue.suggestion}"?' if issue.suggestion is not None else ""
    return f"{where}{issue.path or '(root)'}: {issue.message}{hint}"


def _format_issues(issues: Sequence[SpecIssue], subject: str | None) -> str:
    lines = [format_issue(i) for i in issues]
    if len(lines) == 1 and subject is None:
        return lines[0]
    head = f"{subject or 'document'} is invalid ({len(issues)} issue{'' if len(issues) == 1 else 's'})"
    return "\n".join([head, *(f"  {line}" for line in lines)])


class SpecError(ViewportError):
    """An authored document (a matcher, a case, a policy, YAML) is invalid. Carries every issue found."""

    issues: list[SpecIssue]

    def __init__(
        self,
        issues: Sequence[SpecIssue],
        *,
        code: str = "core.spec_invalid",
        subject: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(code, _format_issues(issues, subject), details=details)
        self.issues = list(issues)
