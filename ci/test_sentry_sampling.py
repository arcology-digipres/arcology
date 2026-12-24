"""
Sentry performance tracing must keep human request latency at full fidelity
while refusing to spend the span quota on machine-to-machine polling.

Background: over one billing cycle the three polling endpoints below emitted
96.2% of all spans (the worker poll loop alone was 91.7%), exhausting a 5M/month
span quota roughly ten days early -- every month.  Human traffic, the part
actually worth tracing, was under 4%.

Covers:
  * polling endpoints and static assets sample at 0.0;
  * the browser UI pollers sample at a low-but-nonzero rate, so their queries
    stay visible for latency without scaling with open tabs;
  * everything else keeps the full default rate, including db spans;
  * the sampler matches on the WSGI path, not the dotted transaction name;
  * the rates are configurable, and profiling defaults off.

Run:
    SQLALCHEMY_DATABASE_URI=sqlite:///:memory: SECRET_KEY=test WORKER_API_KEY=test \\
        python -m unittest ci.test_sentry_sampling -v
"""

import os
import sys
import unittest
import warnings
from contextlib import nullcontext
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-sentry-sampling-test-key')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')


def _ctx(path):
    """A sampling_context shaped like the one the WSGI integration passes."""
    return {'wsgi_environ': {'PATH_INFO': path}}


