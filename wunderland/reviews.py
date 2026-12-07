"""Written reviews on a rating: the text rules shared by the web store and the JSON API."""

# Product rule: 2,000 Unicode code points after trimming, not UTF-8 bytes.
MAX_REVIEW_LENGTH = 2000


def normalize_text(value):
    """Clean a review's text, or None for empty text; raise ValueError when it isn't allowed.

    Line endings become LF, leading and trailing whitespace goes, and internal line
    breaks stay. NUL and unpaired surrogates would not survive UTF-8 and are refused.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("review text must be a string")
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError("review text contains an unpaired surrogate")
    if '\x00' in value:
        raise ValueError("review text contains a NUL")
    text = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text:
        return None
    if len(text) > MAX_REVIEW_LENGTH:
        raise ValueError(f"review text is longer than {MAX_REVIEW_LENGTH} characters")
    return text
