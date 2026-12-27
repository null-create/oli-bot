"""Config read/write routes under ``/v1/config`` (browser UI settings view)."""

from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from ...settings import SETTINGS_FLAT_MAP, SettingsManager
from ...service.operations import OperationError
from ..deps import reject_process_wide_session_binding

router = APIRouter(prefix="/v1/config", tags=["config"])

# Mapping between the browser UI's flat ``OliConfig`` keys and the nested
# settings.json format the ``SettingsManager`` persists. Kept as a module
# alias so existing imports/tests continue to work.
_FLAT_TO_NESTED = SETTINGS_FLAT_MAP


def _flat_to_nested(flat: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay a flat OliConfig dict (from the browser) onto nested settings."""
    for flat_key, (group, nested_key) in _FLAT_TO_NESTED.items():
        if flat_key not in flat:
            continue
        if group:
            settings.setdefault(group, {})[nested_key] = flat[flat_key]
        else:
            settings[nested_key] = flat[flat_key]
    return settings


def _nested_to_flat(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten nested settings into the browser's OliConfig shape."""
    flat: Dict[str, Any] = {}
    for flat_key, (group, nested_key) in _FLAT_TO_NESTED.items():
        if group:
            flat[flat_key] = settings.get(group, {}).get(nested_key)
        else:
            flat[flat_key] = settings.get(nested_key)
    return flat


@router.get("")
async def get_config(request: Request) -> Dict[str, Any]:
    """Return the server's current configuration in flat OliConfig form."""
    if hasattr(request.app.state, "agent"):
        from ..deps import get_operations

        return _nested_to_flat(get_operations(request).effective_settings())
    manager = getattr(request.app.state, "settings_manager", None) or SettingsManager()
    return _nested_to_flat(manager.load())


@router.put("")
async def update_config(request: Request, flat: Dict[str, Any]) -> Any:
    """Persist an updated config to ``~/.config/oli/settings.json``.

    Only the OliConfig fields from the browser are overlaid onto the existing
    settings, so secrets/env-driven values untouched by the UI are preserved.
    On the full server, the running backend and tool configuration are rebuilt
    under the turn lock so updates take effect without a restart.

    ``api_profile`` is the exception: it is only persisted here, and swapping
    the live agent's profile needs ``PUT /v1/profiles/{name}``.
    """
    if not hasattr(request.app.state, "agent"):
        # Small standalone settings apps used by embedders have no agent to
        # reconfigure; normal oli-server startup always takes the branch below.
        manager = (
            getattr(request.app.state, "settings_manager", None) or SettingsManager()
        )
        settings = _flat_to_nested(flat, manager.load())
        try:
            config = manager.to_appconfig(settings)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"Invalid config: {e}")
        manager.save(settings)
        request.app.state.config = config
        return _nested_to_flat(settings)

    from ..deps import get_operations

    reject_process_wide_session_binding(request)
    operations = get_operations(request)
    manager = operations.settings_manager
    settings = _flat_to_nested(flat, operations.effective_settings())
    try:
        await operations.mutate(lambda: operations.update_config(settings))
    except (OperationError, ValueError) as e:
        raise HTTPException(status_code=422, detail=f"Invalid config: {e}") from e
    request.app.state.config = operations.config
    return _nested_to_flat(settings)