class TestTracesSampler(unittest.TestCase):

    def setUp(self):
        from myapp.app import build_traces_sampler
        self.sampler = build_traces_sampler({})

    def test_paths_with_nothing_to_measure_are_never_traced(self):
        """A bare `SELECT 1` healthcheck and static files have no query to watch."""
        for path in ('/api/health',
                     '/static/css/site.css',
                     '/static/js/site.js'):
            with self.subTest(path=path):
                self.assertEqual(self.sampler(_ctx(path)), 0.0)

    def test_poll_endpoints_are_sampled_thinly_not_dropped(self):
        """These do real DB work, and run tens of thousands of times a day.

        A query regression on the poll loop is expensive precisely because of
        that frequency, so keep a thin sample rather than going blind.
        """
        for path in ('/api/analysis/pending',
                     '/api/analysis/reset-stale'):
            with self.subTest(path=path):
                rate = self.sampler(_ctx(path))
                self.assertGreater(rate, 0.0, 'poll latency must stay visible')
                self.assertLessEqual(
                    rate, 0.05,
                    'poll volume is ~51k/day; a high rate re-floods the quota')

    def test_untraced_paths_ignore_the_poll_rate(self):
        """Raising the poll rate must not start tracing healthcheck/static."""
        from myapp.app import build_traces_sampler
        sampler = build_traces_sampler({'SENTRY_POLL_TRACES_SAMPLE_RATE': 1.0})
        self.assertEqual(sampler(_ctx('/api/health')), 0.0)
        self.assertEqual(sampler(_ctx('/static/css/site.css')), 0.0)
        self.assertEqual(sampler(_ctx('/api/analysis/pending')), 1.0)

    def test_ui_pollers_are_sampled_not_dropped(self):
        """Kept visible for latency, but capped so open tabs can't dominate."""
        for path in ('/stats.json',
                     '/analysis/queue/status.json',
                     '/analysis/0123456789abcdef/status.json',
                     '/artefacts/0123456789abcdef/analysis-status.json',
                     '/hashdb/status.json'):
            with self.subTest(path=path):
                rate = self.sampler(_ctx(path))
                self.assertGreater(rate, 0.0, 'UI poller latency must stay visible')
                self.assertLess(rate, 1.0, 'UI pollers must not scale with open tabs')

    def test_human_traffic_keeps_full_fidelity(self):
        """Everything a person actually waits on, incl. its db spans."""
        for path in ('/',
                     '/items/',
                     '/artefacts/0123456789abcdef',
                     '/artefacts/0123456789abcdef/viewer',
                     '/search?q=acorn',
                     '/analysis/queue',
                     '/api/analysis/123',
                     '/api/artefacts/0123456789abcdef'):
            with self.subTest(path=path):
                self.assertEqual(self.sampler(_ctx(path)), 1.0)

    def test_api_analysis_detail_is_not_caught_by_the_pending_prefix(self):
        """/api/analysis/<id> must survive the /api/analysis/pending prefix."""
        self.assertLess(self.sampler(_ctx('/api/analysis/pending')), 1.0)
        self.assertEqual(self.sampler(_ctx('/api/analysis/123')), 1.0)
        self.assertEqual(self.sampler(_ctx('/api/analyses')), 1.0)

    def test_matches_wsgi_path_not_dotted_transaction_name(self):
        """Regression guard for the way this is easiest to get wrong.

        The Sentry UI shows 'myapp_blueprints_api.get_pending_analyses', but
        that name is assigned *after* sampling.  A sampler written against it
        would pass review, ship, and silently change nothing.
        """
        dotted = {'transaction_context':
                  {'name': 'myapp_blueprints_api.get_pending_analyses'}}
        # No wsgi_environ at all: must not blow up, and must not match.
        self.assertEqual(self.sampler(dotted), 1.0)
        self.assertEqual(self.sampler({}), 1.0)

    def test_real_sentry_wsgi_integration_passes_path_to_sampler(self):
        import sentry_sdk
        from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
        from sentry_sdk.transport import Transport
        from werkzeug.test import Client
        from werkzeug.wrappers import Response

        class DiscardTransport(Transport):
            def capture_envelope(self, envelope):
                pass

        sampling = []

        def record_rate(context):
            path = context.get('wsgi_environ', {}).get('PATH_INFO')
            rate = self.sampler(context)
            sampling.append((path, rate))
            return rate

        sentry_client = sentry_sdk.Client(
            dsn='https://public@example.invalid/1', transport=DiscardTransport,
            default_integrations=False, auto_enabling_integrations=False,
            traces_sampler=record_rate,
        )
        try:
            with sentry_sdk.isolation_scope() as scope:
                scope.set_client(sentry_client)
                client = Client(SentryWsgiMiddleware(Response('OK')))
                for path in ('/api/health', '/api/analysis/pending',
                             '/analysis/queue/status.json', '/search'):
                    self.assertEqual(client.get(path).status_code, 200)
        finally:
            sentry_client.close()
        self.assertEqual(sampling, [
            ('/api/health', 0.0), ('/api/analysis/pending', 0.01),
            ('/analysis/queue/status.json', 0.05), ('/search', 1.0),
        ])

    def test_rates_are_configurable(self):
        from myapp.app import build_traces_sampler
        sampler = build_traces_sampler({
            'SENTRY_TRACES_SAMPLE_RATE': 0.5,
            'SENTRY_POLL_TRACES_SAMPLE_RATE': 0.001,
            'SENTRY_UI_POLL_TRACES_SAMPLE_RATE': 0.25,
        })
        self.assertEqual(sampler(_ctx('/api/analysis/pending')), 0.001)
        self.assertEqual(sampler(_ctx('/stats.json')), 0.25)
        self.assertEqual(sampler(_ctx('/artefacts/abc')), 0.5)
        self.assertEqual(sampler(_ctx('/api/health')), 0.0)

    def test_new_rate_keys_are_env_overridable(self):
        """The typed env loader must know about the new float keys."""
        from myapp import app as app_module
        for key in ('SENTRY_POLL_TRACES_SAMPLE_RATE',
                    'SENTRY_UI_POLL_TRACES_SAMPLE_RATE'):
            with self.subTest(key=key):
                self.assertIn(key, app_module._ENV_FLOAT_KEYS)

    def test_worker_override_keys_use_one_spelling(self):
        """The web app must not register keys the worker doesn't read.

        The two halves once spelled these in opposite orders
        (WORKER_SENTRY_DSN vs SENTRY_WORKER_DSN), leaving three keys that were
        loaded into app.config and then consulted by nothing.
        """
        from myapp import app as app_module
        registered = set()
        for group in ('_ENV_STR_KEYS', '_ENV_BOOL_KEYS', '_ENV_INT_KEYS',
                      '_ENV_FLOAT_KEYS', '_ENV_JSON_KEYS', '_ENV_BYTE_SIZE_KEYS'):
            registered.update(getattr(app_module, group))
        stale = {k for k in registered if k.startswith('WORKER_SENTRY_')}
        self.assertFalse(
            stale, f'dead worker Sentry keys registered by the web app: {sorted(stale)}')


