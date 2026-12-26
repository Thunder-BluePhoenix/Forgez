def normalize_name(value: str) -> str:
    result = " ".join(value.split())
    if not result:
        raise ValueError("Ledger name is required")
    return result
