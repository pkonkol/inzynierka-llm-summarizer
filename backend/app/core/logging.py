import logging

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from .config import settings

log = structlog.get_logger(__name__)

# Third-party loggers that drown out our own output at DEBUG.
_QUIET_IN_DEBUG = [
    "pymongo",
    "httpcore",
    "httpx",
    "openai._base_client",
    "urllib3",
    "asyncio",
    "trafilatura",
]


def _secret_values() -> list[str]:
    values = []
    for secret in (
        settings.gemini_api_key,
        settings.openrouter_api_key,
        settings.auth_secret,
        settings.jwt_secret,
        *settings.reviewer_secrets.values(),
    ):
        if secret is None:
            continue
        value = secret.get_secret_value()
        if value:  # an empty secret would match every string and blank the whole log line
            values.append(value)
    return values


def _redact_secrets(secrets: list[str]) -> Processor:
    def processor(_logger: WrappedLogger, _name: str, event_dict: EventDict) -> EventDict:
        for key, value in event_dict.items():
            if not isinstance(value, str):
                continue
            for secret in secrets:
                value = value.replace(secret, "***")
            event_dict[key] = value
        return event_dict

    return processor


# Cloud Logging keys off `severity` for the level and `message` for the summary line;
# every other key lands in jsonPayload and becomes filterable.
def _rename_for_cloud_logging(
    _logger: WrappedLogger, _name: str, event_dict: EventDict
) -> EventDict:
    event_dict["severity"] = event_dict.pop("level").upper()
    event_dict["message"] = event_dict.pop("event")
    event_dict["git_sha"] = settings.git_sha
    return event_dict


# Colour carries meaning in dev output: correlation keys, identity of the model call, and
# measurements each get their own hue, so a line is scannable without reading the keys.
_FIELD_COLOURS = {
    "job_id": structlog.dev.MAGENTA,
    "request_id": structlog.dev.MAGENTA,
    "url": structlog.dev.BLUE,
    "provider": structlog.dev.CYAN,
    "model": structlog.dev.CYAN,
    "mode": structlog.dev.CYAN,
    "duration_ms": structlog.dev.YELLOW,
    "token_usage": structlog.dev.YELLOW,
    "status": structlog.dev.GREEN,
}


def _console_renderer() -> structlog.dev.ConsoleRenderer:
    # structlog ships debug and info in the same green, and error and critical in the same
    # red, which defeats the point of colouring the level at all.
    levels = structlog.dev.ConsoleRenderer.get_default_level_styles()
    levels["debug"] = structlog.dev.CYAN
    levels["critical"] = structlog.dev.MAGENTA

    # rich is a transitive dep of deepeval; structlog auto-detects it and switches its
    # exception pretty-printer to RichTracebackFormatter, which by default dumps every
    # frame's full locals — unreadable for deep asyncio/threading stacks. Trim it down.
    renderer = structlog.dev.ConsoleRenderer(
        level_styles=levels,
        exception_formatter=structlog.dev.RichTracebackFormatter(show_locals=False, max_frames=10),
    )

    named = [
        structlog.dev.Column(
            key,
            structlog.dev.KeyValueColumnFormatter(
                key_style=structlog.dev.DIM,
                value_style=colour,
                reset_style=structlog.dev.RESET_ALL,
                value_repr=str,
            ),
        )
        for key, colour in _FIELD_COLOURS.items()
    ]

    # The column with an empty key is structlog's catch-all and has to stay last. Building
    # on top of renderer.columns rather than rebuilding the default layout by hand keeps
    # timestamp/level/event rendering owned by structlog.
    catch_all = [c for c in renderer.columns if c.key == ""]
    keyed = [c for c in renderer.columns if c.key != ""]
    renderer.columns = [*keyed, *named, *catch_all]
    return renderer


def setup_logging() -> None:
    level = logging.DEBUG if settings.debug else logging.INFO
    to_json = settings.log_format == "json"

    # Applied to structlog calls and to stdlib records from third-party libraries alike,
    # so uvicorn and pymongo end up in the same format as our own events.
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
    ]

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )

    redact = _redact_secrets(_secret_values())

    if to_json:
        render = [
            structlog.processors.format_exc_info,
            redact,
            _rename_for_cloud_logging,
            structlog.processors.JSONRenderer(),
        ]
    else:
        render = [redact, _console_renderer()]

    handler = logging.StreamHandler()
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, *render],
        )
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)

    if settings.log_file:
        # Plain-text, no ANSI colors and no Rich tracebacks — kept greppable/pasteable
        # without needing to copy from the terminal.
        file_handler = logging.FileHandler(settings.log_file)
        file_handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                foreign_pre_chain=shared,
                processors=[
                    structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                    structlog.dev.ConsoleRenderer(colors=False),
                ],
            )
        )
        root.addHandler(file_handler)

    root.setLevel(level)

    # uvicorn installs its own handlers and sets propagate=False, so without this its
    # startup and access lines bypass everything above and reach Cloud Logging as
    # unstructured text with no severity — while ours arrive as JSON.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    if settings.debug:
        for name in _QUIET_IN_DEBUG:
            logging.getLogger(name).setLevel(logging.WARNING)

    log.info(
        "logging initialised",
        level=logging.getLevelName(level),
        format=settings.log_format,
        log_file=settings.log_file or None,
    )
