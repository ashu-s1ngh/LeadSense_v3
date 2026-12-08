import csv
import io
from typing import Iterable

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if text.startswith(FORMULA_PREFIXES):
        return f"'{text}"
    return text


def leads_to_csv(leads: Iterable[object], *, max_rows: int = 1000) -> str:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["ID", "Title", "Author", "Source", "Score", "Status", "URL", "Created At"])

    for idx, lead in enumerate(leads):
        if idx >= max_rows:
            break
        writer.writerow([
            sanitize_csv_cell(getattr(lead, "id", "")),
            sanitize_csv_cell(getattr(lead, "title", "")),
            sanitize_csv_cell(getattr(lead, "author", "")),
            sanitize_csv_cell(getattr(lead, "source", "")),
            sanitize_csv_cell(getattr(lead, "comfort_score", 0)),
            sanitize_csv_cell(getattr(lead, "status", "new")),
            sanitize_csv_cell(getattr(lead, "url", "")),
            sanitize_csv_cell(getattr(lead, "created_at", "")),
        ])

    return output.getvalue()