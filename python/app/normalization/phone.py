"""Phone normalization to E.164 using phonenumbers, preserving originals."""

import phonenumbers


def normalize_phone(raw_phone: str | None, *, default_region: str = "IN") -> str | None:
    """Return E.164 formatted phone number or None if invalid/empty."""
    if not raw_phone:
        return None
    cleaned = raw_phone.strip()
    if not cleaned:
        return None
    try:
        parsed = phonenumbers.parse(cleaned, default_region)
        if not phonenumbers.is_possible_number(parsed):
            return None
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException:
        return None