class TestSentryInitWiring(unittest.TestCase):
    """The sampler is only worth anything if init() actually receives it."""

    def _captured_init_kwargs(self, **env):
        import sentry_sdk
        from myapp.app import create_app

        with mock.patch.dict(os.environ, {key: str(value) for key, value in env.items()}):
            with mock.patch.object(sentry_sdk, 'init') as init:
                create_app()
        return init.call_args.kwargs

    def test_init_uses_sampler_and_disables_profiling(self):
        kwargs = self._captured_init_kwargs(
            SENTRY_DSN='https://public@example.ingest.sentry.io/1')

        # A flat rate alongside a sampler is ambiguous; the sampler must be the
        # only trace-sampling input.
        self.assertNotIn('traces_sample_rate', kwargs)
        self.assertIn('traces_sampler', kwargs)

        sampler = kwargs['traces_sampler']
        self.assertEqual(sampler(_ctx('/api/health')), 0.0)
        self.assertEqual(sampler(_ctx('/api/analysis/pending')), 0.01)
        self.assertEqual(sampler(_ctx('/artefacts/abc')), 1.0)

        # Profiling bills against a separate, previously-exhausted quota.
        self.assertEqual(kwargs['profile_lifecycle'], 'trace')
        self.assertEqual(kwargs['profile_session_sample_rate'], 0.0)

    def test_profiling_can_be_re_enabled_explicitly(self):
        kwargs = self._captured_init_kwargs(
            SENTRY_DSN='https://public@example.ingest.sentry.io/1',
            SENTRY_PROFILES_SAMPLE_RATE='0.1')
        self.assertEqual(kwargs['profile_session_sample_rate'], 0.1)

    def test_send_default_pii_defaults_on_and_is_overridable(self):
        dsn = 'https://public@example.ingest.sentry.io/1'
        self.assertIs(
            self._captured_init_kwargs(SENTRY_DSN=dsn)['data_collection']['user_info'], True)
        for value in ('false', 'ture'):
            with self.subTest(value=value):
                collection = self._captured_init_kwargs(
                    SENTRY_DSN=dsn, SENTRY_SEND_DEFAULT_PII=value)['data_collection']
                self.assertFalse(collection['user_info'])
                self.assertFalse(collection['database_query_data'])
                self.assertEqual(collection['http_bodies'], [])
                self.assertEqual(collection['cookies']['mode'], 'off')

    def test_web_starts_when_sentry_init_fails(self):
        import sentry_sdk
        from myapp.app import create_app
        with mock.patch.dict(os.environ, {'SENTRY_DSN': 'https://public@example.invalid/1'}):
            with mock.patch.object(sentry_sdk, 'init', side_effect=RuntimeError('SDK unavailable')):
                with mock.patch('myapp.utils.warnings.install_warning_capture') as install_warnings:
                    with self.assertLogs('myapp.app', level='WARNING') as logs:
                        app = create_app()
        self.assertTrue(app.config['SQLALCHEMY_DATABASE_URI'])
        install_warnings.assert_called_once_with(report_to_sentry=False)
        self.assertTrue(any('Could not initialise web Sentry' in entry for entry in logs.output))

    def test_warning_forwarding_recovers_after_failed_init_without_recursing(self):
        import sentry_sdk
        from myapp.utils import warnings as warning_capture

        def capture_warning(*args, **kwargs):
            warnings.showwarning('SDK warning', DeprecationWarning, __file__, 2)

        with (mock.patch.object(warning_capture, '_installed', False),
              mock.patch.object(warning_capture, '_report_to_sentry', False),
              mock.patch.object(warning_capture.logging, 'captureWarnings'),
              mock.patch.object(warnings, 'filterwarnings'),
              mock.patch.object(warnings, 'showwarning') as chained_warning,
              mock.patch.object(sentry_sdk, 'capture_message', side_effect=capture_warning) as capture):
            warning_capture.install_warning_capture(report_to_sentry=False)
            warnings.showwarning('before Sentry', DeprecationWarning, __file__, 1)
            capture.assert_not_called()
            warning_capture.install_warning_capture(report_to_sentry=True)
            warnings.showwarning('after Sentry', DeprecationWarning, __file__, 1)
        self.assertEqual(chained_warning.call_count, 3)
        capture.assert_called_once_with(
            f'DeprecationWarning: after Sentry ({__file__}:1)', level='warning')


