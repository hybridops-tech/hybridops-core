"""Continuity contract failure classification."""

from hyops.authority.models import AuthorityDenial


class ContractFailure(ValueError):
    def __init__(
        self,
        reason_code: str,
        result: str,
        *,
        authority_denial: AuthorityDenial | None = None,
    ) -> None:
        super().__init__(result)
        self.reason_code = reason_code
        self.result = result
        self.authority_denial = authority_denial


class PostconditionFailed(RuntimeError):
    """The adapter applied its change but could not verify the required result."""


class TerminalPersistenceError(RuntimeError):
    """Raised when a claimed operation cannot publish terminal evidence."""
