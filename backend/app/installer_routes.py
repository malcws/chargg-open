"""
installer_routes.py
-------------------
FastAPI router for installer management.
Include in api_server.py with:

    from installer_routes import router as installer_router
    app.include_router(installer_router)
"""

import json
import uuid
import os
from datetime import datetime
from pathlib import Path
from typing import Optional, List

from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel

# ── Re-use the same auth dependency as api_server.py ─────────────────────────
# AdjustED this import to match actual module path
from client_manager import ClientConfig
from auth_middleware import get_current_client_optional

router = APIRouter()


# ── Path helpers ──────────────────────────────────────────────────────────────

def get_data_dir() -> Path:
    data_dir = os.getenv("DATA_DIR")
    if data_dir:
        if not os.path.isabs(data_dir):
            backend_dir = Path(__file__).parent.absolute()
            data_dir = str((backend_dir / data_dir).resolve())
        return Path(data_dir)
    return Path(__file__).parent.parent.parent / "data"


def shared_installers_path(data_dir: Path) -> Path:
    return data_dir / "shared" / "installers.json"


def client_installers_path(data_dir: Path, client_id: str) -> Path:
    return data_dir / "clients" / client_id / "installers.json"


def load_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_installers(path: Path) -> list:
    data = load_json_file(path)
    return data.get("installers", [])


def save_installers(path: Path, installers: list, existing_data: dict) -> None:
    existing_data["installers"] = installers
    if "_metadata" not in existing_data:
        existing_data["_metadata"] = {}
    existing_data["_metadata"]["last_updated"] = datetime.now().strftime("%Y-%m-%d")
    save_json_file(path, existing_data)


def resolve_manage_path(data_dir: Path, client_id: str) -> Path:
    """Map client_id (including '_network' sentinel) to the correct file path."""
    if client_id == "_network":
        return shared_installers_path(data_dir)
    return client_installers_path(data_dir, client_id)


def effective_client_id(
    client_id_param: Optional[str],
    client: ClientConfig
) -> str:
    """Resolve the effective client_id based on caller tier and param."""
    if client.tier == "superadmin":
        return client_id_param or "_network"
    # Non-superadmin: always their own scope
    if client_id_param and client_id_param != client.client_scope:
        raise HTTPException(
            status_code=403,
            detail=f"Access denied: you can only manage installers for {client.client_scope}"
        )
    return client.client_scope


def id_prefix_for(client_id: str) -> str:
    if client_id == "_network":
        return "sn"
    return client_id.lower().replace("_", "")[:4]


# ── Pydantic model ────────────────────────────────────────────────────────────

class InstallerPayload(BaseModel):
    name: str
    city: str
    state: str
    website: Optional[str] = None
    contact_name: Optional[str] = None
    email: str
    backup_contact_name: Optional[str] = None
    backup_email: Optional[str] = None
    install_count: Optional[str] = None
    star_rating: Optional[float] = None
    description: Optional[str] = None
    solution_types: List[str] = []
    utilities: List[str] = []
    is_active: bool = True

    def validate_fields(self):
        if len(self.state) != 2 or not self.state.isalpha():
            raise HTTPException(status_code=400, detail="State must be a 2-letter US abbreviation")
        if self.star_rating is not None and not (1.0 <= self.star_rating <= 5.0):
            raise HTTPException(status_code=400, detail="star_rating must be between 1.0 and 5.0")


# ── GET /api/utilities ────────────────────────────────────────────────────────

@router.get("/api/utility-names")
async def get_utilities(
    client: ClientConfig = Depends(get_current_client_optional)
):
    """Return the list of utility names from data/shared/utilities.json."""
    data_dir = get_data_dir()
    path = data_dir / "shared" / "utilities.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="utilities.json not found")
    data = load_json_file(path)
    return {"utilities": list(data.get("utilities", {}).keys())}


# ── GET /api/installer-solutions/{client_id} ──────────────────────────────────