class TestWorkerSentryConfig(unittest.TestCase):
    """The worker reads its own env; it must agree with the web app."""

    def _worker_setting(self, name, **env):
        """Reload the worker config under *env* and return one setting.

        importlib.reload() mutates the module in place, so the value has to be
        read before the restoring reload in the finally block -- returning the
        module itself would hand back post-restore values.
        """
        import importlib
        old = {k: os.environ.get(k) for k in env}
        os.environ.update({k: str(v) for k, v in env.items()})
        try:
            from worker.arcworker import config as worker_config
            importlib.reload(worker_config)
            return getattr(worker_config, name)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            from worker.arcworker import config as worker_config
            importlib.reload(worker_config)

    def test_send_default_pii_defaults_on(self):
        self.assertIs(self._worker_setting('SENTRY_SEND_DEFAULT_PII'), True)

    def test_send_default_pii_can_be_disabled(self):
        self.assertIs(
            self._worker_setting('SENTRY_SEND_DEFAULT_PII',
                                 SENTRY_SEND_DEFAULT_PII='false'), False)

    def test_zero_trace_rate_survives_the_or_fallback(self):
        """'0' is a truthy string, so the `or` chain must not skip past it."""
        self.assertEqual(
            self._worker_setting('SENTRY_TRACES_SAMPLE_RATE',
                                 SENTRY_WORKER_TRACES_SAMPLE_RATE='0',
                                 SENTRY_TRACES_SAMPLE_RATE='1.0'), 0.0)

    def test_worker_starts_when_sentry_init_fails(self):
        import sentry_sdk
        with mock.patch.object(sentry_sdk, 'init', side_effect=RuntimeError('SDK unavailable')):
            with self.assertLogs(level='WARNING') as logs:
                self.assertEqual(
                    self._worker_setting('SENTRY_TRACES_SAMPLE_RATE',
                                         SENTRY_WORKER_DSN='https://public@example.invalid/1',
                                         SENTRY_WORKER_TRACES_SAMPLE_RATE='0'), 0.0)
        self.assertTrue(any('Could not initialise worker Sentry' in entry for entry in logs.output))

    def test_invalid_worker_rate_disables_tracing(self):
        for value in ('bad', 'nan', '1.5'):
            with self.subTest(value=value), self.assertLogs(level='WARNING'):
                self.assertEqual(
                    self._worker_setting('SENTRY_TRACES_SAMPLE_RATE',
                                         SENTRY_WORKER_TRACES_SAMPLE_RATE=value), 0.0)


class TestWorkerSentryTracing(unittest.TestCase):
    def run_job(self, sdk, handler):
        from worker.arcworker import analysis

        worker = mock.Mock()
        job = {'id': 19, 'analysis_type': 'checksum_compute', 'artefact': {'uuid': 'artefact-uuid'}}
        with mock.patch.object(analysis, 'sentry_sdk', sdk):
            with mock.patch.dict(analysis._analyses.HANDLERS, {'checksum_compute': handler}):
                analysis.AnalysisWorker.process_analysis(worker, job)
        handler.assert_called_once()
        return worker

    def test_worker_uses_sentry_3_span(self):
        sdk = mock.Mock(is_initialized=mock.Mock(return_value=True))
        sdk.isolation_scope.return_value = nullcontext()
        sdk.start_span.return_value = nullcontext()
        worker = self.run_job(sdk, mock.Mock())
        worker.fail_analysis.assert_not_called()
        sdk.new_trace.assert_called_once_with()
        sdk.start_span.assert_called_once_with(
            name='checksum_compute', parent_span=None,
            attributes={'sentry.op': 'arcology.analysis', 'analysis_type': 'checksum_compute',
                        'artefact_uuid': 'artefact-uuid'},
        )

    def test_job_runs_without_sentry_or_when_sentry_cannot_open_or_close_span(self):
        span = mock.MagicMock()
        span.__exit__.side_effect = RuntimeError('cannot close span')
        for fault in ('absent', 'disabled', 'start', 'finish'):
            with self.subTest(fault=fault):
                sdk = None
                if fault != 'absent':
                    sdk = mock.Mock(is_initialized=mock.Mock(return_value=fault != 'disabled'))
                    sdk.isolation_scope.return_value = nullcontext()
                    sdk.start_span.return_value = span
                    if fault == 'start':
                        sdk.start_span.side_effect = RuntimeError('cannot start span')
                if fault in ('start', 'finish'):
                    with self.assertLogs(level='WARNING'):
                        worker = self.run_job(sdk, mock.Mock())
                else:
                    worker = self.run_job(sdk, mock.Mock())
                worker.fail_analysis.assert_not_called()
                if fault == 'disabled':
                    sdk.start_span.assert_not_called()

    def test_sentry_failure_preserves_the_original_job_error(self):
        sdk = mock.Mock(is_initialized=mock.Mock(return_value=True))
        sdk.isolation_scope.return_value = nullcontext()
        span = mock.MagicMock()
        span.__exit__.side_effect = RuntimeError('cannot close span')
        sdk.start_span.return_value = span
        sdk.capture_exception.side_effect = RuntimeError('cannot report exception')
        error = ValueError('analysis failed')
        with self.assertLogs(level='WARNING'):
            worker = self.run_job(sdk, mock.Mock(side_effect=error))
        self.assertIs(span.__exit__.call_args.args[-2], error)
        worker.fail_analysis.assert_called_once_with(19, 'analysis failed')


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
