from uuid import UUID


def balance_key(workspace_id: UUID) -> str:
    return f"balance:{workspace_id}"

def get_rate_limit_email_key(email: str) -> str:
    return f"login:fail:email:{email}"

def get_rate_limit_ip_key(ip: str) -> str:
    return f"login:fail:ip:{ip}"