@router.get("/api/installer-solutions/{client_id}")
async def get_installer_solutions(
    client_id: str,
    client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Return solution display names for a given client, sourced from their
    solutions_config.json. Used to populate the solution_types checkboxes
    in the installer admin UI.

    client_id '_network' → falls back to data/clients/default/solutions_config.json
    """
    if client.tier != "superadmin" and client.client_scope != client_id and client_id != "_network":
        raise HTTPException(status_code=403, detail="Access denied")

    data_dir = get_data_dir()

    # Resolve which solutions file to read
    if client_id == "_network":
        sol_path = data_dir / "clients" / "default" / "solutions_config.json"
    else:
        sol_path = data_dir / "clients" / client_id / "solutions_config.json"

    if not sol_path.exists():
        return {"solutions": [], "client_id": client_id}

    data = load_json_file(sol_path)
    solutions = list(data.get("solutions", {}).keys())
    return {"solutions": solutions, "client_id": client_id}


# ── GET /api/installers/manage ────────────────────────────────────────────────

@router.get("/api/installers/manage")
async def get_installers_manage(
    client_id: Optional[str] = Query(None),
    client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Returns the raw installer list for the specified client file.
    Admin view — returns ALL installers including inactive.
    Does NOT merge with shared network (that is quote-viewer's job).
    """
    if client.tier not in ("superadmin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    eff_id   = effective_client_id(client_id, client)
    data_dir = get_data_dir()
    path     = resolve_manage_path(data_dir, eff_id)

    installers = load_installers(path)
    return {
        "installers": installers,
        "client_id": eff_id,
        "count": len(installers)
    }


# ── POST /api/installers/manage ───────────────────────────────────────────────

@router.post("/api/installers/manage", status_code=201)
async def create_installer(
    payload: InstallerPayload,
    client_id: Optional[str] = Query(None),
    client: ClientConfig = Depends(get_current_client_optional)
):
    """Create a new installer in the appropriate installers.json file."""
    if client.tier not in ("superadmin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    payload.validate_fields()

    eff_id   = effective_client_id(client_id, client)
    data_dir = get_data_dir()
    path     = resolve_manage_path(data_dir, eff_id)

    existing_data = load_json_file(path)
    installers    = existing_data.get("installers", [])

    new_installer = payload.dict()
    new_installer["id"]         = f"{id_prefix_for(eff_id)}-{str(uuid.uuid4())[:8]}"
    new_installer["state"]      = new_installer["state"].upper()
    new_installer["created_at"] = datetime.now().isoformat()

    installers.append(new_installer)
    save_installers(path, installers, existing_data)

    return {"installer": new_installer, "message": "Installer created"}


# ── PUT /api/installers/manage/{installer_id} ─────────────────────────────────

@router.put("/api/installers/manage/{installer_id}")
async def update_installer(
    installer_id: str,
    payload: InstallerPayload,
    client_id: Optional[str] = Query(None),
    client: ClientConfig = Depends(get_current_client_optional)
):
    """Update an existing installer in the appropriate installers.json file."""
    if client.tier not in ("superadmin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    payload.validate_fields()

    eff_id   = effective_client_id(client_id, client)
    data_dir = get_data_dir()
    path     = resolve_manage_path(data_dir, eff_id)

    existing_data = load_json_file(path)
    installers    = existing_data.get("installers", [])

    idx = next((i for i, x in enumerate(installers) if x.get("id") == installer_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Installer '{installer_id}' not found")

    updated = payload.dict()
    updated["id"]         = installer_id               # preserve original ID
    updated["state"]      = updated["state"].upper()
    updated["created_at"] = installers[idx].get("created_at")  # preserve creation date
    updated["updated_at"] = datetime.now().isoformat()

    installers[idx] = updated
    save_installers(path, installers, existing_data)

    return {"installer": installers[idx], "message": "Installer updated"}


# ── DELETE /api/installers/manage/{installer_id} ──────────────────────────────

@router.delete("/api/installers/manage/{installer_id}")
async def deactivate_installer(
    installer_id: str,
    client_id: Optional[str] = Query(None),
    client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Soft-delete: sets is_active=False.
    Installer remains in the JSON file for audit trail and quote history continuity.
    """
    if client.tier not in ("superadmin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    eff_id   = effective_client_id(client_id, client)
    data_dir = get_data_dir()
    path     = resolve_manage_path(data_dir, eff_id)

    existing_data = load_json_file(path)
    installers    = existing_data.get("installers", [])

    idx = next((i for i, x in enumerate(installers) if x.get("id") == installer_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Installer '{installer_id}' not found")

    installers[idx]["is_active"]  = False
    installers[idx]["updated_at"] = datetime.now().isoformat()
    save_installers(path, installers, existing_data)

    return {"deactivated": True, "installer_id": installer_id}


# ── GET /api/installers (quote-viewer filtered list) ──────────────────────────

@router.get("/api/installers")
async def get_installers_filtered(
    solution_type: str = Query(..., description="Must match solutions_config.json key exactly"),
    utility: str       = Query(..., description="Must match utilities.json key exactly"),
    client_id: Optional[str] = Query(None),
    client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Returns merged + filtered installer list for the quote-viewer.
    Applies installer_source logic from clients_config.json:
      - 'network_plus' (default): client's own file + shared network
      - 'custom': client's file only
    Filters by solution_type AND utility.
    Always returns a result object with a warning field when list is empty.
    """
    if client.tier == "superadmin":
        eff_id = client_id or client.client_scope
    else:
        eff_id = client.client_scope

    data_dir = get_data_dir()

    # Read installer_source from clients_config. Installer routing is
    # internal-only for now (sustaine's own clients) — not partner-aware yet.
    clients_cfg_path = data_dir / "shared" / "clients_config.json"
    clients_cfg      = load_json_file(clients_cfg_path)
    client_entry     = clients_cfg.get("partners", {}).get("sustaine", {}).get("clients", {}).get(eff_id, {})
    installer_source = client_entry.get("installer_source", "network_plus")

    result = []

    # 1. Client's own installers (network_plus or custom)
    if installer_source in ("network_plus", "custom"):
        client_path = client_installers_path(data_dir, eff_id)
        for inst in load_installers(client_path):
            if (inst.get("is_active", True)
                    and solution_type in inst.get("solution_types", [])
                    and utility in inst.get("utilities", [])):
                inst = dict(inst)
                inst["_source"] = "client"
                result.append(inst)

    # 2. Shared Sustaine network (network_plus only)
    if installer_source == "network_plus":
        shared_path = shared_installers_path(data_dir)
        for inst in load_installers(shared_path):
            if (inst.get("is_active", True)
                    and solution_type in inst.get("solution_types", [])
                    and utility in inst.get("utilities", [])):
                inst = dict(inst)
                inst["_source"] = "network"
                result.append(inst)

    warning = None
    warning_message = None
    if not result:
        warning = "no_installers_found"
        warning_message = (
            f"No installers found for '{solution_type}' at '{utility}'. "
            f"Contact your administrator to add installers for this combination."
        )

    return {
        "installers":       result,
        "count":            len(result),
        "solution_type":    solution_type,
        "utility":          utility,
        "installer_source": installer_source,
        "warning":          warning,
        "warning_message":  warning_message
    }
