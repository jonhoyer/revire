"""
Authentication and HTTP request wrappers for `revit-da-runner`, delegating to `aps-wire`
with Design Automation OAuth scopes (`code:all ...`).
"""
from aps_wire import auth as _aps_auth
from aps_wire.auth import (
    APS_BASE_URL,
    DA_BASE_URL,
    DATA_V1_URL,
    DEFAULT_CALLBACK_URL,
    KEYRING_SERVICE,
    LEGACY_KEYRING_SERVICES,
    OSS_BASE_URL,
    TOKEN_CACHE_OBJECT_KEY,
    _app_short_hash,
    _get_3lo_keyring_username,
    _get_local_token_cache_path,
    _keyring_get,
    _keyring_set,
    _load_cloud_token_cache,
    _load_local_token_cache,
    _save_cloud_token_cache,
    _save_local_token_cache,
    api_request,
    aps_request,
    clear_token_cache,
    configure_credentials,
    get_aps_headers,
    is_headless_environment,
    load_dotenv,
    resolve_aps_credentials,
)

DA_2LO_SCOPES = "code:all data:write data:read bucket:create bucket:read"
DA_3LO_SCOPES = "code:all data:read data:write"


def get_access_token(client_id=None, client_secret=None, scopes=DA_2LO_SCOPES, force_refresh=False):
    """Obtain a 2-legged APS OAuth token with Design Automation (`code:all`) scopes."""
    return _aps_auth.get_access_token(
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        force_refresh=force_refresh,
    )


def refresh_3legged_token(
    client_id,
    client_secret,
    refresh_token_str,
    token_2legged=None,
    sync_to_cloud=False,
    save_local=True,
    scopes=DA_3LO_SCOPES,
):
    """Refresh a 3-legged APS OAuth token with Design Automation (`code:all`) scopes."""
    return _aps_auth.refresh_3legged_token(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token_str=refresh_token_str,
        token_2legged=token_2legged,
        sync_to_cloud=sync_to_cloud,
        save_local=save_local,
        scopes=scopes,
    )


def get_3legged_token(
    client_id=None,
    client_secret=None,
    callback_url=None,
    token_2legged=None,
    headless=None,
    sync_to_cloud=False,
    scopes=DA_3LO_SCOPES,
    force_refresh=False,
):
    """Obtain a 3-legged APS OAuth token with Design Automation (`code:all`) scopes."""
    return _aps_auth.get_3legged_token(
        client_id=client_id,
        client_secret=client_secret,
        callback_url=callback_url,
        token_2legged=token_2legged,
        headless=headless,
        sync_to_cloud=sync_to_cloud,
        scopes=scopes,
        force_refresh=force_refresh,
    )
