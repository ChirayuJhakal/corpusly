from uuid import UUID


class WorkspaceNameTaken(Exception):
    """A workspace with this name already exists (UNIQUE on workspace_name)."""



class WorkspaceNotFound(Exception):
    """No workspace with this id (or not visible to the caller: still a 404)."""


class DebitContention(Exception):
    """Every serializable attempt lost to a concurrent debit; the client should retry later."""

    def __init__(self, workspace_id: UUID, attempts: int) -> None:
        super().__init__(
            f"workspace {workspace_id}: debit lost to concurrent debits {attempts} times, retry later"
        )
        self.workspace_id = workspace_id
        self.attempts = attempts


class InsufficientFunds(Exception):
    """The workspace's balance is lower than the debit requested."""

    def __init__(self, workspace_id: UUID, balance: int, requested: int) -> None:
        super().__init__(
            f"workspace {workspace_id} has {balance} credits, debit of {requested} requested"
        )
        self.workspace_id = workspace_id
        self.balance = balance
        self.requested = requested
