"""Capture Python ``warnings`` (notably SQLAlchemy ``SAWarning``) so they are
visible instead of silently printed to stderr and lost.

Background
----------
SQLAlchemy reports problems such as a *cartesian product* in a query by calling
``warnings.warn(..., SAWarning)`` — **not** by raising an exception or emitting a
log record.  As a result such warnings are invisible to:

* **CI** — ``unittest`` does not fail on them unless warnings are escalated to
  errors (the ``ci/run_app_tests.py`` runner does that for the high-signal
  categories).
* **Sentry** — the Flask / SQLAlchemy integrations capture exceptions and query
  spans, never ``warnings``.
* **the logs** — nothing routes the ``warnings`` stream into the logging system,
  and CPython dedupes each warning to once-per-call-site.

``install_warning_capture()`` fixes the runtime side.  Log visibility is
**unconditional** (it works with or without Sentry); Sentry event forwarding is
layered on top when a DSN is configured.
"""

import logging
import warnings
from contextvars import ContextVar
from sqlalchemy.exc import SAWarning

# Categories that are made visible (un-hidden from CPython's default filters and
# exempted from once-per-call-site dedup) and, when Sentry is configured,
# forwarded as events.  These mirror the high-signal categories that the CI
# runner (ci/run_app_tests.py) escalates to build failures: SQLAlchemy notices
# (cartesian joins) and deprecations (e.g. Query.get -> Session.get) that warn of
# API rot before a dependency upgrade breaks at runtime.
_SURFACE_CATEGORIES = (SAWarning, DeprecationWarning, PendingDeprecationWarning)

_installed = False
_report_to_sentry = False
_forwarding_warning = ContextVar('forwarding_warning', default=False)


def install_warning_capture(report_to_sentry=False):
    """Route Python warnings into logging (always) and Sentry (optionally).

    Install the logging hook once and update forwarding each time the app
    initializes Sentry.

    :param report_to_sentry: when true, the high-signal categories
        (``SAWarning``, ``DeprecationWarning``, ``PendingDeprecationWarning`` and
        their subclasses) are also reported to Sentry as ``warning``-level
        events.  Requires ``sentry_sdk`` to already be initialised by the caller.
    """
    global _installed, _report_to_sentry
    _report_to_sentry = report_to_sentry
    if _installed:
        return
    _installed = True

    # Runtime visibility (option 3): send the `warnings` stream through the
    # logging system so warnings reach the app / gunicorn logs instead of bare
    # stderr (which gunicorn may swallow).  This installs logging's showwarning
    # hook, which logs each warning to the `py.warnings` logger at WARNING.
    logging.captureWarnings(True)

    # Surface the high-signal categories: 'always' both un-hides DeprecationWarning
    # (CPython hides it by default outside __main__) and defeats the once-per-site
    # dedup so recurrences keep showing in long-lived web/worker processes.
    # Appended (lowest priority) so a CI 'error' filter still wins and fails the
    # build.
    for category in _SURFACE_CATEGORIES:
        warnings.filterwarnings('always', category=category, append=True)

    # captureWarnings(True) replaced warnings.showwarning with logging's version.
    # Chain ours in front of it so warnings are still logged AND, for SAWarning,
    # also reported to Sentry as events (the SqlalchemyIntegration only captures
    # exceptions and query spans, never `warnings`).
    _chained_showwarning = warnings.showwarning

    def _showwarning(message, category, filename, lineno, file=None, line=None):
        _chained_showwarning(message, category, filename, lineno, file, line)
        if (not _report_to_sentry or _forwarding_warning.get()
                or not issubclass(category, _SURFACE_CATEGORIES)):
            return
        token = _forwarding_warning.set(True)
        try:
            import sentry_sdk
            sentry_sdk.capture_message(
                f'{category.__name__}: {message} ({filename}:{lineno})',
                level='warning',
            )
        except Exception:
            logging.getLogger(__name__).warning("Could not report warning to Sentry",
                                               exc_info=True)
        finally:
            _forwarding_warning.reset(token)

    warnings.showwarning = _showwarning


# vim: ts=4 sw=4 et
