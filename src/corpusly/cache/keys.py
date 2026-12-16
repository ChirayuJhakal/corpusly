from uuid import UUID


def balance_key(workspace_id: UUID) -> str:
    return f"balance:{workspace_id}"