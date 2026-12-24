"""Sentry data collection policy shared by the web app and worker."""


def sentry_data_collection(send_default_pii: bool) -> dict:
    """Translate Arcology's existing PII switch to Sentry 3 collection options."""
    options = {
        'user_info': send_default_pii,
        'http_bodies': ['incoming_request'] if send_default_pii else [],
        'database_query_data': send_default_pii,
        'gen_ai': {'inputs': False, 'outputs': False},
        'mcp': {'inputs': False, 'outputs': False},
        'graphql': {'document': False, 'variables': False},
        'queues': False,
    }
    if not send_default_pii:
        # The SDK always redacts sensitive keys. Also filter identity and
        # forwarding metadata that its default key list does not cover.
        identity = {'mode': 'denylist', 'terms': ['forwarded', '-ip', 'remote-', 'via', '-user']}
        options.update(
            cookies={'mode': 'off'},
            http_headers={'request': identity},
            url_query_params=identity,
        )
    return options
