"""Pequenos auxiliares de texto em português."""


def plural(n: int, one: str, many: str) -> str:
    """``plural(1, "webhook expirou", "webhooks expiraram")`` -> ``"1 webhook expirou"``."""
    return f"{n} {one if n == 1 else many}"
