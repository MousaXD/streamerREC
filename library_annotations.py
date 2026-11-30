"""Small, validated user-owned library labels shared by editing and recovery."""
import unicodedata


def normalize_labels(values):
    if not isinstance(values, list) or len(values) > 20:
        raise ValueError("At most 20 labels per field")
    labels = []
    seen = set()
    for value in values:
        if not isinstance(value, str) or any(unicodedata.category(c).startswith('C') for c in value):
            raise ValueError("Labels must be plain text")
        label = value.strip()
        if not 1 <= len(label) <= 64:
            raise ValueError("Labels must contain 1–64 characters")
        if label.casefold() not in seen:
            labels.append(label)
            seen.add(label.casefold())
    return labels
