"""Phone numbers for calls: what we will dial, and how a number is shown.

Calls go to South African numbers only. A wrong country or a premium-rate
number is how a softphone runs up a bill overnight, so both are refused here,
before a call row exists.
"""

from apps.contacts.models import normalise_msisdn

# National prefixes (after the 0) that bill the caller at premium rates.
PREMIUM_PREFIXES = ("90",)


class NumberRefused(ValueError):
    """The number cannot be called. The message is written for the person reading it."""


def to_e164(raw):
    """A South African number as +27XXXXXXXXX, or NumberRefused."""
    digits = normalise_msisdn(raw)
    if not digits:
        raise NumberRefused("There is no phone number to call.")
    if not digits.startswith("27"):
        raise NumberRefused("We can only call South African numbers.")
    national = digits[2:]
    if len(national) != 9:
        raise NumberRefused("That does not look like a full South African phone number.")
    if national.startswith(PREMIUM_PREFIXES):
        raise NumberRefused("That is a premium-rate number, which we do not call.")
    return "+" + digits


def mask(number):
    """+27821234567 as '+27 82 *** 4567': enough to recognise, not enough to dial."""
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    if len(digits) < 7:
        return "***"
    if digits.startswith("27") and len(digits) == 11:
        return f"+27 {digits[2:4]} *** {digits[-4:]}"
    return f"+{digits[:2]} *** {digits[-4:]}"


def local(number):
    """+27821234567 as '082 123 4567', the way people here read a number out."""
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    if digits.startswith("27") and len(digits) == 11:
        national = "0" + digits[2:]
        return f"{national[:3]} {national[3:6]} {national[6:]}"
    return str(number or "")
