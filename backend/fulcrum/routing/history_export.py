import csv
import io

from fulcrum.storage.routing_history import RequestPage, RequestSummary, RoutingHistoryStore


def export_history(store: RoutingHistoryStore, page: RequestPage, format: str, filters: dict):
    """Stream the filtered history through the existing keyset paginator."""
    output = io.StringIO()
    csv_writer = csv.writer(output)
    if format == "csv":
        csv_writer.writerow(RequestSummary.model_fields)
        yield output.getvalue()
    else:
        yield "["
    first = True
    while True:
        for row in page.items:
            if format == "csv":
                output.seek(0)
                output.truncate()
                cells = row.model_dump(mode="json").values()
                csv_writer.writerow([
                    "'" + value if isinstance(value, str) and (
                        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))
                    ) else value
                    for value in cells
                ])
                yield output.getvalue()
            else:
                yield ("\n" if first else ",\n") + row.model_dump_json()
                first = False
        if page.next_cursor is None:
            break
        page = store.list_requests(limit=100, before=page.next_cursor, **filters)
    if format == "json":
        yield "\n]\n"
