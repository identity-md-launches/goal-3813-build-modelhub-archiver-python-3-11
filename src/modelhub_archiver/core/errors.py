"""Domain errors shared by the pipeline and its adapters."""


class ArchiverError(Exception):
    """Expected archiver failure."""


class BudgetReached(ArchiverError):
    def __init__(self, budget: str) -> None:
        self.budget = budget
        super().__init__(f"Budget reached: {budget}")


class CliRefusal(ArchiverError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class CidMismatch(ArchiverError):
    """The provider returned a different CID from the bundle builder."""


class AmbiguousOutcome(ArchiverError):
    """A side effect may have happened. Reconcile before retrying."""
