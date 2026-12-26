"""
Arcology - API Blueprint

RESTful API for external integrations.
"""

import hmac
import json
import os
from datetime import datetime, timezone
from functools import wraps
from flask import Blueprint, abort, current_app, g, jsonify, request
from sqlalchemy import and_, func, or_, select, text, true, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import contains_eager, joinedload, selectinload, undefer
from sqlalchemy.orm.exc import StaleDataError
from werkzeug.utils import secure_filename
from arcology_shared.enums import COMPRESSED_RAW_SECTOR_TYPES
from arcology_shared.hints import CONVERSION_BATCH_WORKER_HEADER, MAX_CONVERSION_FILE_IDS, HintKey
from arcology_shared.transcode_paths import (
    transcode_movie_name,
    transcode_output_subdir,
    transcode_poster_like,
)
from ..database import (
    _API_KEY_PERMISSION_ORDER,
    Analysis,
    AnalysisStatus,
    AnalysisType,
    ApiKey,
    ApiKeyPermission,
    Artefact,
    ArtefactType,
    Category,
    ExternalReference,
    ExternalSystem,
    ExtractedFile,
    FilesystemType,
    Group,
    HashDatabase,
    Item,
    ItemShare,
    KnownFile,
    KnownProduct,
    OutputBlob,
    Partition,
    Platform,
    StorageDirectory,
    Tag,
    User,
    UserPermission,
)
from ..extensions import csrf, db
from ..riscos_filetypes import normalize_default_filetype_hint
from ..services import chunked_upload as _chunked
from ..services.analysis_queue import (
    pending_claimable_query,
    record_worker_heartbeat,
    reset_stale_analyses_core,
)
from ..services.artefact_lifecycle import (
    ArtefactMoveError,
    apply_deferred_reanalysis_reset,
    artefact_item_pending_deletion,
    collect_all_analyses,
    delete_artefact_files,
    mark_artefact_pending_deletion,
    mark_item_pending_deletion,
    move_artefact_to_item,
    move_artefacts_to_item,
    queue_artefact_delete,
    queue_item_delete,
    reanalysis_reset_marker,
    validate_artefact_move,
    visible_derived_artefact_ids,
)
from ..services.artefact_storage import (
    compute_file_hashes,
    get_artefact_storage_key,
    save_uploaded_file,
)
from ..services.artefact_types import ANALYSIS_MAP, detect_artefact_type, queue_analyses_for_artefact
from ..services.downloads import (
    output_access_decision,
    serve_artefact_file,
    serve_extracted_file,
    serve_output_file,
)
from ..services.hash_matching import matchable_hash
from ..services.hash_rescan import (
    apply_database_restrictions,
    find_known_file,
    find_known_files_for_records,
    link_new_known_files,
    queue_hashdb_link_job,
)
from ..services.restrictions import (
    analysis_details_blocked_for,
    analysis_details_blocked_for_artefact,
    artefact_contained_file_restrictions,
    collect_all_file_restrictions,
    collect_ancestor_file_restrictions,
)
from ..services.search_index import populate_search_index_from_analysis
from ..services.similarity import mark_similarity_dirty, queue_similarity_refresh
from ..services.upload_pipeline import QUEUE_FULL, QUEUE_NONE, ingest_uploaded_artefact
from ..utils.api_serializers import (
    analysis_to_dict,
    analysis_tree_node,
    artefact_to_dict,
    file_to_dict,
    item_to_dict,
    known_file_to_dict,
    partition_to_dict,
    processing_tree_to_dict,
    share_to_dict,
)
from ..utils.blobs import artefact_blob, artefact_blob_storage_path, assign_blob
from ..utils.db_helpers import get_by_id_or_404 as _get_by_id_or_404
from ..utils.db_helpers import get_by_uuid_or_404 as _get_by_uuid_or_404
from ..utils.enum_display import enum_value
from ..utils.item_helpers import create_item_record
from ..utils.privacy import recompute_item_privacy
from ..utils.slugs import ensure_unique_slug, generate_slug
from ..utils.slugs import lookup_by_identifier as _lookup_by_identifier
from ..visibility import (
    SHARE_PERMISSIONS,
    artefact_visibility_clause,
    can_change_owner,
    can_claim_item,
    can_contribute_to_item,
    can_curate_item,
    can_download_despite_restrictions,
    can_manage_privacy,
    can_manage_shares,
    can_view_artefact,
    can_view_item,
    item_visibility_clause,
)

ROUTENAME = __name__.replace('.', '_')


blueprint = Blueprint(ROUTENAME, __name__, url_prefix='/api')


def init_app(app):
    """Exempt API from CSRF protection."""
    csrf.exempt(blueprint)


def error_response(message, status_code=400, **extra):
    """Return a JSON error response.

    ``extra`` keyword arguments are merged into the response body alongside
    ``'error'`` — used by restriction-gate endpoints to include the
    ``'restrictions'`` list so callers can distinguish restriction types.
    """
    payload = {'error': message}
    if extra:
        payload.update(extra)
    return jsonify(payload), status_code


# =============================================================================
# API Key Authentication
# =============================================================================

def _get_raw_key() -> str:
    """Extract API key from Authorization: Bearer or X-API-Key header."""
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        return auth[7:]
    return request.headers.get('X-API-Key', '')


def _is_worker_request() -> bool:
    """Return True if the current request authenticated with the WORKER_API_KEY.

    Used to gate endpoints or fields that should only be accessible to the
    worker process, not to ordinary user API keys — even read_write ones.

    Rotation: if WORKER_API_KEY is compromised, stop all workers, update the
    value in .env (and on worker containers), then restart.  In-progress jobs
    will time out and be re-queued automatically.  Generate a new key with:
        python3 -c 'import secrets; print(f"wrk_{secrets.token_urlsafe(32)}")'
    """
    worker_key = current_app.config.get('WORKER_API_KEY', '')
    return bool(worker_key and hmac.compare_digest(_get_raw_key(), worker_key))


def require_auth(permission: str = 'read_only'):
    """
    Decorator that requires a valid API key with at least *permission* level.

    Checks the WORKER_API_KEY pre-shared secret first (always read_write),
    then falls back to user application keys stored in the database.

    The health check endpoint is intentionally left unauthenticated so that
    Docker / container orchestrators can reach it without credentials.
    """
    required_idx = _API_KEY_PERMISSION_ORDER.index(ApiKeyPermission(permission))

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            raw = _get_raw_key()

            # Pre-shared worker key — always grants read_write, no DB hit needed
            worker_key = current_app.config.get('WORKER_API_KEY', '')
            if worker_key and hmac.compare_digest(raw, worker_key):
                g.api_is_worker = True
                g.api_user = None
                return f(*args, **kwargs)

            # User application key
            key = ApiKey.verify(raw)
            if not key:
                return error_response('Valid API key required', 401)
            eff_idx = _API_KEY_PERMISSION_ORDER.index(key.effective_permission())
            if eff_idx < required_idx:
                return error_response('Insufficient permissions', 403)
            g.api_is_worker = False
            g.api_user = key.user
            # Throttle last_used_at updates to avoid a write transaction on
            # every single API call.  Only update if stale by >60 seconds.
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if not key.last_used_at or (now - key.last_used_at).total_seconds() > 60:
                # Opening a savepoint flushes existing pending work. Let an
                # error from that flush propagate before the bookkeeping guard.
                savepoint = db.session.begin_nested()
                try:
                    with savepoint:
                        key.last_used_at = now
                        db.session.flush()
                except DBAPIError as exc:
                    # Only the bookkeeping savepoint is rolled back, so the
                    # handler keeps the original transaction's access mode.
                    sqlstate = getattr(exc.orig, 'sqlstate', None) or getattr(exc.orig, 'pgcode', None)
                    if sqlstate != '25006':
                        raise
                else:
                    db.session.commit()
            return f(*args, **kwargs)

        return wrapper
    return decorator


def _check_nul_bytes(data: dict, fields: list) -> str | None:
    """
    Check a flat dict for NUL characters (0x00) in string fields.

    PostgreSQL TEXT columns reject strings that contain NUL bytes, which
    causes an unhandled 500 rather than a clear error.  Calling this before
    any DB write lets the API return a descriptive 400 instead.

    Returns the first offending field name, or None if all fields are clean.
    """
    for field in fields:
        val = data.get(field)
        if isinstance(val, str) and '\x00' in val:
            return field
    return None


def _json_data(*, force: bool = False):
    """Return decoded JSON payload, preserving Flask's normal error handling."""
    return request.get_json(force=force)


def _json_object(*, force: bool = False, required: bool = False):
    """Return a JSON object payload or a ready-made error response."""
    data = _json_data(force=force)
    if data is None:
        if required:
            return None, error_response('JSON body required')
        return {}, None
    if not isinstance(data, dict):
        return None, error_response('JSON object required')
    return data, None


def _json_array(*, force: bool = False, required: bool = False):
    """Return a JSON array payload or a ready-made error response."""
    data = _json_data(force=force)
    if data is None:
        if required:
            return None, error_response('JSON body required')
        return [], None
    if not isinstance(data, list):
        return None, error_response('expected a JSON array')
    return data, None


def _require_fields(data: dict, *fields: str):
    """Return an error response if any required fields are missing."""
    missing = [field for field in fields if field not in data]
    if missing:
        return error_response(', '.join(missing) + ' are required')
    return None


def _nul_error(data: dict, fields: list[str]):
    """Return a standard NUL-byte validation error response, if needed."""
    bad_field = _check_nul_bytes(data, fields)
    if bad_field:
        return error_response(
            f"Field '{bad_field}' contains NUL characters (0x00) which are not permitted in text fields"
        )
    return None


def _validate_storage_path(path: str) -> bool:
    """Return True only if path is a safe relative filename with no traversal.

    Rejects absolute paths and any path whose normalised form contains a '..'
    component.  This is defence-in-depth: get_artefact_path() also enforces
    confinement at read/delete time.
    """
    if not path or os.path.isabs(path):
        return False
    return '..' not in os.path.normpath(path).split(os.sep)


def _api_viewer():
    """Return (user_or_None, sees_all) for the current API caller.

    The worker authenticates with the pre-shared key and must be able to read
    private content it has been asked to process, so it sees everything.  User
    API keys are scoped to their owning user's visibility.
    """
    return getattr(g, 'api_user', None), bool(getattr(g, 'api_is_worker', False))


def _require_view_item(item):
    """Abort with 404 if the API caller may not view *item*."""
    user, sees_all = _api_viewer()
    if not can_view_item(item, user, sees_all=sees_all):
        abort(404)


def _require_view_artefact(artefact):
    """Abort with 404 if the API caller may not view *artefact*."""
    user, sees_all = _api_viewer()
    if not can_view_artefact(artefact, user, sees_all=sees_all):
        abort(404)


def _require_view_analysis(analysis):
    """Abort with 404 if the API caller may not view an analysis' artefact.

    Analyses with no artefact (CLEANUP jobs queued by bulk item deletion)
    are system-internal: their hints contain storage keys, so only the
    worker may see them.
    """
    if analysis.artefact is None:
        _, sees_all = _api_viewer()
        if not sees_all:
            abort(404)
        return
    _require_view_artefact(analysis.artefact)


def _analysis_to_dict_for_reader(analysis, **kwargs):
    """Serialise an analysis without disclosing restricted derived content."""
    result = analysis_to_dict(analysis, **kwargs)
    user, sees_all = _api_viewer()
    if not sees_all and analysis_details_blocked_for(user, analysis):
        result['details'] = None
    return result


def _require_view_partition(partition):
    """Abort with 404 if the API caller may not view a partition's artefact."""
    _require_view_artefact(partition.artefact)


def _require_view_extracted_file(file):
    """Abort with 404 if the API caller may not view a file's artefact."""
    _require_view_partition(file.partition)


def _require_manage_item_content(item):
    """Return a 403 response if caller may not add or modify content on item."""
    api_user, sees_all = _api_viewer()
    if item.private_effective and not can_contribute_to_item(item, api_user, sees_all=sees_all):
        return error_response('Not permitted to modify this item', 403)
    return None


def _get_item_or_404(uuid):
    item = _lookup_by_identifier(Item, uuid)
    _require_view_item(item)
    return item


def _get_artefact_or_404(uuid, *load_options):
    artefact = _get_by_uuid_or_404(Artefact, uuid, *load_options)
    _require_view_artefact(artefact)
    return artefact


def _get_analysis_or_404(*, id=None, uuid=None, load_options=()):
    if uuid is not None:
        analysis = _get_by_uuid_or_404(Analysis, uuid, *load_options)
    else:
        analysis = _get_by_id_or_404(Analysis, id, *load_options)
    _require_view_analysis(analysis)
    return analysis


def _get_partition_or_404(uuid):
    partition = _get_by_uuid_or_404(Partition, uuid)
    _require_view_partition(partition)
    return partition


def _get_extracted_file_or_404(*, id=None, uuid=None, load_options=()):
    if uuid is not None:
        file = _get_by_uuid_or_404(ExtractedFile, uuid, *load_options)
    else:
        file = _get_by_id_or_404(ExtractedFile, id, *load_options)
    _require_view_extracted_file(file)
    return file


def _has_restricting_hash_database():
    """True if any active hash database carries a restriction_type.

    Cheap guard for the file-registration hot path: when no database is
    flagged, apply_database_restrictions() can only ever be a no-op, so the
    per-batch O(files) re-scan it performs is pure overhead and is skipped.
    """
    return db.session.query(
        HashDatabase.query.filter(
            HashDatabase.is_active.is_(True),
            HashDatabase.restriction_type.isnot(None),
        ).exists()
    ).scalar()


def _get_hash_database_or_404(id):
    return _get_by_id_or_404(HashDatabase, id)


def _get_known_product_or_404(database_id, product_id):
    return KnownProduct.query.filter_by(id=product_id, database_id=database_id).first_or_404()


# =============================================================================
# Health Check
# =============================================================================

