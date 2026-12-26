"""Display gates for image outputs outside the conversion viewer."""

from ..visibility import can_view_artefact, content_gate_flags
from .downloads import output_access_decision, resolve_output_artefacts
from .restrictions import file_restrictions_by_sources


def image_output_previews(user, outputs):
    """Copy image metadata and attach gates for the output's actual owners."""
    owner_cache = {}
    restriction_cache = {}
    images = []
    for output in outputs:
        if output.get('type') != 'image':
            continue
        filename = output.get('filename')
        restricted = not filename or output_access_decision(
            filename, user, restriction_cache=restriction_cache, owner_cache=owner_cache) != 'ok'
        owners = [] if restricted else [
            owner for owner in resolve_output_artefacts(filename, owner_cache=owner_cache)
            if can_view_artefact(owner, user)
        ]
        images.append((output, restricted, owners))

    restrictions = file_restrictions_by_sources(
        (owner.id, output.get('source_file')) for output, _, owners in images for owner in owners
    )
    previews = []
    for output, restricted, owners in images:
        explicit = any(
            content_gate_flags(
                user, owner,
                source_restrictions=restrictions.get((owner.id, output.get('source_file')), ()),
            )[1]
            for owner in owners
        )
        previews.append(dict(output, restricted=restricted, explicit=explicit))
    return previews


# vim: ts=4 sw=4 et
