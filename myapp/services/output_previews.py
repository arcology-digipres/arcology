"""Display gates for image outputs outside the conversion viewer."""

from ..visibility import can_view_artefact, content_gate_flags
from .downloads import output_access_decision, resolve_output_artefacts


def image_output_previews(user, outputs):
    """Copy image metadata and attach gates for the output's actual owners."""
    previews = []
    restriction_cache = {}
    for output in outputs:
        if output.get('type') != 'image':
            continue
        filename = output.get('filename')
        restricted = not filename or output_access_decision(
            filename, user, restriction_cache=restriction_cache) != 'ok'
        explicit = False
        if not restricted:
            explicit = any(
                content_gate_flags(user, owner, output.get('source_file'))[1]
                for owner in resolve_output_artefacts(filename)
                if can_view_artefact(owner, user)
            )
        previews.append(dict(output, restricted=restricted, explicit=explicit))
    return previews


# vim: ts=4 sw=4 et