@blueprint.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint for container orchestration."""
    try:
        # Verify database connectivity by executing a simple query
        db.session.execute(db.text('SELECT 1'))
        return jsonify({'status': 'healthy'}), 200
    except Exception as e:
        current_app.logger.error(f"Health check failed: {e}")
        return jsonify({'status': 'unhealthy', 'error': 'Database unavailable'}), 503


# =============================================================================
# Items
# =============================================================================

@blueprint.route('/items', methods=['GET'])
@require_auth('read_only')
def list_items():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 25, type=int)
    _user, _sees_all = _api_viewer()
    query = Item.query.filter(item_visibility_clause(_user, sees_all=_sees_all))

    if request.args.get('q'):
        search = f'%{request.args["q"]}%'
        query = query.filter(or_(Item.name.ilike(search), Item.description.ilike(search)))
    if request.args.get('platform_id', type=int):
        query = query.filter(Item.platform_id == request.args.get('platform_id', type=int))
    if request.args.get('category_id', type=int):
        query = query.filter(Item.category_id == request.args.get('category_id', type=int))
    if request.args.get('tag'):
        query = query.filter(Item.tags.any(Tag.name == request.args['tag']))
    # Filter by parent: ?parent_uuid=<uuid> or ?parent_uuid=none for root items only
    parent_uuid_param = request.args.get('parent_uuid')
    if parent_uuid_param is not None:
        if parent_uuid_param.lower() in ('none', 'null', ''):
            query = query.filter(Item.parent_id.is_(None))
        else:
            parent = Item.query.filter(Item.uuid == parent_uuid_param).first()
            if parent is None:
                return error_response('Parent item not found', 404)
            query = query.filter(Item.parent_id == parent.id)

    # Eager-load relationships accessed by item_to_dict to avoid N+1
    query = query.options(
        selectinload(Item.platform),
        selectinload(Item.category),
        selectinload(Item.tags),
        selectinload(Item.parent),
        selectinload(Item.children),
    )

    pagination = query.order_by(Item.name).paginate(page=page, per_page=per_page)

    # Batch artefact counts instead of loading all artefact objects per item
    item_ids = [item.id for item in pagination.items]
    artefact_counts = {}
    if item_ids:
        counts = (
            db.session.query(Artefact.item_id, func.count(Artefact.id))
            .filter(Artefact.item_id.in_(item_ids))
            .group_by(Artefact.item_id)
            .all()
        )
        artefact_counts = dict(counts)

    return jsonify({
        'items': [item_to_dict(item, _artefact_count=artefact_counts.get(item.id, 0))
                  for item in pagination.items],
        'total': pagination.total, 'page': page, 'per_page': per_page, 'pages': pagination.pages
    })


@blueprint.route('/items', methods=['POST'])
@require_auth('read_upload')
def create_item():
    data, error = _json_object(required=True)
    if error:
        return error
    if 'name' not in data:
        return error_response('Name is required')

    api_user, sees_all = _api_viewer()
    parent = None
    if data.get('parent_uuid'):
        parent = Item.query.filter(Item.uuid == data['parent_uuid']).first()
        if parent is None:
            return error_response('Parent item not found', 404)
        if not can_view_item(parent, api_user, sees_all=sees_all):
            return error_response('Parent item not found', 404)
        if parent.private_effective and not can_contribute_to_item(parent, api_user, sees_all=sees_all):
            return error_response('Not permitted to create child items under this parent', 403)

    item = create_item_record(
        name=data['name'],
        parent=parent,
        owner=api_user,
        description=data.get('description'),
        platform_id=data.get('platform_id'),
        category_id=data.get('category_id'),
        is_private=bool(data.get('is_private', False)),
        tags=data.get('tags'),
        commit=True,
    )
    return jsonify(item_to_dict(item)), 201


@blueprint.route('/items/<string:uuid>', methods=['GET'])
@require_auth('read_only')
def get_item(uuid):
    item = _get_item_or_404(uuid)
    user, sees_all = _api_viewer()
    visible_artefacts = (
        Artefact.query.join(Item, Artefact.item_id == Item.id)
        .filter(Artefact.item_id == item.id)
        .filter(artefact_visibility_clause(user, sees_all=sees_all))
        .options(selectinload(Artefact.tags), selectinload(Artefact.restrictions))
        .all()
    )
    return jsonify(item_to_dict(item, include_artefacts=True, _artefacts=visible_artefacts))


@blueprint.route('/items/<string:uuid>', methods=['PUT'])
@require_auth('read_write')
def update_item(uuid):
    item = _get_item_or_404(uuid)
    data, error = _json_object(required=True)
    if error:
        return error
    api_user, sees_all = _api_viewer()
    if item.private_effective and not can_contribute_to_item(item, api_user, sees_all=sees_all):
        return error_response('Not permitted to modify this item', 403)
    privacy_changed = False
    if 'name' in data:
        item.name = data['name']
    if 'description' in data:
        item.description = data['description']
    if 'platform_id' in data:
        item.platform_id = data['platform_id']
    if 'category_id' in data:
        item.category_id = data['category_id']
    if 'owner_id' in data:
        if not (sees_all or can_change_owner(item, api_user)):
            return error_response('Not permitted to change owner', 403)
        new_owner_id = data['owner_id']
        if new_owner_id is not None and db.session.get(User, new_owner_id) is None:
            return error_response('Owner user not found', 404)
        item.owner_id = new_owner_id
    if 'is_private' in data:
        if not (sees_all or can_curate_item(item, api_user, sees_all=sees_all)
                or can_manage_privacy(item, api_user)):
            return error_response('Not permitted to change privacy', 403)
        new_private = bool(data['is_private'])
        if new_private and can_claim_item(item, api_user):
            item.owner_id = api_user.id
        item.is_private = new_private
        privacy_changed = True
    if 'parent_uuid' in data:
        new_parent_id = None
        if data['parent_uuid'] is not None:
            new_parent = Item.query.filter(Item.uuid == data['parent_uuid']).first()
            if new_parent is None:
                return error_response('Parent item not found', 404)
            if not can_view_item(new_parent, api_user, sees_all=sees_all):
                return error_response('Parent item not found', 404)
            if new_parent.private_effective and not (sees_all or can_change_owner(new_parent, api_user)):
                return error_response('Not permitted to move items under this parent', 403)
            if new_parent.id == item.id or item.is_ancestor_of(new_parent):
                return error_response('Cannot move an item to itself or one of its descendants', 400)
            new_parent_id = new_parent.id
        if new_parent_id != item.parent_id and not (sees_all or can_change_owner(item, api_user)):
            return error_response('Not permitted to change parent', 403)
        item.parent_id = new_parent_id
        privacy_changed = True
    if 'name' in data:
        item.slug = ensure_unique_slug(generate_slug(item.name), Item, existing_id=item.id)
    if privacy_changed:
        db.session.flush()
        recompute_item_privacy(item)
    db.session.commit()
    return jsonify(item_to_dict(item))


@blueprint.route('/items/<string:uuid>', methods=['DELETE'])
@require_auth('read_write')
def delete_item(uuid):
    item = _get_item_or_404(uuid)
    api_user, sees_all = _api_viewer()
    if item.private_effective and not (sees_all or can_change_owner(item, api_user)):
        return error_response('Not permitted to delete this item', 403)
    # Asynchronous: flag the subtree pending_deletion (hidden immediately) and
    # let the task runner batch-delete the rows.  204 still means "accepted and
    # gone from the caller's view" — pending items are invisible to every query.
    mark_item_pending_deletion(item)
    queue_item_delete(item)
    db.session.commit()
    return '', 204


# =============================================================================
# Artefacts
# =============================================================================

@blueprint.route('/items/<string:item_uuid>/artefacts', methods=['POST'])
@require_auth('read_upload')
def add_artefact(item_uuid):
    item = _get_item_or_404(item_uuid)
    data, error = _json_object(required=True)
    if error:
        return error
    missing = _require_fields(data, 'label', 'storage_path', 'original_filename')
    if missing:
        return error_response('Label, storage_path and original_filename are required')

    try:
        artefact_type = ArtefactType(data.get('artefact_type', 'other'))
    except ValueError:
        return error_response('Invalid artefact_type')

    try:
        storage_directory = StorageDirectory(data.get('storage_directory', 'uploads'))
    except ValueError:
        return error_response('Invalid storage_directory')

    if not _validate_storage_path(data['storage_path']):
        return error_response('Invalid storage_path')
    blob_storage_path = data.get('blob_storage_path', data['storage_path'])
    if not _validate_storage_path(blob_storage_path):
        return error_response('Invalid blob_storage_path')

    api_user, sees_all = _api_viewer()
    if item.private_effective and not can_contribute_to_item(item, api_user, sees_all=sees_all):
        return error_response('Not permitted to add artefacts to this item', 403)
    artefact = Artefact(item_id=item.id, label=data['label'], artefact_type=artefact_type,
                        description=data.get('description'), original_filename=data['original_filename'],
                        storage_path=data['storage_path'], storage_directory=storage_directory,
                        file_size=data.get('file_size'),
                        owner_id=(api_user.id if api_user is not None else item.owner_id),
                        is_private=bool(data.get('is_private', False)))
    blob, blob_created = assign_blob(
        artefact, storage_directory, blob_storage_path,
        data.get('file_size'), data.get('sha256'), data.get('md5'),
        logical_storage_path=data['storage_path'],
    )
    if (blob is not None and not blob_created
            and blob.storage_path != blob_storage_path):
        try:
            current_app.storage.delete(current_app.storage.storage_key(
                storage_directory.value, blob_storage_path
            ))
        except Exception:
            current_app.logger.warning(
                "Failed to remove duplicate registered object %s/%s",
                storage_directory.value, blob_storage_path,
            )
    db.session.add(artefact)
    db.session.flush()  # assigns artefact.id before slug generation
    artefact.slug = ensure_unique_slug(generate_slug(artefact.label), Artefact, scope_filter={'item_id': item.id})
    db.session.commit()
    return jsonify(artefact_to_dict(artefact)), 201


@blueprint.route('/artefacts/<string:uuid>', methods=['GET'])
@require_auth('read_only')
def get_artefact(uuid):
    artefact = _get_artefact_or_404(uuid)
    return jsonify(artefact_to_dict(artefact, include_partitions=True))


@blueprint.route('/artefacts/<string:uuid>/sidecars', methods=['GET'])
@require_auth('read_only')
def get_artefact_sidecars(uuid):
    """List sidecar artefacts attached to this artefact or its ancestors.

    Worker-only: the response includes storage locations so the worker can
    fetch a bundled ddrescue mapfile alongside a disk image or derived
    partition.
    """
    if not _is_worker_request():
        return error_response('Only the worker may list artefact sidecars', 403)
    artefact = _get_artefact_or_404(uuid)
    ancestor_ids = [artefact.id]
    node = artefact
    while node.parent_artefact_id is not None:
        node = node.parent_artefact
        ancestor_ids.append(node.id)
    sidecars = (
        Artefact.query
        .filter(
            Artefact.artefact_type == ArtefactType.SIDECAR,
            Artefact.parent_artefact_id.in_(ancestor_ids),
            Artefact.pending_deletion.is_(False),
        )
        .order_by(Artefact.id)
        .all()
    )
    return jsonify({
        'sidecars': [artefact_to_dict(sidecar, include_storage=True) for sidecar in sidecars],
    })


@blueprint.route('/artefacts/<string:uuid>', methods=['DELETE'])
@require_auth('read_write')
def delete_artefact(uuid):
    artefact = _get_artefact_or_404(uuid)
    api_user, sees_all = _api_viewer()
    if artefact.item.private_effective and not (sees_all or can_change_owner(artefact.item, api_user)):
        return error_response('Not permitted to delete artefacts from this item', 403)
    # Asynchronous: see delete_item above.
    mark_artefact_pending_deletion(artefact)
    queue_artefact_delete(artefact)
    db.session.commit()
    return '', 204


@blueprint.route('/artefacts/<string:uuid>/move', methods=['POST'])
@require_auth('read_write')
def move_artefact(uuid):
    """Move a root artefact (and its derived artefacts) to a different item."""
    artefact = _get_artefact_or_404(uuid)
    api_user, sees_all = _api_viewer()
    data, error = _json_object()
    if error:
        return error

    target_uuid = data.get('target_item_uuid')
    if not target_uuid:
        return error_response('target_item_uuid is required', 400)

    target_item = Item.query.filter_by(uuid=target_uuid).first()
    if not target_item:
        return error_response('Target item not found', 404)
    if not can_view_item(target_item, api_user, sees_all=sees_all):
        return error_response('Target item not found', 404)

    try:
        validate_artefact_move(artefact, target_item, api_user, sees_all=sees_all)
    except ArtefactMoveError as e:
        status = 403 if e.code in ('source_forbidden', 'target_forbidden') else 400
        return error_response(str(e), status)

    try:
        move_artefact_to_item(artefact, target_item)
    except ValueError as e:
        return error_response(str(e), 400)

    return jsonify(artefact_to_dict(artefact))


@blueprint.route('/items/<string:source_uuid>/artefacts/batch-move', methods=['POST'])
@require_auth('read_write')
def batch_move_artefacts(source_uuid):
    """Move explicitly selected roots, optionally creating a source subitem."""
    source_item = _get_item_or_404(source_uuid)
    api_user, sees_all = _api_viewer()
    data, error = _json_object(required=True)
    if error:
        return error

    artefact_uuids = data.get('artefact_uuids')
    if not isinstance(artefact_uuids, list):
        return error_response('artefact_uuids must be an array', 400)
    target_uuid = data.get('target_item_uuid')
    new_item_name = data.get('new_item_name')
    if new_item_name is not None and not isinstance(new_item_name, str):
        return error_response('new_item_name must be a string', 400)
    if target_uuid is not None and not isinstance(target_uuid, str):
        return error_response('target_item_uuid must be a string', 400)
    if new_item_name is not None:
        new_item_name = new_item_name.strip()
    if bool(target_uuid) == bool(new_item_name):
        return error_response(
            'Provide exactly one of target_item_uuid or new_item_name', 400,
        )

    if new_item_name:
        if len(new_item_name) > 255:
            return error_response('new_item_name must be 255 characters or fewer', 400)
        if source_item.private_effective and not can_contribute_to_item(
                source_item, api_user, sees_all=sees_all):
            return error_response('Not permitted to create a child item here', 403)
        target_item = create_item_record(
            name=new_item_name, parent=source_item, owner=api_user,
        )
    else:
        target_item = Item.query.filter_by(uuid=target_uuid).first()
        if target_item is None or not can_view_item(
                target_item, api_user, sees_all=sees_all):
            return error_response('Target item not found', 404)

    try:
        result = move_artefacts_to_item(
            source_item, target_item, artefact_uuids, api_user, sees_all=sees_all,
        )
    except ArtefactMoveError as e:
        db.session.rollback()
        status = 403 if e.code in ('source_forbidden', 'target_forbidden') else 400
        return error_response(str(e), status)

    return jsonify({
        'source_item_uuid': source_item.uuid,
        'target_item_uuid': target_item.uuid,
        'target_item_name': target_item.name,
        'root_artefacts_moved': result.root_count,
        'derived_artefacts_moved': result.derived_count,
        'total_artefacts_moved': result.total_count,
        'created_target_item': bool(new_item_name),
    })


@blueprint.route('/artefacts/<string:uuid>', methods=['PATCH'])
@require_auth('read_upload')
def update_artefact(uuid):
    """
    Update mutable fields on an artefact.

    Accepted fields:
      - ``md5`` / ``sha256`` — replace the stored hash strings.
      - ``sha1`` — replace the stored SHA-1 (computed by CHECKSUM_COMPUTE).
      - ``media_metadata`` — JSON object that is **merged** (shallow, at the
        top-level key) into the existing ``media_metadata`` JSON, so different
        sections (e.g. ``iso9660``) can be written independently without
        clobbering one another.  Pass ``null`` to clear the field.
    """
    artefact = _get_artefact_or_404(uuid)
    api_user, sees_all = _api_viewer()
    if artefact.item.private_effective and not can_contribute_to_item(artefact.item, api_user, sees_all=sees_all):
        return error_response('Not permitted to modify artefacts in this item', 403)
    data, error = _json_object()
    if error:
        return error
    obsolete_storage_paths = []
    if 'md5' in data or 'sha256' in data:
        assign_blob(
            artefact,
            artefact.storage_directory,
            artefact_blob_storage_path(artefact),
            artefact.file_size,
            data.get('sha256', artefact.sha256),
            data.get('md5', artefact.md5),
            logical_storage_path=artefact.storage_path,
            obsolete_storage_paths=obsolete_storage_paths,
        )
    if 'sha1' in data:
        artefact.sha1 = (data['sha1'] or '').lower() or None
    if 'tlsh' in data:
        artefact.tlsh = data['tlsh'] or None
    if 'artefact_type' in data and not artefact.type_overridden:
        try:
            artefact.artefact_type = ArtefactType(data['artefact_type'])
        except ValueError:
            return error_response(f"Unknown artefact_type: {data['artefact_type']}", 400)
    if 'media_metadata' in data:
        incoming = data['media_metadata']
        if incoming is None:
            artefact.media_metadata = None
        elif isinstance(incoming, dict):
            existing = {}
            if artefact.media_metadata:
                try:
                    parsed = json.loads(artefact.media_metadata)
                    if isinstance(parsed, dict):
                        existing = parsed
                except (json.JSONDecodeError, TypeError):
                    existing = {}
            existing.update(incoming)
            artefact.media_metadata = json.dumps(existing)
        else:
            return error_response('media_metadata must be an object or null', 400)
    db.session.commit()
    for storage_path in obsolete_storage_paths:
        try:
            current_app.storage.delete(current_app.storage.storage_key(
                artefact.storage_directory.value, storage_path
            ))
        except Exception:
            current_app.logger.warning(
                "Failed to remove obsolete blob object %s/%s",
                artefact.storage_directory.value,
                storage_path,
            )
    return jsonify(artefact_to_dict(artefact))


@blueprint.route('/artefacts/<string:uuid>/transform-to-disk-image', methods=['POST'])
@require_auth('read_upload')
def transform_to_disk_image(uuid):
    """Replace a disk-image-bundle ZIP artefact's stored file with its image.

    Worker-only.  The worker has already uploaded the extracted (compressed)
    disk image to ``storage_path`` under ``uploads/``; this repoints the artefact
    at it (type → compressed raw-sector), drops the old zip object from storage,
    and queues the disk-image analyses.  The artefact stays top-level so its
    UUID/URL are unchanged.  Idempotent: a retry that finds the artefact already
    transformed returns the artefact unchanged.
    """
    if not _is_worker_request():
        return error_response('Only the worker may transform artefacts', 403)
    artefact = _get_artefact_or_404(uuid)
    data, error = _json_object(required=True)
    if error:
        return error
    missing = _require_fields(data, 'storage_path', 'original_filename', 'artefact_type')
    if missing:
        return missing
    if not _validate_storage_path(data['storage_path']):
        return error_response('Invalid storage_path')
    try:
        new_type = ArtefactType(data['artefact_type'])
    except ValueError:
        return error_response('Invalid artefact_type')
    if new_type not in COMPRESSED_RAW_SECTOR_TYPES:
        return error_response('transform target must be a compressed raw-sector type', 400)

    # Idempotency: a worker retry after the row was already switched is a no-op.
    if (artefact.storage_path == data['storage_path']
            and artefact.storage_directory == StorageDirectory.UPLOADS):
        return jsonify(artefact_to_dict(artefact))

    old_blob = artefact_blob(artefact)
    old_key = get_artefact_storage_key(artefact)

    artefact.original_filename = data['original_filename']
    # Only overwrite size/hashes when supplied, so an omitted field never nulls
    # out integrity metadata (used by dedup and hash-DB linking).
    if 'mime_type' in data:
        artefact.mime_type = data['mime_type']
    new_blob, new_blob_created = assign_blob(
        artefact,
        StorageDirectory.UPLOADS,
        data['storage_path'],
        data.get('file_size', artefact.file_size),
        data.get('sha256', artefact.sha256),
        data.get('md5', artefact.md5),
    )
    if (new_blob is not None and not new_blob_created
            and new_blob.storage_path != data['storage_path']):
        try:
            current_app.storage.delete(current_app.storage.storage_key(
                'uploads', data['storage_path']
            ))
        except Exception:
            current_app.logger.warning(
                "Failed to remove duplicate transformed object uploads/%s",
                data["storage_path"],
            )
    # The stored bytes are now a disk image, so the type MUST reflect that — even
    # if a ZIP type was manually pinned, that pin described content that no longer
    # exists, and leaving it would re-queue ARCHIVE_EXTRACT against a raw image.
    artefact.artefact_type = new_type

    db.session.flush()

    # Drop the old object only when this artefact held its final reference.
    if old_blob is None or len(old_blob.artefacts) == 0:
        try:
            current_app.storage.delete(old_key)
            if old_blob is not None:
                db.session.delete(old_blob)
        except Exception as e:
            current_app.logger.warning(
                f"transform_to_disk_image: failed to delete old object {old_key}: {e}"
            )

    # When the worker supplied the image's hashes, skip the redundant
    # CHECKSUM_COMPUTE that would re-read the whole image just to recompute them;
    # otherwise let it run so the hashes are correct.
    skip = ['CHECKSUM_COMPUTE'] if ('md5' in data and 'sha256' in data) else []
    queue_analyses_for_artefact(artefact, commit=False, skip_analyses=skip)
    db.session.commit()
    return jsonify(artefact_to_dict(artefact))


@blueprint.route('/artefacts/<string:uuid>/download', methods=['GET'])
@require_auth('read_only')
def download_artefact(uuid):
    artefact = _get_artefact_or_404(uuid, selectinload(Artefact.restrictions))

    # Enforce download restrictions, honouring the caller's bypass grants.
    # Restrictions on a container artefact cascade to artefacts derived from it.
    user, _ = _api_viewer()
    restrictions = artefact.effective_restrictions
    if not can_download_despite_restrictions(user, restrictions, artefact):
        return error_response('Download restricted', 403,
                              restrictions=list({r.restriction_type.value for r in restrictions}))

    # Block the original download when its extracted contents are restricted
    # (mirrors the website's _check_artefact_file_restrictions).
    contained = artefact_contained_file_restrictions(artefact)
    if not can_download_despite_restrictions(user, contained, artefact):
        return error_response('Download restricted (artefact contains restricted files)', 403,
                              restrictions=list({r.restriction_type.value for r in contained}))

    response = serve_artefact_file(artefact)
    if response is None:
        return error_response('File not found', 404)
    return response


@blueprint.route('/files/<string:uuid>/download', methods=['GET'])
@require_auth('read_only')
def download_extracted_file(uuid):
    """Download an individual extracted file.  Restricted artefacts return 403."""
    ef = _get_extracted_file_or_404(uuid=uuid, load_options=(
        joinedload(ExtractedFile.partition)
        .joinedload(Partition.artefact)
        .selectinload(Artefact.restrictions)
    ,))
    artefact = ef.partition.artefact
    _require_view_artefact(artefact)

    # Restriction gate, honouring the caller's bypass grants (same policy as web).
    # Restrictions on a container artefact cascade to artefacts derived from it.
    user, _ = _api_viewer()
    restrictions = artefact.effective_restrictions
    if not can_download_despite_restrictions(user, restrictions, artefact):
        return error_response('Download restricted', 403,
                              restrictions=list({r.restriction_type.value for r in restrictions}))

    # Check file-level restrictions: own, descendants (archive contains restricted file),
    # and ancestors (file is inside a restricted archive).
    file_restrictions = (
        collect_all_file_restrictions(ef) + collect_ancestor_file_restrictions(ef)
    )
    if not can_download_despite_restrictions(user, file_restrictions, artefact):
        return error_response('File download restricted', 403,
                              restrictions=list({r.restriction_type.value for r in file_restrictions}))

    response = serve_extracted_file(ef)
    if response is None:
        return error_response('Extracted file not found on disk', 404)
    return response


# =============================================================================
# Analysis
# =============================================================================

# Distinct namespaces from each other and from the search index lock.
_ANALYSIS_ENQUEUE_LOCK_NAMESPACE = 0x41515545  # 'AQUE'
_FILE_REGISTRATION_LOCK_NAMESPACE = 0x46524547  # 'FREG'


def _lock_live_artefact(artefact_id, namespace):
    postgresql = db.session.get_bind().dialect.name == 'postgresql'
    if postgresql:
        # Serialize requests of the same kind. Different kinds can both take
        # FOR SHARE, which still excludes deletions and legacy FOR UPDATE.
        db.session.execute(text('SELECT pg_advisory_xact_lock(:namespace, :artefact_id)'),
                           {'namespace': namespace, 'artefact_id': artefact_id})
    if db.session.scalar(
        select(Artefact.id).where(Artefact.id == artefact_id, Artefact.pending_deletion.is_(False))
        .with_for_update(read=postgresql)
    ) is None:
        abort(404)
    # Take a fresh snapshot after any artefact row lock wait. The item can
    # have been marked since the endpoint's initial visibility check.
    if artefact_item_pending_deletion(artefact_id):
        abort(404)


@blueprint.route('/artefacts/<string:uuid>/analysis', methods=['POST'])
@blueprint.route('/artefacts/<string:uuid>/analysis/conversion-batch', methods=['POST'],
                 defaults={'conversion_batch': True}, endpoint='request_conversion_batch')
@require_auth('read_upload')
def request_analysis(uuid, conversion_batch=False):
    if conversion_batch and not _is_worker_request():
        return error_response('Only the worker may use the conversion batch endpoint', 403)
    artefact = _get_artefact_or_404(uuid)
    data, error = _json_object()
    if error:
        return error
    try:
        analysis_type = AnalysisType(data.get('analysis_type', 'metadata_extract'))
    except ValueError:
        return error_response('Invalid analysis_type')

    nul_error = _nul_error(data, ['tool_name', 'hints'])
    if nul_error:
        return nul_error

    hints_json = data.get('hints')

    # Idempotency: return existing PENDING/RUNNING analysis instead of creating a
    # duplicate. Normal COMPLETED/FAILED analyses may be intentionally re-run.
    # Recovery extraction also reuses completed results: rerunning discovery must
    # not replace an already catalogued view. Failed extraction remains retryable.
    # Include hints in the check so that multiple ARCHIVE_EXTRACT jobs for
    # different files within the same artefact are not collapsed into one.
    reusable_statuses = [AnalysisStatus.PENDING, AnalysisStatus.RUNNING]
    is_recovery = False
    is_conversion_batch = False
    if analysis_type in (AnalysisType.FILE_EXTRACTION, AnalysisType.FORMAT_CONVERT) and hints_json:
        try:
            parsed_hints = json.loads(hints_json)
        except (ValueError, TypeError):
            parsed_hints = None
        if isinstance(parsed_hints, dict):
            if analysis_type == AnalysisType.FORMAT_CONVERT and HintKey.CONVERSION_FILE_IDS in parsed_hints:
                # Use the canonical spelling for capability filtering, even
                # when a client submitted an escaped JSON object key.
                hints_json = json.dumps(parsed_hints)
            is_recovery = analysis_type == AnalysisType.FILE_EXTRACTION and bool(
                parsed_hints.get(HintKey.RECOVERY_VIEW))
            is_conversion_batch = analysis_type == AnalysisType.FORMAT_CONVERT and bool(
                parsed_hints.get(HintKey.CONVERSION_PARENT_UUID) and parsed_hints.get(HintKey.CONVERSION_FILE_IDS))
    if conversion_batch and not is_conversion_batch:
        return error_response('Expected a format conversion batch')
    if is_recovery or is_conversion_batch:
        reusable_statuses.append(AnalysisStatus.COMPLETED)

    _lock_live_artefact(artefact.id, _ANALYSIS_ENQUEUE_LOCK_NAMESPACE)

    existing_jobs = Analysis.query.filter_by(
        artefact_id=artefact.id,
        analysis_type=analysis_type,
        hints=hints_json,
    ).filter(Analysis.status.in_(reusable_statuses)).order_by(Analysis.id.desc()).all()
    for existing in existing_jobs:
        if existing.status == AnalysisStatus.COMPLETED:
            if is_conversion_batch:
                if existing.success:
                    return jsonify(_analysis_to_dict_for_reader(existing)), 200
                continue
            # Older workers could incorrectly catalogue an overlapping ADFS
            # view as a successful recovery. Do not perpetuate that empty or
            # unrelated listing when discovery is retried after an upgrade.
            try:
                identification = json.loads(existing.details or '{}').get('identification', {})
                if identification.get('filesystem') != 'ufs' or identification.get('backend') != 'ufsreader':
                    continue
            except (ValueError, TypeError, AttributeError):
                continue
        return jsonify(analysis_to_dict(existing)), 200

    analysis = Analysis(
        artefact_id=artefact.id,
        analysis_type=analysis_type,
        status=AnalysisStatus.PENDING,
        tool_name=data.get('tool_name'),
        priority=-10 if analysis_type == AnalysisType.FILESYSTEM_RECOVERY else 0,
        hints=hints_json
    )
    db.session.add(analysis)
    db.session.commit()
    return jsonify(analysis_to_dict(analysis)), 201


@blueprint.route('/artefacts/<string:uuid>/analysis', methods=['GET'])
@require_auth('read_only')
def get_artefact_analyses(uuid):
    artefact = _get_artefact_or_404(uuid)
    analyses = Analysis.query.filter_by(artefact_id=artefact.id).order_by(Analysis.id.desc()).all()
    if not analyses:
        return jsonify({'analyses': []})

    # Check restrictions after reading history so the gate applies to the
    # details just loaded, even if restrictions changed during the read.
    user, sees_all = _api_viewer()
    include_details = sees_all or not analysis_details_blocked_for_artefact(user, artefact)
    return jsonify({
        'analyses': [analysis_to_dict(a, include_details=include_details) for a in analyses],
    })


@blueprint.route('/analysis/<string:uuid>', methods=['GET'])
@require_auth('read_only')
def get_analysis(uuid):
    analysis = _get_analysis_or_404(uuid=uuid)
    return jsonify(_analysis_to_dict_for_reader(analysis))


@blueprint.route('/artefacts/<string:uuid>/analysis/tree', methods=['GET'])
@require_auth('read_only')
def get_artefact_analysis_tree(uuid):
    """Return the full derivation tree for an artefact.

    Recursively walks: artefact -> analyses -> produced_artefacts -> analyses -> ...
    """
    artefact = _get_artefact_or_404(uuid)
    user, sees_all = _api_viewer()
    visible = set(visible_derived_artefact_ids(artefact, user, sees_all=sees_all))
    return jsonify({'artefact': analysis_tree_node(
        artefact, visible_ids=visible, analysis_serializer=_analysis_to_dict_for_reader
    )})


@blueprint.route('/artefacts/<string:uuid>/processing-tree', methods=['GET'])
@require_auth('read_only')
def get_artefact_processing_tree(uuid):
    """Return the full processing tree for an artefact.

    Always navigates to the root artefact of the given UUID.  Returns a
    nested structure grouping analyses by artefact, with path-bearing
    analyses (archive extract, format convert, etc.) grouped under their
    file-path context.
    """
    artefact = _get_artefact_or_404(uuid)
    root = artefact.root_artefact
    user, sees_all = _api_viewer()
    visible = set(visible_derived_artefact_ids(root, user, sees_all=sees_all))
    # A derived artefact can be viewable while its root is independently private;
    # the processing tree is a root-level view, so refuse it when the root itself
    # is not viewable rather than leak the private root and its subtree.
    if root.id not in visible:
        abort(404)
    return jsonify(processing_tree_to_dict(
        root, visible_ids=visible, analysis_serializer=_analysis_to_dict_for_reader
    ))


@blueprint.route('/artefacts/<string:uuid>/analysis/recursive', methods=['GET'])
@require_auth('read_only')
def get_artefact_analyses_recursive(uuid):
    """Return all analyses for an artefact and all its descendants (flat list).

    Optional query param: ?status=failed to filter by status.
    """
    artefact = _get_artefact_or_404(uuid)
    user, sees_all = _api_viewer()
    visible = set(visible_derived_artefact_ids(artefact, user, sees_all=sees_all))
    analyses = collect_all_analyses(artefact, visible_ids=visible)

    status_filter = request.args.get('status')
    if status_filter:
        try:
            target_status = AnalysisStatus(status_filter)
        except ValueError:
            return error_response(f'Invalid status: {status_filter}')
        analyses = [a for a in analyses if a.status == target_status]

    total = len(analyses)
    failed = sum(1 for a in analyses if a.status == AnalysisStatus.FAILED)

    return jsonify({
        'artefact_uuid': artefact.uuid,
        'artefact_label': artefact.label,
        'analyses': [
            _analysis_to_dict_for_reader(a, include_artefact=True) for a in analyses
        ],
        'total': total,
        'failed': failed,
    })


@blueprint.route('/analysis/failures', methods=['GET'])
@require_auth('read_only')
def search_failed_analyses():
    """Search failed analyses system-wide with optional filters.

    Query params: analysis_type, tool_name, since, until, error, page, per_page.
    """
    _user, _sees_all = _api_viewer()
    query = (
        Analysis.query
        .join(Artefact, Analysis.artefact_id == Artefact.id)
        .join(Item, Artefact.item_id == Item.id)
        .filter(Analysis.status == AnalysisStatus.FAILED)
        .filter(artefact_visibility_clause(_user, sees_all=_sees_all))
    )

    analysis_type = request.args.get('analysis_type')
    if analysis_type:
        try:
            at = AnalysisType(analysis_type)
        except ValueError:
            return error_response(f'Invalid analysis_type: {analysis_type}')
        query = query.filter(Analysis.analysis_type == at)

    tool_name = request.args.get('tool_name')
    if tool_name:
        query = query.filter(Analysis.tool_name == tool_name)

    since = request.args.get('since')
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError:
            return error_response(f'Invalid since date: {since}')
        query = query.filter(Analysis.completed_at >= since_dt)

    until = request.args.get('until')
    if until:
        try:
            until_dt = datetime.fromisoformat(until)
        except ValueError:
            return error_response(f'Invalid until date: {until}')
        query = query.filter(Analysis.completed_at <= until_dt)

    error_pattern = request.args.get('error')
    if error_pattern:
        query = query.filter(Analysis.error_message.ilike(f'%{error_pattern}%'))

    # Re-use the explicit join above for eager loading rather than emitting
    # a second pair of aliased joins via joinedload().
    query = query.options(
        contains_eager(Analysis.artefact).contains_eager(Artefact.item)
    ).order_by(Analysis.completed_at.desc())

    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 50, type=int), 200)
    offset = (page - 1) * per_page

    total = query.count()
    analyses = query.offset(offset).limit(per_page).all()

    return jsonify({
        'failures': [
            _analysis_to_dict_for_reader(a, include_artefact=True) for a in analyses
        ],
        'total': total,
        'page': page,
        'per_page': per_page,
    })


def _worker_analysis_capability_clause():
    if request.headers.get(CONVERSION_BATCH_WORKER_HEADER) == '1':
        return true()
    return ~and_(
        Analysis.analysis_type == AnalysisType.FORMAT_CONVERT,
        func.coalesce(Analysis.hints, '').contains(f'"{HintKey.CONVERSION_FILE_IDS}"', autoescape=True),
    )


@blueprint.route('/analysis/<int:id>', methods=['PUT'])
@require_auth('read_write')
def update_analysis(id):
    """
    Update analysis (used by worker).

    Supports atomic claiming: if claim_worker=True and status='running',
    uses an atomic database UPDATE to ensure only one worker can claim
    a job. This prevents race conditions when multiple workers try to
    claim the same job.
    """
    data, error = _json_object(required=True)
    if error:
        return error

    nul_error = _nul_error(data, [
        'tool_name', 'tool_version', 'output_url', 'output_path',
        'summary', 'details', 'error_message', 'progress_message',
    ])
    if nul_error:
        return nul_error

    # Fields that drive the analysis lifecycle, downstream behaviour, or
    # operator-visible audit data may only be set by the worker process.
    # Ordinary read_write API keys cannot impersonate the worker by mutating
    # these values.
    _WORKER_ONLY_FIELDS = {
        'output_path', 'status', 'success', 'details',
        'tool_name', 'tool_version', 'summary', 'error_message', 'output_url',
        'progress_message', 'progress_current', 'progress_total',
    }
    worker = _is_worker_request()
    for _f in _WORKER_ONLY_FIELDS:
        if _f in data and not worker:
            return error_response(f'Only the worker may set {_f!r}', 403)

    # Handle atomic claim attempt using database-level atomicity
    if data.get('claim_worker') and data.get('status') == 'running':
        if not worker:
            return error_response('Only the worker may claim analysis jobs', 403)
        # Use atomic UPDATE with WHERE clause to prevent race conditions
        # Only one worker can successfully transition from PENDING to RUNNING
        result = db.session.execute(
            update(Analysis)
            .where(Analysis.id == id)
            .where(Analysis.status == AnalysisStatus.PENDING)
            .where(_worker_analysis_capability_clause())
            .values(status=AnalysisStatus.RUNNING, started_at=datetime.now(timezone.utc).replace(tzinfo=None))
        )

        # Deferred re-analysis: a re-analyse queues a CLEANUP job that stands in
        # for the destructive reset, leaving the previous run's results visible
        # until this moment.  Now that the trigger is claimed, apply the reset
        # and queue the replacement analyses in the SAME transaction as the
        # claim, so the whole swap commits atomically (a crash rolls the claim
        # back and the job is re-claimed later).  The marker is stripped by the
        # reset, so a stale re-claim runs only the leftover storage cleanup.
        if result.rowcount > 0:
            claimed = _get_analysis_or_404(id=id)
            if reanalysis_reset_marker(claimed) is not None:
                apply_deferred_reanalysis_reset(claimed)
        db.session.commit()

        # Fetch the analysis to return (also validates it exists)
        analysis = _get_analysis_or_404(id=id)
        response = analysis_to_dict(analysis)

        # Add 'claimed' field to indicate if THIS request actually claimed it
        response['claimed'] = result.rowcount > 0
        return jsonify(response)

    # Non-claim updates - use standard ORM approach
    analysis = _get_analysis_or_404(id=id)

    if 'status' in data:
        try:
            analysis.status = AnalysisStatus(data['status'])
        except ValueError:
            return error_response('Invalid status')

    for field in ['tool_name', 'tool_version', 'output_url', 'output_path',
                  'success', 'summary', 'details', 'error_message',
                  'progress_message', 'progress_current', 'progress_total']:
        if field in data:
            setattr(analysis, field, data[field])

    if data.get('status') == 'running' and not analysis.started_at:
        analysis.started_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if data.get('status') in ('completed', 'failed'):
        analysis.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)

    # Progress/heartbeat bookkeeping.  The server stamps progress_updated_at
    # (not the worker clock, matching started_at/completed_at) whenever a
    # running job reports progress or sends a bare heartbeat — this timestamp
    # is what heartbeat-based stale detection compares against, so an actively
    # progressing job is never reset as stuck.  On completion the live-progress
    # fields are cleared so finished rows don't carry a stale bar.
    has_progress = any(
        f in data for f in ('progress_message', 'progress_current', 'progress_total')
    )
    # A worker busy on a long job only heartbeats (it stops polling for new
    # work), so its liveness must be recorded here too — otherwise busy workers
    # would be invisible to the fairness cap's worker count.  The recording is
    # deferred to *after* the analysis commit below so its own commit/rollback
    # cannot disturb this status update.
    record_heartbeat = worker and analysis.status == AnalysisStatus.RUNNING and (
        has_progress or data.get('heartbeat'))
    if record_heartbeat:
        analysis.progress_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if data.get('status') in ('completed', 'failed'):
        analysis.progress_message = None
        analysis.progress_current = None
        analysis.progress_total = None
        analysis.progress_updated_at = None

    # On successful completion of specific analysis types, extract structured
    # data from the JSON details blob into indexed search tables.  This runs in
    # the same transaction as the status update so the index rows and the
    # 'completed' status commit atomically — a crash can never leave a completed
    # analysis with missing index rows.  Per-artefact serialisation uses a
    # transaction-scoped advisory lock (not the artefact row lock), so it does
    # not queue behind the heavily-contended artefact FOR UPDATE that
    # request_analysis / produce_artefact take during extraction.
    if data.get('status') == 'completed' and data.get('success'):
        _populate_search_index(analysis)

    try:
        db.session.commit()
    except StaleDataError:
        # The analysis row was cascade-deleted (e.g. item/artefact deleted)
        # between our query and the commit.  This is not a server error —
        # return 404 so the worker's existing 404 handler discards the result.
        db.session.rollback()
        return error_response('Analysis was deleted during update', 404)

    # Record liveness only after the status update has committed, so the
    # heartbeat's own (best-effort) commit/rollback is fully isolated from it.
    if record_heartbeat:
        record_worker_heartbeat(request.headers.get('X-Worker-Id'))

    # After extraction populates the file listing, refresh this artefact's
    # similarity cache so matches appear without a manual rebuild-similarity.
    if data.get('status') == 'completed' and data.get('success'):
        _refresh_similarity(analysis)

    return jsonify(analysis_to_dict(analysis))


def _populate_search_index(analysis):
    populate_search_index_from_analysis(analysis)


# Analysis types that change an artefact's extracted-file set and therefore its
# content-set similarity to other artefacts.
_SIMILARITY_REFRESH_TYPES = frozenset({
    AnalysisType.FILE_EXTRACTION,
    AnalysisType.ARCHIVE_EXTRACT,
})


def _refresh_similarity(analysis):
    """Flag (and, when enabled, eagerly refresh) a just-extracted artefact's
    similarity cache.

    The artefact is always marked ``similarity_dirty`` so a periodic
    ``refresh_dirty`` sweep (``flask refresh-similarity`` / the task runner's
    similarity-delta task) reconciles it even if the eager refresh below is off
    or fails.  When SIMILARITY_AUTO_REFRESH is on (default) a bounded
    SIMILARITY_REFRESH job is also queued so the match appears promptly; that
    job clears the flag on completion.  Best-effort: nothing here may fail the
    worker result-POST.
    """
    if analysis.analysis_type not in _SIMILARITY_REFRESH_TYPES:
        return
    if analysis.artefact_id is None:
        return
    artefact_id = analysis.artefact_id
    try:
        mark_similarity_dirty(artefact_id, commit=False)
        if current_app.config.get('SIMILARITY_AUTO_REFRESH', True):
            queue_similarity_refresh(artefact_id, commit=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'Failed to flag similarity refresh for artefact id %s', artefact_id
        )


@blueprint.route('/analysis/pending', methods=['GET'])
@require_auth('read_only')
def get_pending_analyses():
    """Get pending analyses (for worker).

    Optional query parameter:
        types: comma-separated AnalysisType names to restrict results to
               (e.g. ``?types=FLUX_VISUALISATION,FLUX_DECODE``).
               Unknown names are silently ignored.
    """
    # Worker-only: this is the worker's job-polling endpoint and returns
    # storage paths plus metadata for *every* pending analysis system-wide,
    # with no per-artefact visibility filter.  An ordinary user API key must
    # not be able to enumerate private artefacts (uuids, item slugs, storage
    # locations) through it.  The worker authenticates with the pre-shared key.
    if not _is_worker_request():
        return error_response('Only the worker may poll pending analyses', 403)

    # Record this worker's liveness (idle workers poll continuously even with no
    # work), so the heavy-job fairness cap can size itself to the live fleet.
    record_worker_heartbeat(request.headers.get('X-Worker-Id'))

    # The CLEANUP re-analysis dispatch barrier lives in pending_claimable_query()
    # so the worker poll and the taskrunner claim share identical eligibility.
    #
    # Eager-load everything analysis_to_dict(include_artefact, include_storage)
    # reads off each artefact — item, owner, the upload/output blob (for the
    # storage path), tags and restrictions.  Without this the serialisation
    # lazy-loads ~5 relationships per row; a full 50-row queue polled by several
    # workers every few seconds was firing tens of thousands of point queries a
    # minute against the DB.
    query = pending_claimable_query().options(
        joinedload(Analysis.artefact).joinedload(Artefact.item),
        joinedload(Analysis.artefact).joinedload(Artefact.owner),
        joinedload(Analysis.artefact).joinedload(Artefact.upload_blob),
        joinedload(Analysis.artefact).joinedload(Artefact.output_blob),
        joinedload(Analysis.artefact).selectinload(Artefact.tags),
        joinedload(Analysis.artefact).selectinload(Artefact.restrictions),
    ).filter(_worker_analysis_capability_clause())
    types_param = request.args.get('types', '')
    if types_param:
        requested_names = [t.strip() for t in types_param.split(',') if t.strip()]
        valid_types = [AnalysisType[n] for n in requested_names if n in AnalysisType.__members__]
        if valid_types:
            query = query.filter(Analysis.analysis_type.in_(valid_types))
    analyses = (
        query
        .order_by(Analysis.priority.desc(), Analysis.created_at)
        .limit(50)
        .all()
    )
    # Worker reads storage_path / storage_directory from each artefact to
    # locate the input file (see worker/arcworker/analysis.py).
    return jsonify({'analyses': [
        analysis_to_dict(a, include_artefact=True, include_artefact_storage=True)
        for a in analyses
    ]})


@blueprint.route('/analysis/reset-stale', methods=['POST'])
@require_auth('read_write')
def reset_stale_analyses():
    """Reset RUNNING jobs stuck longer than the stale timeout back to PENDING.

    Called by the worker on startup to recover any jobs left in RUNNING state
    by a previous worker crash.  Also callable by operators via the UI.
    """
    # This re-queues every stale RUNNING job system-wide, including jobs on
    # private artefacts the caller cannot see.  Restrict to the worker (startup
    # crash recovery) or a staff+ operator — an ordinary read_write user must
    # not be able to disrupt the global analysis queue.  Mirrors the staff gate
    # on the UI route (blueprints/analysis.py reset_stale).
    if not _is_worker_request():
        user = getattr(g, 'api_user', None)
        if user is None or not (
                getattr(user, 'is_admin', False) or user.has_permission(UserPermission.STAFF)):
            return error_response('Staff permission required', 403)

    count = reset_stale_analyses_core()
    if count:
        current_app.logger.info(f'Reset {count} stale analysis job(s) to PENDING')
    return jsonify({'reset': count})


# =============================================================================
# Output Files
# =============================================================================

@blueprint.route('/transcode-cache', methods=['GET'])
@require_auth('read_only')
def transcode_cache_lookup():
    """Worker-only: report a prior content-addressed transcode for reuse.

    Media transcoding is content-keyed (see the worker's ``transcode_cached``):
    given the SOURCE file's SHA-256, the transcoder version and the output
    extension, a registered ``OutputBlob`` at the content-addressed path means
    the file has already been transcoded — the worker reuses that output and
    skips ffmpeg.  Returns 404 (the ordinary miss) when nothing is registered
    yet, or when the registered blob's underlying object is gone (a GC race or
    backend eviction) so the worker re-encodes rather than indexing a broken
    output.  Worker-gated: a low-privilege key must not probe stored content.
    """
    if not _is_worker_request():
        return error_response('Worker only', 403)
    sha256 = (request.args.get('sha256') or '').lower()
    tool_version = request.args.get('tool_version') or ''
    ext = request.args.get('ext') or ''
    if not sha256 or not tool_version or not ext:
        return error_response('sha256, tool_version and ext are required', 400)

    subdir = transcode_output_subdir(sha256, tool_version)
    mp4_blob = OutputBlob.query.filter_by(
        storage_path=f'{subdir}/{transcode_movie_name(ext)}').first()
    if mp4_blob is None:
        return error_response('Not cached', 404)
    # Only signal a hit when the bytes are actually still present: a surviving
    # blob row whose object was deleted out-of-band would otherwise have the
    # worker skip the encode and index a permanently-missing output.
    storage = current_app.storage
    if not storage.exists(storage.storage_key('outputs', mp4_blob.storage_path)):
        return error_response('Not cached', 404)
    # A content-addressed dir holds at most one poster (poster.jpg or .png);
    # order for a deterministic pick should a stale sibling ever coexist.
    poster_blob = db.session.scalars(
        db.select(OutputBlob)
        .where(OutputBlob.storage_path.like(transcode_poster_like(subdir)))
        .order_by(OutputBlob.storage_path)
    ).first()
    return jsonify({
        'mp4_output_path': mp4_blob.storage_path,
        'poster_path': poster_blob.storage_path if poster_blob else None,
    })


@blueprint.route('/outputs/<path:filename>', methods=['GET'])
@require_auth('read_only')
def get_output_file(filename):
    """Serve an output file (visualisation, etc.).

    Enforces artefact visibility so a low-privilege user API key cannot pull
    the outputs (visualisations, extracted text, file listings) of a private
    artefact just by knowing the path.  The worker authenticates with the
    pre-shared key and sees everything via _api_viewer()'s sees_all flag.
    Serving is delegated to the shared downloads service (same code path as
    the web endpoint).
    """
    # Enforce visibility + download restrictions on the owning artefact(s).
    # Analysis outputs render the same content as the original bytes, so a caller
    # who cannot bypass the artefact's restrictions must not read its outputs
    # either (the worker key — user is None — is intentionally blocked from
    # restricted bytes).  Content-addressed transcode outputs may be shared by
    # several artefacts; output_access_decision gates against all of them.
    user, sees_all = _api_viewer()
    decision = output_access_decision(filename, user, sees_all=sees_all)
    if decision == 'not_found':
        return error_response('File not found', 404)
    if decision == 'restricted':
        return error_response('Download restricted', 403)

    response = serve_output_file(filename)
    if response is None:
        return error_response('File not found', 404)
    return response


# =============================================================================
# Partitions & Files
# =============================================================================

def _merge_produce_hints(analysis, data):
    """Build the hints dict for follow-on analyses of a derived artefact.

    Starts from the parent analysis's hints (shared by all siblings) and
    overlays any per-artefact hints supplied in the produce-artefact payload.
    Per-artefact hints win on conflict.  Returns None when there are no hints.
    """
    hints = json.loads(analysis.hints) if analysis.hints else {}
    artefact_hints = data.get('hints')
    if isinstance(artefact_hints, dict):
        hints = {**hints, **artefact_hints}
    return hints or None


def _fit(value, maxlen, field):
    """Truncate an over-length worker-supplied string to its DB column width.

    Extracted-file paths are built by prefixing nested-archive paths, and
    filenames / RISC OS attributes come straight from the media, so any of them
    can exceed the column limit.  On PostgreSQL (which, unlike SQLite, enforces
    VARCHAR length) an over-length INSERT raises "value too long"; the worker
    then retries the same batch forever until the stale-recovery machinery
    dead-letters the job.  Truncate defensively and log, matching the
    search-index indexing path.
    """
    if value is not None and len(value) > maxlen:
        current_app.logger.warning(
            'Truncating %s from %d to %d chars: %r…',
            field, len(value), maxlen, value[:60],
        )
        return value[:maxlen]
    return value


@blueprint.route('/analysis/<int:id>/produce-artefact', methods=['POST'])
@require_auth('read_upload')
def produce_artefact(id):
    """
    Create a derived artefact from an analysis result.
    Used by workers when e.g. flux decode produces a sector image.
    The new artefact will automatically have follow-on analyses queued.
    """
    if not _is_worker_request():
        return error_response('Only the worker may register derived artefacts', 403)
    analysis = _get_analysis_or_404(id=id)
    data, error = _json_object(required=True)
    if error:
        return error

    missing = _require_fields(data, 'label', 'original_filename', 'storage_path', 'artefact_type')
    if missing:
        return missing

    nul_error = _nul_error(data, ['label', 'original_filename', 'description', 'storage_path'])
    if nul_error:
        return nul_error

    if not _validate_storage_path(data['storage_path']):
        return error_response('Invalid storage_path')
    blob_storage_path = data.get('blob_storage_path', data['storage_path'])
    if not _validate_storage_path(blob_storage_path):
        return error_response('Invalid blob_storage_path')

    try:
        artefact_type = ArtefactType(data['artefact_type'])
    except ValueError:
        return error_response('Invalid artefact_type')

    # Determine storage directory - derived artefacts default to outputs
    storage_dir_value = data.get('storage_directory', 'outputs')
    try:
        storage_directory = StorageDirectory(storage_dir_value)
    except ValueError:
        storage_directory = StorageDirectory.OUTPUTS

    # Idempotency: if a worker retries (e.g. after a network timeout) and this
    # exact artefact was already registered for this analysis run, return the
    # existing record rather than inserting a duplicate.  The combination of
    # (derived_from_analysis_id, storage_path) uniquely identifies a derived
    # artefact within a single analysis run.
    existing_artefact = Artefact.query.filter_by(
        derived_from_analysis_id=analysis.id,
        storage_path=data['storage_path'],
    ).first()
    if existing_artefact:
        current_app.logger.info(
            f"produce_artefact: returning existing artefact {existing_artefact.uuid} "
            f"(idempotent retry for analysis {analysis.id})"
        )
        # Re-queue follow-on analyses on the existing artefact.  The happy path
        # commits the artefact and its follow-on analyses in two separate
        # transactions; if the first call died in between, the artefact exists
        # with zero analyses and a naive retry would return here without ever
        # queueing them (the derived image would silently never be analysed).
        # queue_analyses_for_artefact skips PENDING/RUNNING duplicates, so this
        # is a no-op on an ordinary duplicate retry.  Mirrors the IntegrityError
        # branch below.
        queued_analyses = []
        if data.get('auto_analyse', True):
            hints = _merge_produce_hints(analysis, data)
            skip_analyses = data.get('skip_analyses') or []
            queue_analyses_for_artefact(existing_artefact, hints, skip_analyses=skip_analyses)
            skip_set = set(skip_analyses)
            queued_analyses = [
                t.value for t in ANALYSIS_MAP.get(existing_artefact.artefact_type, [])
                if t.name not in skip_set
            ]
        return jsonify({
            'artefact': artefact_to_dict(existing_artefact),
            'queued_analyses': queued_analyses,
        }), 200

    # On the first produce_artefact call for this analysis, remove any derived
    # artefacts that were created by a previous analysis of the same type on the
    # same source artefact (e.g. re-running PARTITION_DETECT).  We detect "first
    # call" by checking whether any artefacts are already linked to this analysis;
    # subsequent calls within the same run are harmless because the old ones are
    # already gone by then.
    already_produced = Artefact.query.filter_by(
        derived_from_analysis_id=analysis.id
    ).count()

    if already_produced == 0:
        # Only clean up artefacts from completed or failed analyses.
        # Excluding PENDING/RUNNING prevents concurrent sibling workers (e.g.
        # multiple archive_extract jobs for different nested archives of the same
        # parent) from treating each other's newly-created artefacts as "prior"
        # and racing to delete them, causing FK violations.
        prior_derived = (
            Artefact.query
            .join(Analysis, Artefact.derived_from_analysis_id == Analysis.id)
            .filter(
                Artefact.parent_artefact_id == analysis.artefact_id,
                Analysis.analysis_type == analysis.analysis_type,
                Artefact.derived_from_analysis_id != analysis.id,
                Analysis.status.in_([AnalysisStatus.COMPLETED, AnalysisStatus.FAILED]),
            )
            .all()
        )
        # Use no_autoflush to prevent SQLAlchemy from flushing pending deletes
        # mid-loop when lazy-loading derived_artefacts inside delete_artefact_files.
        with db.session.no_autoflush:
            # Pre-collect every ID being deleted (across all priors and their
            # subtrees) so _delete_artefact_files treats siblings as "being
            # deleted" and does not skip a shared blob because a sibling that
            # hasn't been flushed yet appears as an external reference.
            all_prior_ids: set[int] = set()
            stack = list(prior_derived)
            while stack:
                node = stack.pop()
                all_prior_ids.add(node.id)
                stack.extend(node.derived_artefacts)
            processed_blobs: set = set()
            for prior in prior_derived:
                current_app.logger.info(
                    f"Removing prior derived artefact {prior.uuid} "
                    f"(from previous {enum_value(analysis.analysis_type)} analysis) "
                    f"before re-run"
                )
                delete_artefact_files(prior, deleting_ids=all_prior_ids,
                                      processed_blobs=processed_blobs)
                db.session.delete(prior)
        if prior_derived:
            db.session.flush()

    # Create derived artefact
    artefact = Artefact(
        item_id=analysis.artefact.item_id,
        label=_fit(data['label'], 255, 'Artefact.label'),
        artefact_type=artefact_type,
        type_overridden=False,
        description=data.get('description'),
        original_filename=_fit(data['original_filename'], 255, 'Artefact.original_filename'),
        storage_path=data['storage_path'],
        storage_directory=storage_directory,
        file_size=data.get('file_size'),
        mime_type=_fit(data.get('mime_type'), 100, 'Artefact.mime_type'),
        parent_artefact_id=analysis.artefact_id,
        derived_from_analysis_id=analysis.id,
        # Derived artefacts inherit the source artefact's owner and privacy flag.
        # Item-level privacy descends automatically via Item.private_effective, but
        # artefact-level is_private must be copied explicitly to avoid exposing a
        # private artefact's derived outputs when the parent item is public.
        owner_id=analysis.artefact.owner_id,
        is_private=analysis.artefact.is_private,
    )
    blob, blob_created = assign_blob(
        artefact, storage_directory, blob_storage_path,
        data.get('file_size'), data.get('sha256'), data.get('md5'),
        logical_storage_path=data['storage_path'],
    )
    if (blob is not None and not blob_created
            and blob.storage_path != blob_storage_path):
        try:
            current_app.storage.delete(current_app.storage.storage_key(
                storage_directory.value, blob_storage_path
            ))
        except Exception:
            current_app.logger.warning(
                "Failed to remove duplicate derived object %s/%s",
                storage_directory.value, blob_storage_path,
            )
    
    db.session.add(artefact)
    try:
        db.session.flush()  # assigns artefact.id before slug generation
    except IntegrityError:
        db.session.rollback()
        existing = Artefact.query.filter_by(
            derived_from_analysis_id=analysis.id,
            storage_path=data["storage_path"],
        ).first()
        if not existing:
            return error_response('Failed to create derived artefact (integrity error)', 500)
        # Re-queue analyses on the artefact already registered for this analysis/path.
        # queue_analyses_for_artefact skips PENDING/RUNNING duplicates, so this
        # is safe to call even if some analyses are already active.
        queued_analyses = []
        if data.get('auto_analyse', True):
            hints = _merge_produce_hints(analysis, data)
            skip_analyses = data.get('skip_analyses') or []
            queue_analyses_for_artefact(existing, hints, skip_analyses=skip_analyses)
            skip_set = set(skip_analyses)
            queued_analyses = [
                t.value for t in ANALYSIS_MAP.get(artefact_type, [])
                if t.name not in skip_set
            ]

        return jsonify({
            'artefact': artefact_to_dict(existing),
            'queued_analyses': queued_analyses,
        }), 200

    # Generate slug and commit artefact atomically.
    artefact.slug = ensure_unique_slug(generate_slug(artefact.label), Artefact, scope_filter={'item_id': analysis.artefact.item_id})
    db.session.commit()

    # Queue follow-on analyses unless the caller will handle that explicitly
    queued_analyses = []
    if data.get('auto_analyse', True):
        hints = _merge_produce_hints(analysis, data)
        skip_analyses = data.get('skip_analyses') or []
        queue_analyses_for_artefact(artefact, hints, skip_analyses=skip_analyses)
        skip_set = set(skip_analyses)
        queued_analyses = [t.value for t in ANALYSIS_MAP.get(artefact_type, []) if t.name not in skip_set]

    return jsonify({
        'artefact': artefact_to_dict(artefact),
        'queued_analyses': queued_analyses
    }), 201


@blueprint.route('/artefacts/<string:uuid>/partitions', methods=['POST'])
@require_auth('read_upload')
def add_partition(uuid):
    if not _is_worker_request():
        return error_response('Only the worker may register partitions', 403)
    artefact = _get_artefact_or_404(uuid)
    data, error = _json_object(required=True)
    if error:
        return error
    try:
        filesystem = FilesystemType(data.get('filesystem', 'unknown'))
    except ValueError:
        return error_response('Invalid filesystem')

    partition_index = data.get('partition_index', 0)

    # Delete ALL existing partitions with this index (handles duplicates from previous runs)
    existing_partitions = Partition.query.filter_by(
        artefact_id=artefact.id,
        partition_index=partition_index
    ).all()

    if existing_partitions:
        # Delete all existing partitions (cascade will delete all files)
        for existing in existing_partitions:
            current_app.logger.info(f"Deleting existing partition {existing.uuid} (index {partition_index}) for artefact {uuid}")
            db.session.delete(existing)
        db.session.flush()  # Ensure deletes are processed before creating new one

    # total_files is owned by the incremental counter in add_files() (see the
    # comment there): seeding it here as well as incrementing per batch would
    # double-count the listing.  total_bytes has no incremental path, so it
    # stays a registration-time snapshot.
    partition = Partition(artefact_id=artefact.id, partition_index=partition_index,
                          label=data.get('label'), filesystem=filesystem,
                          container_format=data.get('container_format'),
                          archive_comment=data.get('archive_comment'),
                          total_bytes=data.get('total_bytes'))
    db.session.add(partition)
    db.session.commit()
    return jsonify(partition_to_dict(partition)), 201


@blueprint.route('/partitions/<string:uuid>', methods=['GET'])
@require_auth('read_only')
def get_partition(uuid):
    """Get partition details by UUID."""
    partition = _get_partition_or_404(uuid)
    return jsonify(partition_to_dict(partition))


@blueprint.route('/partitions/<string:uuid>/files', methods=['POST'])
@require_auth('read_upload')
def add_files(uuid):
    if not _is_worker_request():
        return error_response('Only the worker may register extracted files', 403)
    partition = _get_partition_or_404(uuid)

    data, error = _json_object(required=True)
    if error:
        return error
    if 'files' not in data:
        return error_response('files array required')

    _lock_live_artefact(partition.artefact_id, _FILE_REGISTRATION_LOCK_NAMESPACE)
    if db.session.get_bind().dialect.name == 'postgresql':
        # A previous registration may have changed these counters while
        # this request waited for the registration advisory lock.
        partition = db.session.scalar(
            select(Partition).where(Partition.id == partition.id)
            .execution_options(populate_existing=True)
        )
        if partition is None:
            abort(404)

    # Resolve the final (possibly archive-nested) path for each incoming file up
    # front so parent lookup, duplicate detection and known-file matching all
    # run as single batch queries instead of one query per file.  A partition
    # listing can contain thousands of files; the per-file N+1 pattern here was
    # slow enough under concurrent extraction to blow the worker's HTTP timeout.
    incoming = [f for f in data['files']
                if 'path' in f and 'filename' in f]

    # Batch-load the parent archive rows this request refers to.  Only the path
    # and is_archive flag are needed, so select those columns rather than whole
    # ORM objects.  In an ARCHIVE_EXTRACT batch every file carries a
    # parent_file_id, so the previous per-file lookup ran once per file (up to
    # batch_size=100 per request, ~20k point SELECTs for a large nested archive).
    #
    # Relies on parent_file_id always naming an already-committed row: the
    # worker learns the id from an earlier registration's response, so a parent
    # is never created in the same batch as its children.  Unlike the session.get()
    # this replaced, a query does not see unflushed instances -- a same-batch
    # parent would silently fail to nest rather than erroring.
    parent_ids = {f['parent_file_id'] for f in incoming if f.get('parent_file_id')}
    parent_by_id = {}
    if parent_ids:
        parent_by_id = {
            row.id: row
            for row in db.session.query(
                ExtractedFile.id, ExtractedFile.path, ExtractedFile.is_archive
            )
            .filter(ExtractedFile.id.in_(parent_ids))
            .all()
        }

    candidates = []
    for f in incoming:
        entry_type = f.get('entry_type')
        if entry_type is None:
            entry_type = 'directory' if f.get('is_directory') else 'regular'
        if not isinstance(entry_type, str) or entry_type not in {
                'regular', 'directory', 'symlink', 'block', 'character', 'fifo', 'socket'}:
            return error_response('Invalid entry_type')
        metadata = f.get('unix_metadata')
        if metadata is not None and (not isinstance(metadata, dict) or len(json.dumps(metadata)) > 16384):
            return error_response('Invalid unix_metadata')
        f = dict(f, entry_type=entry_type, is_directory=entry_type == 'directory')
        if entry_type != 'regular':
            # Non-content entries must never acquire hashes or hash-database matches.
            f.update(dict.fromkeys(('md5', 'sha1', 'sha256', 'tlsh')))
            f['file_size'] = None
        # If this file was extracted from an archive (has parent_file_id),
        # nest it under the parent archive's path so the archive appears
        # as a virtual directory in the UI.
        path = f['path']
        parent_file_id = f.get('parent_file_id')
        if parent_file_id:
            parent_file = parent_by_id.get(parent_file_id)
            if parent_file and parent_file.is_archive:
                if not path.startswith(parent_file.path + '/'):
                    path = parent_file.path + '/' + path

        candidates.append((path, f))

    # Single query for all paths already present in this partition (duplicate
    # guard), instead of one SELECT per incoming file.  Capture the row id too:
    # the worker needs the id of every incoming file (added or pre-existing) so
    # it can queue per-archive ARCHIVE_EXTRACT jobs without a second round-trip.
    existing_id_by_path = {}
    if candidates:
        incoming_paths = {path for path, _ in candidates}
        existing_id_by_path = {
            row.path: row.id
            for row in db.session.query(ExtractedFile.id, ExtractedFile.path)
            .filter(
                ExtractedFile.partition_id == partition.id,
                ExtractedFile.path.in_(incoming_paths),
            )
            .all()
        }
    existing_paths = set(existing_id_by_path)

    # Single batch query to match every incoming file against active hash
    # databases, replacing the per-file find_known_file() N+1 pattern.
    known_matches = find_known_files_for_records([f for _, f in candidates])

    added = 0
    added_unique = 0
    skipped = 0
    seen_paths = set()
    # id keyed by the worker's *original* incoming path (f['path']), before any
    # archive nesting is applied below — that is the key the worker can map back
    # to the file dicts it holds in memory.  Pre-existing rows are filled in now;
    # freshly-created rows are filled in after the commit assigns their ids.
    id_by_incoming_path = {}
    created = []  # (incoming_path, ExtractedFile) awaiting a post-commit id
    for (path, f), known in zip(candidates, known_matches, strict=True):
        # Guard against both pre-existing rows and duplicates within this batch.
        if path in existing_paths or path in seen_paths:
            skipped += 1
            if path in existing_id_by_path:
                id_by_incoming_path[f['path']] = existing_id_by_path[path]
            continue
        seen_paths.add(path)

        modified_time = None
        modified_time_str = f.get('modified_time')
        if modified_time_str:
            try:
                modified_time = datetime.fromisoformat(modified_time_str)
            except (ValueError, TypeError):
                pass

        ef = ExtractedFile(
            partition_id=partition.id,
            path=_fit(path, 1000, 'ExtractedFile.path'),
            filename=_fit(f['filename'], 255, 'ExtractedFile.filename'),
            extension=_fit(f.get('extension'), 255, 'ExtractedFile.extension'),
            file_size=f.get('file_size'),
            modified_time=modified_time,
            entry_type=f['entry_type'],
            unix_metadata=f.get('unix_metadata'),
            md5=f.get('md5'),
            sha1=f.get('sha1'),
            sha256=f.get('sha256'),
            tlsh=f.get('tlsh'),
            # Archive support fields
            is_directory=f.get('is_directory', False),
            risc_os_filetype=f.get('risc_os_filetype'),
            load_address=f.get('load_address'),
            exec_address=f.get('exec_address'),
            attributes=_fit(f.get('attributes'), 50, 'ExtractedFile.attributes'),
            parent_file_id=f.get('parent_file_id'),
            extraction_depth=f.get('extraction_depth', 0)
        )

        if known is not None:
            ef.known_file_id = known.id
        else:
            added_unique += 1
        db.session.add(ef)
        created.append((f['path'], ef))
        added += 1

    # Update the partition counters incrementally rather than re-running two
    # COUNT(*) scans over the (growing) partition on every batch.  A large disc
    # is registered as many sequential 100-file batches; the per-batch full
    # counts made each request progressively slower and, under concurrent
    # extraction, helped saturate the sync worker pool until other workers'
    # requests timed out.  Duplicates are already filtered above, so the row
    # delta for this batch is exactly `added` (of which `added_unique` are not
    # known-file matches).
    partition.total_files = (partition.total_files or 0) + added
    partition.unique_files = (partition.unique_files or 0) + added_unique
    try:
        # Flush to assign the new rows' ids, then read them while the instances
        # are still live.  commit() expires every instance, so collecting ids
        # afterwards made each `ef.id` re-SELECT that entire row -- one full-row
        # query per registered file, the heaviest N+1 on this endpoint.
        db.session.flush()
        for incoming_path, ef in created:
            id_by_incoming_path[incoming_path] = ef.id
        db.session.commit()
    except OperationalError as exc:
        db.session.rollback()
        # pgcode '40P01' is DeadlockDetected — return 503 so the worker can
        # retry rather than waiting for the stale-job timeout to fire.
        if getattr(exc.orig, 'pgcode', None) == '40P01':
            return error_response('Deadlock detected, please retry', 503)
        raise

    # Auto-apply restrictions from flagged hash databases.  This is a no-op
    # unless some active hash database has a restriction_type set, but the full
    # implementation re-scans every known file across all of the artefact's
    # partitions — O(files) work that, repeated per batch, becomes O(files²)
    # over a large disc.  Gate it behind a single cheap existence check so the
    # common case (no flagged databases) costs one indexed lookup instead.
    if added > 0 and _has_restricting_hash_database():
        apply_database_restrictions(partition.artefact)

    # id_by_incoming_path was filled in above (pre-commit, at flush time) and
    # holds the id of every incoming file keyed by its original path, so the
    # worker can fold archive detection into registration (queue ARCHIVE_EXTRACT
    # per archive with the file id) instead of re-scanning the partition.
    response = {
        'added': added,
        'files': [{'id': fid, 'path': p} for p, fid in id_by_incoming_path.items()],
    }
    if skipped > 0:
        response['skipped'] = skipped
        current_app.logger.info(f"Skipped {skipped} duplicate files for partition {uuid}")
    return jsonify(response)


@blueprint.route('/partitions/<string:uuid>/files', methods=['GET'])
@require_auth('read_only')
def get_partition_files(uuid):
    partition = _get_partition_or_404(uuid)
    show_known = request.args.get('show_known', 'false').lower() == 'true'
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 100, type=int)

    query = ExtractedFile.query.options(joinedload(ExtractedFile.restrictions)).filter_by(partition_id=partition.id)
    if not show_known:
        query = query.filter(ExtractedFile.known_file_id.is_(None))

    # Filter by is_archive if specified (callers can request only/never archives)
    is_archive_param = request.args.get('is_archive')
    if is_archive_param is not None:
        query = query.filter(ExtractedFile.is_archive == (is_archive_param.lower() == 'true'))

    # Narrow to a specific archive extraction context (pushed down from worker
    # to avoid transferring the entire partition just to filter in Python).
    path_prefix_param = request.args.get('path_prefix')
    extraction_depth_param = request.args.get('extraction_depth', type=int)
    if path_prefix_param is not None:
        query = query.filter(ExtractedFile.path.startswith(path_prefix_param + '/'))
    if extraction_depth_param is not None:
        query = query.filter(ExtractedFile.extraction_depth == extraction_depth_param)

    file_ids_param = request.args.get('file_ids')
    if file_ids_param is not None:
        try:
            file_ids = [int(value) for value in file_ids_param.split(',', MAX_CONVERSION_FILE_IDS)]
        except ValueError:
            return error_response('Invalid file_ids')
        if len(file_ids) > MAX_CONVERSION_FILE_IDS or any(not 0 < fid < 2**63 for fid in file_ids):
            return error_response('Invalid file_ids')
        query = query.filter(ExtractedFile.id.in_(file_ids))

    pagination = query.order_by(ExtractedFile.path).paginate(page=page, per_page=per_page)
    return jsonify({
        'files': [file_to_dict(f) for f in pagination.items],
        'total': pagination.total, 'page': page, 'per_page': per_page, 'pages': pagination.pages
    })


@blueprint.route('/files/<int:file_id>/mark_archive', methods=['POST'])
@require_auth('read_upload')
def mark_file_as_archive(file_id):
    """Mark a file as an archive and update its metadata."""
    file = _get_extracted_file_or_404(id=file_id)
    data, error = _json_object(required=True)
    if error:
        return error

    file.is_archive = data.get('is_archive', True)
    if 'archive_format' in data:
        file.archive_format = data.get('archive_format')
    if 'archive_comment' in data:
        file.archive_comment = data.get('archive_comment')

    db.session.commit()
    return jsonify(file_to_dict(file))


@blueprint.route('/files/<int:file_id>', methods=['GET'])
@require_auth('read_only')
def get_extracted_file(file_id):
    if not _is_worker_request():
        return error_response('Only the worker may access files by integer ID', 403)
    file = _get_extracted_file_or_404(id=file_id)
    return jsonify(file_to_dict(file))


# =============================================================================
# Lookup
# =============================================================================

@blueprint.route('/lookup', methods=['GET'])
@require_auth('read_only')
def lookup_by_external():
    system_name = request.args.get('system')
    external_id = request.args.get('external_id')
    if not system_name or not external_id:
        return error_response('system and external_id required')
    
    system = ExternalSystem.query.filter_by(name=system_name).first()
    if not system:
        return error_response('External system not found', 404)
    
    ref = ExternalReference.query.filter_by(system_id=system.id, external_id=external_id).first()
    if not ref:
        return error_response('Reference not found', 404)

    _require_view_item(ref.item)
    user, sees_all = _api_viewer()
    visible_artefacts = (
        Artefact.query.join(Item, Artefact.item_id == Item.id)
        .filter(Artefact.item_id == ref.item.id)
        .filter(artefact_visibility_clause(user, sees_all=sees_all))
        .all()
    )
    return jsonify(item_to_dict(ref.item, include_artefacts=True, _artefacts=visible_artefacts))


@blueprint.route('/hash-lookup', methods=['GET'])
@require_auth('read_only')
def hash_lookup():
    raw_md5 = request.args.get('md5')
    raw_sha1 = request.args.get('sha1')
    if not raw_md5 and not raw_sha1:
        return error_response('md5 or sha1 required')

    # Canonical empty-file digests are not meaningful lookup targets.  Drop
    # them individually so a request carrying an empty MD5 plus a real SHA-1
    # still looks up the SHA-1, and never filter ExtractedFiles by an empty
    # digest (which would report every zero-length file as "found").
    md5 = matchable_hash(raw_md5)
    sha1 = matchable_hash(raw_sha1)
    if not md5 and not sha1:
        return jsonify({'known_file': None, 'found_in': []})

    known = find_known_file(md5=md5, sha1=sha1)
    query = ExtractedFile.query
    if md5:
        query = query.filter(ExtractedFile.md5 == md5)
    elif sha1:
        query = query.filter(ExtractedFile.sha1 == sha1)
    
    _user, _sees_all = _api_viewer()
    extracted = query.options(
        joinedload(ExtractedFile.partition).joinedload(Partition.artefact).joinedload(Artefact.item)
    ).join(Partition, ExtractedFile.partition_id == Partition.id) \
     .join(Artefact, Partition.artefact_id == Artefact.id) \
     .join(Item, Artefact.item_id == Item.id) \
     .filter(artefact_visibility_clause(_user, sees_all=_sees_all)) \
     .all()
    return jsonify({
        'known_file': known_file_to_dict(known) if known else None,
        'found_in': [{'artefact_id': f.partition.artefact_id, 'item_id': f.partition.artefact.item_id,
                      'item_name': f.partition.artefact.item.name, 'path': f.path} for f in extracted]
    })


# =============================================================================
# Taxonomy
# =============================================================================

@blueprint.route('/platforms', methods=['GET'])
@require_auth('read_only')
def list_platforms():
	"""List all platforms."""
	platforms = Platform.query.order_by(Platform.name).all()
	return jsonify({'platforms': [
		{'id': p.id, 'name': p.name, 'description': p.description,
		 'parent_id': p.parent_id}
		for p in platforms
	]})


@blueprint.route('/categories', methods=['GET'])
@require_auth('read_only')
def list_categories():
	"""List all categories."""
	categories = Category.query.order_by(Category.name).all()
	return jsonify({'categories': [
		{'id': c.id, 'name': c.name, 'description': c.description,
		 'parent_id': c.parent_id}
		for c in categories
	]})


@blueprint.route('/tags', methods=['GET'])
@require_auth('read_only')
def list_tags():
	"""List all tags."""
	tags = Tag.query.order_by(Tag.name).all()
	return jsonify({'tags': [
		{'id': t.id, 'name': t.name}
		for t in tags
	]})


# =============================================================================
# File Upload
# =============================================================================

@blueprint.route('/items/<string:item_uuid>/artefacts/upload', methods=['POST'])
@require_auth('read_upload')
def upload_artefact(item_uuid):
	"""
	Upload a file as a new artefact on an item.

	Accepts multipart form data with:
	  - file: the file to upload (required)
	  - label: display label for the artefact (required)
	  - artefact_type: override auto-detection (optional, default 'auto')
	  - description: artefact description (optional)
	  - is_private: whether the new artefact is private (optional, default false)
	  - auto_analyse: queue automatic analyses (optional, default 'true')

	Returns the created artefact JSON with 201 status.
	"""
	item = _get_item_or_404(item_uuid)
	manage_error = _require_manage_item_content(item)
	if manage_error:
		return manage_error

	if 'file' not in request.files:
		return error_response('No file provided')
	file = request.files['file']
	if file.filename == '':
		return error_response('No file selected')

	label = request.form.get('label')
	if not label:
		return error_response('Label is required')

	# Save file with UUID-based name
	try:
		storage_name, file_size = save_uploaded_file(file)
	except OSError as exc:
		return error_response(f'Storage backend unavailable: {exc}', 503)

	# Determine artefact type: use override if provided, otherwise auto-detect
	type_override = request.form.get('artefact_type', 'auto')
	type_overridden = False
	if type_override and type_override != 'auto':
		try:
			artefact_type = ArtefactType(type_override)
			type_overridden = True
		except ValueError:
			return error_response(f'Invalid artefact_type: {type_override}')
	else:
		artefact_type = detect_artefact_type(file.filename)

	# Compute hashes via storage backend
	storage_key = current_app.storage.storage_key('uploads', storage_name)
	try:
		md5, sha256 = compute_file_hashes(storage_key, use_storage=True)
	except OSError as exc:
		return error_response(f'Storage backend unavailable (hash): {exc}', 503)

	# Preserve original filename
	original_filename = secure_filename(file.filename) or 'unnamed'

	# Parse optional hints (JSON string from form field) before creating
	# anything, so an invalid request leaves no artefact behind.
	hints = None
	hints_raw = request.form.get('hints')
	if hints_raw:
		try:
			hints = json.loads(hints_raw)
			if not isinstance(hints, dict):
				return error_response('hints must be a JSON object')
		except json.JSONDecodeError:
			return error_response('hints must be valid JSON')
	try:
		hints = normalize_default_filetype_hint(hints)
	except ValueError as exc:
		return error_response(str(exc))

	auto_analyse = request.form.get('auto_analyse', 'true').lower() != 'false'

	# Honour the documented is_private flag and attribute ownership to the
	# uploader (the web path does both) — otherwise a client requesting a private
	# artefact on a public item silently gets a world-visible one.
	api_user, _ = _api_viewer()
	is_private = request.form.get('is_private', 'false').strip().lower() in ('true', '1', 'yes', 'on')

	# Duplicate check, artefact + slug + analysis queue (single transaction),
	# and orphan-file cleanup on failure all happen in the shared pipeline.
	outcome = ingest_uploaded_artefact(
		item,
		label=label,
		artefact_type=artefact_type,
		type_overridden=type_overridden,
		original_filename=original_filename,
		storage_name=storage_name,
		file_size=file_size,
		md5=md5,
		sha256=sha256,
		description=request.form.get('description'),
		hints=hints,
		owner_id=api_user.id if api_user is not None else None,
		is_private=is_private,
		queue=QUEUE_FULL if auto_analyse else QUEUE_NONE,
	)
	result = artefact_to_dict(outcome.artefact)
	result['queued_analyses'] = [
		t.value for t in outcome.queued_analyses
		if t != AnalysisType.CHECKSUM_COMPUTE
	]
	return jsonify(result), 201


# =============================================================================
# Chunked Upload
# =============================================================================
#
# Protocol:
#   POST /api/uploads/chunked/init                              → {upload_uuid}
#   POST /api/uploads/chunked/<upload_uuid>/chunk/<chunk_index> → {received, chunk}
#   GET  /api/uploads/chunked/<upload_uuid>/status              → {received_chunks, total_chunks}
#   POST /api/uploads/chunked/<upload_uuid>/complete            → (same 201 JSON as /artefacts/upload)
#
# Chunks are stored locally under <instance_path>/.chunks/<upload_uuid>/ regardless
# of the active storage backend (local or S3).  On /complete they are assembled
# into a tempfile and pushed via storage.put(), mirroring save_uploaded_file().

# The chunk storage/assembly mechanics live in services/chunked_upload.py so the
# web blueprint (session-authenticated browser uploads) shares one implementation.


def _load_chunk_meta(upload_uuid):
    """Load a chunk session's meta, enforcing existence and caller ownership.

    Returns (meta, None) or (None, error_response).  Sessions are bound to their
    creating user (``creator_user_id`` in meta); the worker key never creates
    sessions, so a session with no recorded creator imposes no extra constraint.
    A session owned by someone else is reported as 404 so it is
    indistinguishable from a nonexistent one.
    """
    try:
        meta = _chunked.read_meta(upload_uuid)
    except _chunked.ChunkSessionCorrupt:
        return None, error_response('Upload session corrupt', 500)
    if meta is None:
        return None, error_response('Upload session not found', 404)
    creator_id = meta.get('creator_user_id')
    if creator_id is not None:
        user = getattr(g, 'api_user', None)
        if user is None or user.id != creator_id:
            return None, error_response('Upload session not found', 404)
    return meta, None


@blueprint.route('/uploads/chunked/init', methods=['POST'])
@require_auth('read_upload')
def chunked_upload_init():
	"""
	Initialise a chunked upload session.

	Accepts JSON with:
	  - filename: original filename (required)
	  - total_chunks: number of chunks the client will send (required)
	  - item_uuid: target item (required)
	  - label: artefact display label (required)
	  - total_size: total file size in bytes (optional)
	  - artefact_type: override auto-detection (optional, default 'auto')
	  - description: artefact description (optional)
	  - auto_analyse: queue automatic analyses (optional, default true)

	Returns {"upload_uuid": "<hex>"}.
	"""
	data = request.get_json(silent=True) or {}

	filename = data.get('filename', '').strip()
	if not filename:
		return error_response('filename is required')

	try:
		total_chunks = int(data['total_chunks'])
		if total_chunks < 1:
			raise ValueError
	except (KeyError, ValueError, TypeError):
		return error_response('total_chunks must be a positive integer')
	if total_chunks > _chunked.MAX_TOTAL_CHUNKS:
		return error_response(
			f'total_chunks exceeds the maximum of {_chunked.MAX_TOTAL_CHUNKS}')

	# Reject up front when the client already declares an over-size upload.
	# The assembled size is re-checked authoritatively in /complete.
	max_size = _chunked.max_upload_size()
	total_size = data.get('total_size')
	if total_size is not None:
		try:
			if int(total_size) > max_size:
				return error_response(
					f'Upload exceeds the maximum size of {max_size} bytes', 413)
		except (ValueError, TypeError):
			return error_response('total_size must be an integer')

	item_uuid = data.get('item_uuid', '')
	if not item_uuid:
		return error_response('item_uuid is required')
	# Validate item exists
	item = _get_item_or_404(item_uuid)
	manage_error = _require_manage_item_content(item)
	if manage_error:
		return manage_error

	label = data.get('label', '').strip()
	if not label:
		return error_response('label is required')

	hints = data.get('hints')
	if hints is not None and not isinstance(hints, dict):
		return error_response('hints must be a JSON object')
	try:
		hints = normalize_default_filetype_hint(hints)
	except ValueError as exc:
		return error_response(str(exc))

	creator = getattr(g, 'api_user', None)
	upload_uuid = _chunked.init_chunk_session({
		'filename': filename,
		'total_chunks': total_chunks,
		'total_size': data.get('total_size'),
		# The API accepts URL identifiers (short UUID + slug), but async
		# finalise re-resolves by exact UUID in a fresh DB session.  Persist the
		# canonical UUID so both synchronous and asynchronous paths agree.
		'item_uuid': item.uuid,
		'label': label,
		'artefact_type': data.get('artefact_type', 'auto'),
		'description': data.get('description'),
		'is_private': bool(data.get('is_private', False)),
		'auto_analyse': data.get('auto_analyse', True),
		'hints': hints,
		'creator_user_id': creator.id if creator is not None else None,
		'created_at': datetime.now(timezone.utc).isoformat(),
	})
	return jsonify({'upload_uuid': upload_uuid}), 201


@blueprint.route('/uploads/chunked/<string:upload_uuid>/chunk/<int:chunk_index>', methods=['POST'])
@require_auth('read_upload')
def chunked_upload_chunk(upload_uuid, chunk_index):
	"""
	Upload a single chunk.

	The request body must be raw binary (application/octet-stream).
	chunk_index is zero-based.

	Returns {"received": true, "chunk": N}.
	"""
	meta, error = _load_chunk_meta(upload_uuid)
	if error:
		return error

	# Once finalise has been claimed the session is immutable; reject late chunk
	# writes rather than corrupting an in-progress or completed assembly.
	if meta.get('finalize_state') is not None:
		return error_response('Upload is being finalised; no more chunks accepted', 409)

	# chunk_index is a non-negative int (route converter); reject out-of-range
	# indices so a caller cannot scatter junk chunk files that never assemble.
	if chunk_index < 0 or chunk_index >= meta['total_chunks']:
		return error_response('chunk_index out of range', 400)

	_chunked.write_chunk(upload_uuid, chunk_index, request.data)
	return jsonify({'received': True, 'chunk': chunk_index})


@blueprint.route('/uploads/chunked/<string:upload_uuid>/status', methods=['GET'])
@require_auth('read_upload')
def chunked_upload_status(upload_uuid):
	"""
	Query which chunks have been received.

	Returns {"upload_uuid": "...", "total_chunks": N, "received_chunks": [0, 1, ...]}.
	Allows clients to resume after a partial failure.
	"""
	meta, error = _load_chunk_meta(upload_uuid)
	if error:
		return error

	return jsonify({
		'upload_uuid': upload_uuid,
		'total_chunks': meta['total_chunks'],
		'received_chunks': _chunked.received_chunks(upload_uuid),
	})


def _resolve_chunk_artefact_type(meta):
	"""Resolve (artefact_type, type_overridden, original_filename) from meta.

	Returns ((…tuple…), None) or (None, error_response) when the stored
	artefact_type override is invalid.  Shared by the sync and async /complete
	paths and by /complete/status (re-drive).
	"""
	original_filename = secure_filename(meta['filename']) or 'unnamed'
	type_override = meta.get('artefact_type', 'auto')
	type_overridden = False
	if type_override and type_override != 'auto':
		try:
			artefact_type = ArtefactType(type_override)
			type_overridden = True
		except ValueError:
			return None, error_response(f'Invalid artefact_type: {type_override}')
	else:
		artefact_type = detect_artefact_type(meta['filename'])
	return (artefact_type, type_overridden, original_filename), None


def _build_chunk_finalize_fn(meta, artefact_type, type_overridden, original_filename):
	"""Build the ingest closure run off-thread by the async finalise runner.

	Captures only primitives so it is safe to run in the pool thread under a
	fresh app context; re-resolves the Item there and returns the created
	artefact's UUID.  Mirrors the synchronous ingest below.
	"""
	item_uuid = meta['item_uuid']
	label = meta['label']
	description = meta.get('description')
	hints = meta.get('hints') or None
	# Preserve the privacy flag and uploader recorded when the session was opened
	# (mirrors the synchronous path and upload_artefact).
	is_private = bool(meta.get('is_private', False))
	owner_id = meta.get('creator_user_id')
	auto_analyse = meta.get('auto_analyse', True)
	if isinstance(auto_analyse, str):
		auto_analyse = auto_analyse.lower() != 'false'

	def _finalize(assembled):
		item = db.session.scalar(db.select(Item).filter_by(uuid=item_uuid))
		if item is None:
			raise RuntimeError(f'Item {item_uuid} no longer exists')
		outcome = ingest_uploaded_artefact(
			item,
			label=label,
			artefact_type=artefact_type,
			type_overridden=type_overridden,
			original_filename=original_filename,
			storage_name=assembled.storage_name,
			file_size=assembled.file_size,
			md5=assembled.md5,
			sha256=assembled.sha256,
			description=description,
			hints=hints,
			owner_id=owner_id,
			is_private=is_private,
			queue=QUEUE_FULL if auto_analyse else QUEUE_NONE,
		)
		return outcome.artefact.uuid

	return _finalize


@blueprint.route('/uploads/chunked/<string:upload_uuid>/complete', methods=['POST'])
@require_auth('read_upload')
def chunked_upload_complete(upload_uuid):
	"""
	Assemble all chunks and create the artefact.

	Verifies all chunks are present, then either:
	  - synchronously assembles + ingests and returns the artefact (201), or
	  - when the request body sets ``"async": true``, claims the session, runs
	    finalise on the background pool, and returns 202 with a status_url the
	    client polls via /complete/status.  This keeps a large (multi-GB)
	    assembly off the request thread, so it cannot blow the worker timeout.

	Also purges abandoned chunk directories older than 24 h.
	"""
	meta, error = _load_chunk_meta(upload_uuid)
	if error:
		return error

	# Defence in depth: reject an over-size total_chunks before materialising the
	# per-chunk path list, so a tampered/old meta cannot exhaust memory here.
	total_chunks = meta['total_chunks']
	if not isinstance(total_chunks, int) or total_chunks < 1 or total_chunks > _chunked.MAX_TOTAL_CHUNKS:
		return error_response('Upload session corrupt', 400)
	missing = _chunked.missing_chunks(upload_uuid, total_chunks)
	if missing:
		return error_response(f'Missing chunks: {missing}', 400)

	item = _get_item_or_404(meta['item_uuid'])
	manage_error = _require_manage_item_content(item)
	if manage_error:
		return manage_error

	resolved, error = _resolve_chunk_artefact_type(meta)
	if error:
		return error
	artefact_type, type_overridden, original_filename = resolved

	data = request.get_json(silent=True) or {}
	if data.get('async'):
		# Off-thread finalise: claim the session (idempotent — a duplicate
		# /complete just reports the existing state) and submit to the pool.
		finalize_fn = _build_chunk_finalize_fn(
			meta, artefact_type, type_overridden, original_filename)
		if _chunked.claim_finalize(upload_uuid):
			_chunked.submit_finalize(upload_uuid, finalize_fn)
		status = _chunked.finalize_status(upload_uuid) or {'state': 'pending'}
		return jsonify({
			'upload_uuid': upload_uuid,
			'state': status['state'],
			'status_url': request.path + '/status',
		}), 202

	# Synchronous path (unchanged): assemble + ingest inline, return the artefact.
	try:
		assembled = _chunked.assemble_to_storage(
			upload_uuid, original_filename,
			total_chunks=total_chunks, max_size=_chunked.max_upload_size())
	except _chunked.UploadTooLarge as exc:
		return error_response(str(exc), 413)
	except _chunked.StorageUnavailable as exc:
		return error_response(f'Storage backend unavailable: {exc}', 503)

	auto_analyse = meta.get('auto_analyse', True)
	if isinstance(auto_analyse, str):
		auto_analyse = auto_analyse.lower() != 'false'

	# Duplicate check, artefact + slug + analysis queue (single transaction),
	# and orphan-file cleanup on failure all happen in the shared pipeline
	# (identical behaviour to upload_artefact).
	outcome = ingest_uploaded_artefact(
		item,
		label=meta['label'],
		artefact_type=artefact_type,
		type_overridden=type_overridden,
		original_filename=original_filename,
		storage_name=assembled.storage_name,
		file_size=assembled.file_size,
		md5=assembled.md5,
		sha256=assembled.sha256,
		description=meta.get('description'),
		hints=meta.get('hints') or None,
		owner_id=meta.get('creator_user_id'),
		is_private=bool(meta.get('is_private', False)),
		queue=QUEUE_FULL if auto_analyse else QUEUE_NONE,
	)
	result = artefact_to_dict(outcome.artefact)
	result['queued_analyses'] = [
		t.value for t in outcome.queued_analyses
		if t != AnalysisType.CHECKSUM_COMPUTE
	]
	return jsonify(result), 201


@blueprint.route('/uploads/chunked/<string:upload_uuid>/complete/status', methods=['GET'])
@require_auth('read_upload')
def chunked_upload_complete_status(upload_uuid):
	"""
	Poll the result of an asynchronous finalise.

	Returns one of:
	  - 202 {state: "pending"|"assembling"}  — still working (poll again)
	  - 200 {state: "done", artefact: {...}} — artefact created
	  - 200 {state: "failed", error, error_code}

	If the session is 'assembling' but its heartbeat has gone stale (the runner
	was orphaned by a restart/redeploy), finalise is re-driven here so an upload
	never gets stuck — the client keeps polling and picks up the result.
	"""
	meta, error = _load_chunk_meta(upload_uuid)
	if error:
		return error
	status = _chunked.finalize_status(upload_uuid)
	if status is None:
		return error_response('Upload session not found', 404)

	state = status['state']
	if state == _chunked.FINALIZE_DONE:
		art = db.session.scalar(
			db.select(Artefact).filter_by(uuid=status.get('artefact_uuid')))
		if art is None:
			return error_response('Finalised artefact not found', 404)
		return jsonify({'state': 'done', 'artefact': artefact_to_dict(art)}), 200
	if state == _chunked.FINALIZE_FAILED:
		return jsonify({
			'state': 'failed',
			'error': status.get('error'),
			'error_code': status.get('error_code'),
		}), 200

	# pending or assembling: re-drive a stale (orphaned) assembly.  Re-check
	# manage rights first — re-drive ingests the artefact just as /complete does,
	# so it must enforce the same authorisation rather than relying on the
	# session-ownership check alone (permissions may have changed since /complete).
	if state == _chunked.FINALIZE_ASSEMBLING and _chunked.finalize_is_stale(upload_uuid):
		item = _get_item_or_404(meta['item_uuid'])
		manage_error = _require_manage_item_content(item)
		if manage_error:
			return manage_error
		resolved, type_error = _resolve_chunk_artefact_type(meta)
		if not type_error and _chunked.claim_finalize(upload_uuid):
			artefact_type, type_overridden, original_filename = resolved
			_chunked.submit_finalize(
				upload_uuid,
				_build_chunk_finalize_fn(
					meta, artefact_type, type_overridden, original_filename))
	return jsonify({'upload_uuid': upload_uuid, 'state': state}), 202


# =============================================================================
# Hash Database API (for CLI import/export and worker recognition)
# =============================================================================

@blueprint.route('/hash-databases', methods=['GET'])
@require_auth('read_only')
def list_hash_databases():
    # undefer file_count: serialised for every row, so load it in one query.
    databases = (
        HashDatabase.query
        .options(undefer(HashDatabase.file_count))
        .filter(HashDatabase.is_deleting.is_(False))
        .order_by(HashDatabase.name)
        .all()
    )
    return jsonify([{
        'id': db_.id,
        'name': db_.name,
        'description': db_.description,
        'version': db_.version,
        'file_count': db_.file_count or 0,
        'enable_product_recognition': db_.enable_product_recognition,
        'product_recognition_status': (
            db_.product_recognition_status.value if db_.product_recognition_status else None
        ),
    } for db_ in databases])


@blueprint.route('/hash-databases/<int:id>', methods=['GET'])
@require_auth('read_only')
def get_hash_database(id):
    database = _get_hash_database_or_404(id)
    products = KnownProduct.query.filter_by(database_id=id).order_by(KnownProduct.title).all()
    return jsonify({
        'id': database.id,
        'name': database.name,
        'description': database.description,
        'version': database.version,
        'source_url': database.source_url,
        'enable_product_recognition': database.enable_product_recognition,
        'product_recognition_status': (
            database.product_recognition_status.value if database.product_recognition_status else None
        ),
        'products': [
            {
                'id': p.id,
                'title': p.title,
                'description': p.description,
                'path_match_enabled': p.path_match_enabled,
                'files': [
                    {
                        'id': kf.id,
                        'filename': kf.filename,
                        'file_size': kf.file_size,
                        'md5': kf.md5,
                        'sha1': kf.sha1,
                        'sha256': kf.sha256,
                        'crc32': kf.crc32,
                        'is_required': kf.is_required,
                        'relative_path': kf.relative_path,
                        'description': kf.description,
                    }
                    for kf in p.known_files
                ],
            }
            for p in products
        ],
    })


@blueprint.route('/hash-databases', methods=['POST'])
@require_auth('read_write')
def create_hash_database():
    data, error = _json_object(force=True)
    if error:
        return error
    if not data.get('name'):
        return error_response('name is required')
    existing = HashDatabase.query.filter_by(name=data['name']).first()
    if existing and existing.is_deleting:
        return error_response(
            f"Database '{data['name']}' is being deleted; retry shortly", 409)
    if existing:
        return error_response(f"Database '{data['name']}' already exists", 409)
    database = HashDatabase(
        name=data['name'],
        description=data.get('description'),
        version=data.get('version'),
        source_url=data.get('source_url'),
        enable_product_recognition=bool(data.get('enable_product_recognition', False)),
    )
    db.session.add(database)
    db.session.commit()
    return jsonify({'id': database.id, 'name': database.name}), 201


@blueprint.route('/hash-databases/<int:db_id>/products', methods=['POST'])
@require_auth('read_write')
def create_known_product(db_id):
    _get_hash_database_or_404(db_id)
    data, error = _json_object(force=True)
    if error:
        return error
    if not data.get('title'):
        return error_response('title is required')
    product = KnownProduct(
        database_id=db_id,
        title=data['title'],
        description=data.get('description'),
        path_match_enabled=bool(data.get('path_match_enabled', False)),
    )
    db.session.add(product)
    db.session.commit()
    return jsonify({'id': product.id, 'title': product.title}), 201


def _known_file_identity(kf):
    """Dedup key for a KnownFile: filename + hashes + relative path.

    Used so a re-import / merge into an existing database skips files it already
    holds rather than inserting duplicates.  Hashes are already lower-cased by
    ``_build_known_file`` / the importer, so the key is comparable across runs.
    """
    return (kf.filename, kf.md5, kf.sha1, kf.sha256, kf.relative_path)


def _build_known_file(db_id: int, product_id: int, f: dict) -> "KnownFile | None":
    """Construct a KnownFile from an import payload entry, or None if invalid."""
    if not f.get('filename'):
        return None
    return KnownFile(
        database_id=db_id,
        product_id=product_id,
        filename=f['filename'],
        file_size=f.get('file_size'),
        md5=(f.get('md5') or '').lower() or None,
        sha1=(f.get('sha1') or '').lower() or None,
        sha256=(f.get('sha256') or '').lower() or None,
        crc32=(f.get('crc32') or '').lower() or None,
        is_required=bool(f.get('is_required', True)),
        relative_path=f.get('relative_path'),
        description=f.get('description'),
    )


@blueprint.route('/hash-databases/<int:db_id>/products/<int:pid>/files', methods=['POST'])
@require_auth('read_write')
def add_known_files_bulk(db_id, pid):
    database = _get_hash_database_or_404(db_id)
    _get_known_product_or_404(db_id, pid)
    data = _json_data(force=True)
    if data is None:
        data = {}
    if not isinstance(data, (dict, list)):
        return error_response('JSON object or array required')
    files = data if isinstance(data, list) else data.get('files', [])
    if not files:
        return error_response('files array is required')
    new_kf_list = []
    for f in files:
        kf = _build_known_file(db_id, pid, f)
        if kf is None:
            continue
        db.session.add(kf)
        new_kf_list.append(kf)
    db.session.commit()

    # Link existing extracted files to the new KnownFiles (and queue product
    # recognition when enabled) so an imported database matches the collection
    # immediately, matching the web import route's behaviour.
    link_new_known_files(database, new_kf_list)

    return jsonify({'added': len(new_kf_list)}), 201


@blueprint.route('/hash-databases/<int:db_id>/import', methods=['POST'])
@require_auth('read_write')
def import_known_database(db_id):
    """Batch-import products and their files into a hash database in one request.

    Accepts ``{"products": [{"title", "description", "path_match_enabled",
    "files": [...]}, ...]}`` and inserts every product and file in a single
    transaction, running the collection-linking/rescan step exactly once at the
    end (rather than once per product).  This is the fast path used by
    ``arco hashdb import``; the per-product create/add endpoints remain for
    backward compatibility.
    """
    database = _get_hash_database_or_404(db_id)
    data, error = _json_object(force=True)
    if error:
        return error
    products = data.get('products')
    if not isinstance(products, list):
        return error_response('products array is required')
    link_after_import = bool(data.get('link', True))

    # Deduplicate against what is already in the database so re-importing or
    # merging (arco hashdb import --merge) into an existing database does not
    # create duplicate products and files.  For a fresh database these lookups
    # are empty, so import behaviour is unchanged.  A product is matched by
    # title; a file by (filename, md5, sha1, sha256, relative_path).
    existing_products = {
        p.title: p
        for p in KnownProduct.query.filter_by(database_id=db_id).all()
    }
    existing_file_keys: dict[int, set] = {}

    def _file_keys(product_id):
        keys = existing_file_keys.get(product_id)
        if keys is None:
            keys = {
                _known_file_identity(kf)
                for kf in KnownFile.query.filter_by(product_id=product_id).all()
            }
            existing_file_keys[product_id] = keys
        return keys

    new_kf_list = []
    products_added = 0
    products_reused = 0
    for p in products:
        title = (p.get('title') or '').strip()
        if not title:
            continue
        product = existing_products.get(title)
        if product is None:
            product = KnownProduct(
                database_id=db_id,
                title=title,
                description=p.get('description'),
                path_match_enabled=bool(p.get('path_match_enabled', False)),
            )
            db.session.add(product)
            db.session.flush()  # assign product.id for the KnownFile rows
            existing_products[title] = product
            existing_file_keys[product.id] = set()
            products_added += 1
        else:
            products_reused += 1
        keys = _file_keys(product.id)
        for f in p.get('files') or []:
            kf = _build_known_file(db_id, product.id, f)
            if kf is None:
                continue
            identity = _known_file_identity(kf)
            if identity in keys:
                continue  # already present (re-import / merge) — skip duplicate
            keys.add(identity)
            db.session.add(kf)
            new_kf_list.append(kf)

    db.session.commit()

    # Older clients expect imported batches to link immediately.  Newer CLI
    # clients pass link=false for every batch and queue one worker-driven relink
    # after the full import, avoiding repeated expensive relink passes.
    if link_after_import:
        link_new_known_files(database, new_kf_list)

    return jsonify({
        'products': products_added,
        'products_reused': products_reused,
        'files': len(new_kf_list),
    }), 201


@blueprint.route('/hash-databases/<int:db_id>/link', methods=['POST'])
@require_auth('read_write')
def queue_hash_database_link(db_id):
    """Queue a worker-driven relink for all KnownFiles in a hash database."""
    database = _get_hash_database_or_404(db_id)
    if not database.is_active:
        return jsonify({'status': 'skipped', 'reason': 'database inactive'})
    _, queued = queue_hashdb_link_job(database.id)
    return jsonify({'status': 'queued' if queued else 'already_queued'})


# NOTE: SIMILARITY_REFRESH is a control-plane analysis run end-to-end in-process
# by the task runner (myapp/services/similarity.run_similarity_refresh_job); the
# old worker-driven /artefacts/<uuid>/similarity-step endpoint has been removed.


# =============================================================================
# Item sharing ACL endpoints
# =============================================================================

@blueprint.route('/items/<string:uuid>/shares', methods=['GET'])
@require_auth('read_only')
def list_shares(uuid):
    """List all shares for an item.  Restricted to share managers (owner/admin)."""
    if _is_worker_request():
        return error_response('Workers may not access share lists', 403)
    item = _get_item_or_404(uuid)
    user, _ = _api_viewer()
    if not can_manage_shares(item, user):
        return error_response('Not authorised to view shares for this item', 403)
    return jsonify([share_to_dict(s) for s in item.shares])


@blueprint.route('/items/<string:uuid>/shares', methods=['POST'])
@require_auth('read_write')
def add_share(uuid):
    """Add a share to an item.  Workers are not allowed to manage shares."""
    if _is_worker_request():
        return error_response('Workers may not manage shares', 403)
    item = _get_item_or_404(uuid)
    user, _ = _api_viewer()
    if not can_manage_shares(item, user):
        return error_response('Not authorised to manage shares for this item', 403)
    if not item.private_effective:
        return error_response('Only private items can be shared', 400)

    data, err = _json_object(required=True)
    if err:
        return err
    permission = data.get('permission', 'viewer')
    if permission not in SHARE_PERMISSIONS:
        return error_response('permission must be "viewer", "editor", or "curator"', 400)
    if permission == 'curator' and not can_change_owner(item, user):
        return error_response('Only the item owner or an administrator may grant curator access', 403)

    # Resolve user by id or username
    share_user = None
    share_group = None

    if 'user_id' in data:
        try:
            uid = int(data['user_id'])
        except (TypeError, ValueError):
            return error_response('user_id must be an integer', 400)
        share_user = db.session.get(User, uid)
        if not share_user:
            return error_response('User not found', 404)
        if share_user.id == item.owner_id:
            return error_response('The item owner already has full access', 400)
    elif 'username' in data:
        share_user = User.query.filter_by(username=data['username']).first()
        if not share_user:
            return error_response('User not found', 404)
        if share_user.id == item.owner_id:
            return error_response('The item owner already has full access', 400)
    elif 'group_id' in data:
        try:
            gid = int(data['group_id'])
        except (TypeError, ValueError):
            return error_response('group_id must be an integer', 400)
        share_group = db.session.get(Group, gid)
        if not share_group:
            return error_response('Group not found', 404)
        if share_group.name.lower().startswith('arcology-'):
            return error_response('Groups with the "arcology-" prefix are reserved and cannot be used for sharing', 400)
    elif 'group_name' in data:
        share_group = Group.query.filter_by(name=data['group_name'].strip().lower()).first()
        if not share_group:
            return error_response('Group not found', 404)
        if share_group.name.lower().startswith('arcology-'):
            return error_response('Groups with the "arcology-" prefix are reserved and cannot be used for sharing', 400)
    else:
        return error_response('Provide user_id, username, group_id, or group_name')

    if share_user is not None:
        share = ItemShare(item_id=item.id, user_id=share_user.id, permission=permission)
    else:
        share = ItemShare(item_id=item.id, group_id=share_group.id, permission=permission)

    db.session.add(share)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return error_response('Share already exists', 409)
    return jsonify(share_to_dict(share)), 201


@blueprint.route('/items/<string:uuid>/shares/<int:share_id>', methods=['DELETE'])
@require_auth('read_write')
def delete_share(uuid, share_id):
    """Remove a share from an item.  Workers are not allowed to manage shares."""
    if _is_worker_request():
        return error_response('Workers may not manage shares', 403)
    item = _get_item_or_404(uuid)
    user, _ = _api_viewer()
    if not can_manage_shares(item, user):
        return error_response('Not authorised to manage shares for this item', 403)
    share = ItemShare.query.filter_by(id=share_id, item_id=item.id).first()
    if not share:
        return error_response('Share not found', 404)
    db.session.delete(share)
    db.session.commit()
    return jsonify({'status': 'ok'})


# vim: ts=4 sw=4 et
