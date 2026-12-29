import logging


class SafeRequestFormatter(logging.Formatter):
    """Only emit server-defined metadata, even when Django attaches an exception."""

    def format(self, record):
        match = getattr(getattr(record, "request", None), "resolver_match", None)
        route = getattr(match, "view_name", None) or "-"
        status = getattr(record, "status_code", "-")
        error = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else "-"
        return f"{record.levelname} {record.name} status={status} route={route} exception={error}"
