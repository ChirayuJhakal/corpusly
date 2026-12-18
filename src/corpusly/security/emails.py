def normalise_email(email: str) -> str:
    """The one email normalisation: the users table and the login rate limit both key on it."""
    return email.strip().lower()
