from uuid import UUID


class WorkspaceNameTaken(Exception):
    """A workspace with this name already exists (UNIQUE on workspace_name)."""


class EmailTaken(Exception):
    """A user with this email already exists (UNIQUE on users.email)."""

    def __init__(self, email: str) -> None:
        super().__init__(f"an account with email {email!r} already exists")
        self.email = email


class IdempotencyKeyReused(Exception):
    """An idempotency key was sent again with a different amount than its first use."""

    def __init__(self, key: str, original_amount: int, requested: int) -> None:
        super().__init__(
            f"idempotency key {key!r} was used for a debit of {original_amount}; "
            f"this request asks for {requested}"
        )
        self.key = key
        self.original_amount = original_amount
        self.requested = requested

class InsufficientFunds(Exception):
    """The workspace's balance is lower than the debit requested."""

    def __init__(self, workspace_id: UUID, balance: int, requested: int) -> None:
        super().__init__(
            f"workspace {workspace_id} has {balance} credits, debit of {requested} requested"
        )
        self.workspace_id = workspace_id
        self.balance = balance
        self.requested = requested


class InvalidToken(Exception):
    """An access token is malformed, wrongly signed, uses another algorithm, or has expired.

    The message says which, for logs. The API must answer every case with the same 401.
    """
