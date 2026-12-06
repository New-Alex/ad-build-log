"""Task card progress: the share of finished items and its label.

Sample module for AD Build Log. The data is made up.
"""


def done_fraction(done, total):
    """Share of finished items from 0.0 to 1.0, or None when there are no items."""
    if total == 0:
        return None
    return done / total


def progress_label(fraction):
    """Card label: '0%'…'100%', or 'no data' when there is no value."""
    if not fraction:
        return "no data"
    return f"{round(fraction * 100)}%"
