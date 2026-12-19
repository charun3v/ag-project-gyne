"""Shared input parsing and clinical range validation helpers."""
from datetime import date, datetime
import math
import re


def parse_float_field(raw_val, label, min_val=None, max_val=None, allow_none=True):
    """Parse a floating-point input safely with finiteness and bounds checking."""
    s = '' if raw_val is None else str(raw_val).strip()
    if s == '':
        if allow_none:
            return None, None
        return None, f"{label} is required."
    try:
        val = float(s)
    except (ValueError, TypeError):
        return None, f"{label} must be a valid number (got '{s}')."
    if not math.isfinite(val):
        return None, f"{label} must be a finite valid number (got '{s}')."
    if min_val is not None and val < min_val:
        return None, f"{label} ({val:g}) cannot be less than {min_val:g}."
    if max_val is not None and val > max_val:
        return None, f"{label} ({val:g}) exceeds the clinical limit of {max_val:g}."
    return val, None


def validate_phone_number(raw_phone, label="Phone", allow_empty=False):
    """Validate that a phone number has 7 to 15 numeric digits (no alphabetic characters)."""
    s = '' if raw_phone is None else str(raw_phone).strip()
    if not s:
        if allow_empty:
            return '', None
        return None, f"{label} is required."
    cleaned = re.sub(r'[\s\-\(\)]+', '', s)
    if cleaned.startswith('+'):
        cleaned = cleaned[1:]
    if not cleaned.isdigit() or not (7 <= len(cleaned) <= 15):
        return None, f"{label} must contain 7 to 15 numeric digits (got '{s}')."
    return s, None


def parse_int_field(raw_val, label, min_val=None, max_val=None, allow_none=True):
    """Parse an integer input safely with optional bounds checking."""
    s = '' if raw_val is None else str(raw_val).strip()
    if s == '':
        if allow_none:
            return None, None
        return None, f"{label} is required."
    if '.' in s:
        return None, f"{label} must be a whole number (got '{s}')."
    try:
        val = int(s)
    except (ValueError, TypeError):
        return None, f"{label} must be a whole number (got '{s}')."
    if min_val is not None and val < min_val:
        return None, f"{label} ({val}) cannot be less than {min_val}."
    if max_val is not None and val > max_val:
        return None, f"{label} ({val}) exceeds the limit of {max_val}."
    return val, None


def parse_tristate_bool(raw_val):
    """Convert form tri-state ('1'/'0'/'') to True, False, or None (Not Recorded)."""
    if raw_val is None:
        return None
    if isinstance(raw_val, bool):
        return raw_val
    s = str(raw_val).strip().lower()
    if s in ('1', 'yes', 'true', 'on'):
        return True
    if s in ('0', 'no', 'false'):
        return False
    return None


def validate_date_of_birth(raw_dob):
    """Validate optional DOB string is YYYY-MM-DD, not before 1900, and not in future."""
    if not raw_dob:
        return None, None
    if isinstance(raw_dob, date):
        dob = raw_dob
    else:
        try:
            dob = datetime.strptime(str(raw_dob).strip(), '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return None, "Date of Birth must be a valid date (YYYY-MM-DD)."
    today = date.today()
    if dob > today:
        return None, f"Date of Birth ({dob.strftime('%d-%b-%Y')}) cannot be in the future."
    if dob < date(1900, 1, 1):
        return None, f"Date of Birth ({dob.strftime('%d-%b-%Y')}) cannot be earlier than 01-Jan-1900."
    return dob, None
