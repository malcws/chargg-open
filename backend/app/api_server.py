# api_server.py - Multi-tenant version
from dotenv import load_dotenv
from pathlib import Path as PathlibPath
from data_store import DataStore
from github_backup import schedule_backup
from pydantic import BaseModel
from typing import Dict, Any, Optional, Tuple
import json
import os
import shutil
import anthropic
import base64
from fastapi import UploadFile, File


#For email verification
import uuid
import hashlib
import httpx
from datetime import datetime, timedelta
from threading import Lock

# Load environment variables from .env file
env_path = PathlibPath(__file__).parent.parent.parent / '.env'
load_dotenv(dotenv_path=env_path)
anthropic_client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from environment

# Get DATA_DIR from environment
DATA_DIR = os.getenv("DATA_DIR")
# Build paths for authentication
USERS_FILE = os.path.join(DATA_DIR, "shared", "users_config.json")

#For email verification - BEGIN BLOCK
PENDING_FILE = os.path.join(DATA_DIR, "shared", "pending_users.json")
POSTMARK_TOKEN = os.getenv("POSTMARK_API_TOKEN")
TOKEN_EXPIRY_HOURS = 1
_users_lock = Lock()
_pending_lock = Lock()
FRONTEND_BASE = os.getenv("FRONTEND_BASE", "https://chargg.org")

def generate_api_key() -> str:
    """Generate a unique API key for free users."""
    return f"free_{uuid.uuid4().hex}"


def make_client_scope(email: str) -> str:
    """
    Derive a consistent, anonymised client scope from an email address.
    Same email always produces the same scope, so re-registration is safe.
    """
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:10]
    return f"free_{digest}"


def load_pending() -> dict:
    """Load pending registrations from pending_users.json."""
    if not os.path.exists(PENDING_FILE):
        return {"tokens": {}}
    with open(PENDING_FILE, "r") as f:
        return json.load(f)


def save_pending(data: dict):
    """Write pending registrations back to disk."""
    with open(PENDING_FILE, "w") as f:
        json.dump(data, f, indent=2)


def load_users() -> dict:
    """Load users_config.json."""
    with open(USERS_FILE, "r") as f:
        return json.load(f)


def save_users(data: dict):
    """Write users_config.json back to disk."""
    with open(USERS_FILE, "w") as f:
        json.dump(data, f, indent=2)


async def send_verification_email(to_email: str, token: str, is_new: bool):
    """Send a magic-link email via Postmark."""
    verify_url = f"{FRONTEND_BASE}/verify.html?token={token}"

    if is_new:
        subject = "Confirm your Chargg access"
        body = (
            f"Thanks for registering with Chargg.\n\n"
            f"Click the link below to verify your email and get started:\n\n"
            f"    {verify_url}\n\n"
            f"This link expires in 1 hour.\n\n"
            f"Your account starts with access to the residential tool. If you're "
            f"looking for the business energy matching tool, email "
            f"info@sustaine.com and we'll get you set up.\n\n"
            f"If you didn't request this, you can safely ignore this email.\n\n"
            f"— The Chargg team"
        )
    else:
        subject = "Your Chargg login link"
        body = (
            f"Here is your Chargg login link:\n\n"
            f"    {verify_url}\n\n"
            f"This link expires in 1 hour.\n\n"
            f"If you didn't request this, you can safely ignore this email.\n\n"
            f"— The Chargg team"
        )

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://api.postmarkapp.com/email",
            headers={
                "X-Postmark-Server-Token": POSTMARK_TOKEN,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "From": "chargg@sustaine.com",
                "To": to_email,
                "Subject": subject,
                "TextBody": body,
#                "MessageStream": "outbound",  --THREW AN ERROR AT RUNTIME
            },
            timeout=10.0,
        )
        resp.raise_for_status()
#For email verification -- END BLOCK

# If DATA_DIR is relative, make it absolute
if DATA_DIR and not os.path.isabs(DATA_DIR):
    BACKEND_DIR = PathlibPath(__file__).parent.absolute()
    DATA_DIR = str((BACKEND_DIR / DATA_DIR).resolve())

data_store = DataStore(base_path=DATA_DIR)


def resolve_facility_state(utility: str) -> str:
    """Derive a facility's two-letter state from its utility, via utilities.json.
    Source of truth for state — never trust a caller-supplied facility_state."""
    utilities_data = data_store.load_utilities_config()
    return utilities_data.get("utilities", utilities_data).get(utility, {}).get("state", "")


def resolve_segment(utility: str, rate_class: str) -> Optional[str]:
    """Derive a facility's segment ('residential'|'business') from its rate class,
    via tariff_library.json. Source of truth for segment — never trust a
    caller-supplied segment, since incentive eligibility (§ most of
    incentives_config.json) gates directly on this value."""
    tariff_data = data_store.load_tariff_library()
    for rc in tariff_data.get("rate_classes", []):
        if rc.get("utility") == utility and rc.get("rate_class") == rate_class:
            return rc.get("segment")
    return None


def resolve_li_discount(utility: str, rate_class: str) -> Tuple[Optional[float], str]:
    """Resolve a rate class's low-income discount for a caller that only
    knows "this customer qualifies" (a bare boolean), not which specific
    tier — e.g. the Partner API's `low_income: bool`, unlike /api/analyze's
    frontend, which lets the person pick their own tier from li_discount_
    tiers directly. Picks the tier with the lowest discount_percent (the
    same conservative "Not Sure" default resi-match.html's own UI falls
    back to), so an unverified partner claim can't overstate savings.
    Returns (None, "total") when the rate class has no li_discount_tiers at
    all, which apply_li_discount treats as a no-op."""
    tariff_data = data_store.load_tariff_library()
    for rc in tariff_data.get("rate_classes", []):
        if rc.get("utility") == utility and rc.get("rate_class") == rate_class:
            tiers = rc.get("li_discount_tiers") or []
            if not tiers:
                return None, "total"
            lowest = min(tiers, key=lambda t: t.get("discount_percent", 0))
            return lowest.get("discount_percent"), lowest.get("applies_to", "total")
    return None, "total"

# Initialize storage (will use SQLite by default)
from storage_config import get_storage
storage = get_storage()

# Reinitialize client_manager with correct path
from client_manager import ClientManager
client_manager = ClientManager(config_file=USERS_FILE)

# Update the global instance in auth_middleware
import auth_middleware
auth_middleware.client_manager = client_manager

from fastapi import FastAPI, HTTPException, Path as FastAPIPath, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Dict, Optional, Any, Union, Tuple
from pathlib import Path
import math
import smtplib
from collections import defaultdict
import os
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, date

# Multi-tenant imports
from client_manager import ClientManager, ClientConfig
from auth_middleware import (
    get_current_client,
    get_current_client_optional,
    verify_utility_access,
    verify_segment_access,
    filter_utilities_by_access,
    check_internal_rate_limit,
    client_manager
)

# Feature routers
from installer_routes import router as installer_router
from partner_api import router as partner_router
from partner_auth import partner_manager
import one_time_secret

# Import your existing engine
from savings_engine_cli import (
    SavingsEngine, SolutionConfig, Facility, MonthlyLoad,
    load_tariff_library, make_placeholder_tariff,
    estimate_bill_savings, bill_savings_detail, simple_payback, irr, load_state_rates
)

# Import the formula builder
from formula_builder import formula_builder, FormulaError, ResidentialLoadFactor, reload_climate_data, reload_state_rates_data

import re
from hashlib import sha256
from uuid import uuid4

# FastAPI app
app = FastAPI(
    title="Energy Savings Analysis API",
    description="API for analyzing energy tariffs and calculating solution savings",
    version="2.0.0"
)


# CORS middleware for web UI
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify your domain
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(installer_router)
app.include_router(partner_router)


@app.exception_handler(RequestValidationError)
async def v1_validation_exception_handler(request: Request, exc: RequestValidationError):
    """
    §7 "Validation" category for /v1/* only: reformat FastAPI's default
    validation error into the same {category, message} shape every other
    /v1/ error uses, naming the offending field — so a partner's client
    code can switch on `error.category` uniformly instead of needing a
    special case just for "my request didn't parse."

    Every other route (the existing internal product's /api/* endpoints)
    is deliberately untouched — this replicates FastAPI's own default
    handler verbatim for them, so nothing about their error shape changes.
    """
    if request.url.path.startswith("/v1/"):
        errors = exc.errors()
        if errors:
            loc = errors[0].get("loc", ())
            field = ".".join(str(p) for p in loc[1:]) or (str(loc[-1]) if loc else "request")
            message = f"{field}: {errors[0].get('msg', 'invalid value')}"
        else:
            message = "Invalid request."
        return JSONResponse(status_code=422, content={"detail": {"category": "validation", "message": message}})

    return JSONResponse(status_code=422, content=jsonable_encoder({"detail": exc.errors()}))

# Mount frontend static files
frontend_path = Path(__file__).parent.parent.parent / "frontend"
if frontend_path.exists():
    app.mount("/static", StaticFiles(directory=str(frontend_path)), name="static")

        # Serve match.html at root
    @app.get("/")
    async def serve_frontend():
        index_path = frontend_path / "index.html"
        return FileResponse(index_path)
else:
    @app.get("/")
    async def root():
        return {"message": "API is running. Frontend files not found."}

# Authentication models
class LoginIn(BaseModel):
    username: str  # can be email or username
    password: str

class LoginOut(BaseModel):
    api_key: str
    user_id: str
    name: str
    tier: str
    client_scope: List[str]
    access_scope: str

class VerifyIn(BaseModel):
    api_key: str

class UserInfo(BaseModel):
    user_id: str
    name: str
    tier: str
    client_scope: List[str]
    access_scope: str = "residential"
    has_password: bool = False

VALID_USER_TIERS = {"user", "client_admin", "partner_admin", "superadmin"}
VALID_ACCESS_SCOPES = {"residential", "business", "both"}

# What a partner_admin may assign to a user they create/edit within their own
# partner — capped below VALID_USER_TIERS so they can set up client_admins for
# their partner's clients, same as superadmin can, but can't mint another
# partner_admin or a superadmin. Only superadmin can assign those two tiers.
PARTNER_ADMIN_ASSIGNABLE_TIERS = {"user", "client_admin"}

class AdminCreateUserRequest(BaseModel):
    name: str
    email: str
    password: str
    tier: str = "user"
    client_scope: str = ""
    partner_id: str = ""  # superadmin only; blank = "sustaine". Ignored for client_admin/partner_admin callers, who are always forced to their own partner_id.
    access_scope: str = "residential"
    notes: str = ""

class AdminUpdateUserRequest(BaseModel):
    name: str
    password: str = ""  # blank = leave unchanged
    tier: str = "user"
    client_scope: str = ""
    partner_id: str = ""  # superadmin only; see AdminCreateUserRequest
    access_scope: str = "residential"
    notes: str = ""
    active: bool = True

# Pydantic models for API requests/responses

class FacilityRequest(BaseModel):
    company: str
    address: Optional[str] = None
    utility: str
    rate_class: str
    annual_kwh: int
    peak_kw: float
    sheddable_kw: Optional[float] = None
    annual_gas_therms: Optional[float] = None  # NEW: Total annual therms CHANGED from gas bill in dollars
    fuel_type: str = "natural_gas"  # natural_gas, propane, or fuel_oil
    solar_capacity_kw: Optional[float] = None  # Legacy field; mapped to solar_roof_kw at analysis time
    solar_roof_kw: Optional[float] = None  # Roof scan ceiling for Solar capacity formula
    capacity_override_inputs: Optional[Dict[str, Dict[str, float]]] = None  # Per-solution override inputs
    li_discount_percent: Optional[float] = None  # LI bill discount percentage (0–100)
    li_discount_applies_to: Optional[str] = "total"  # "total" | "delivery_only" | "supply_only"
    low_income: bool = False        # customer qualifies for LI programs


class ResidentialUsageEstimateRequest(BaseModel):
    utility: str
    rate_class: str
    monthly_bill: Optional[float] = None  # required unless annual_kwh already known
    annual_kwh: Optional[float] = None  # e.g. already extracted from an uploaded bill photo
    monthly_heating_bill: Optional[float] = None
    fuel_type: Optional[str] = "natural_gas"  # natural_gas | propane | fuel_oil


class TariffComponent(BaseModel):
    name: str
    rate: float
    basis: str
    applies_months: List[int]
    peak_method: Optional[str] = None
    section: Optional[str] = "delivery"  # "delivery" | "supply"
    tiers: Optional[List[Dict[str, Any]]] = None
    tier_basis: Optional[str] = None
    tier_type: Optional[str] = None       # "block" | "threshold"
    threshold_tiers: Optional[List[Dict[str, Any]]] = None  # legacy; migrated to tiers on save


class TariffDelivery(BaseModel):
    demand_components: List[TariffComponent] = []
    energy_components: List[TariffComponent] = []
    fixed_components: List[TariffComponent] = []


class TariffInfo(BaseModel):
    utility: str
    rate_class: str
    effective_date: Optional[str] = None
    voltage: Optional[str] = None
    segment: Optional[str] = None  # "residential" | "business"
    li_eligible: Optional[bool] = None  # residential only: rate class qualifies for LI discount
    non_demand_rate_class: Optional[bool] = None
    notes: Optional[str] = None
    delivery: TariffDelivery
    li_discount_tiers: Optional[List[Dict]] = None
    rate_transitions: Optional[List[Dict]] = None  # [{label, discount_percent, applies_to}]


class SolutionResult(BaseModel):
    name: str
    solution_id: str = ""
    capacity: float
    capacity_unit: str
    capex: float  # Keep for backward compatibility
    original_capex: float
    capex_reduction: float
    adjusted_capex: float
    opex: float
    lifetime_years: int
    kwh_reduction_pct: float
    ncp_mode: str
    ncp_value: float
    cp_mode: str
    cp_value: float
    not_applicable: bool
    annual_savings: float
    base_annual_savings: float
    annual_revenue_from_incentives: float
    net_benefit: float
    payback_years: float
    irr_percent: Optional[float]
    applicable_incentives: List[str]
    incentive_details: List[Dict[str, Any]]
    total_incentive_value: float
    broker_margin: Dict[str, Any]
    kwh_reduced: float = 0.0
    ncp_kw_reduced: float = 0.0
    cp_kw_reduced: float = 0.0
    renter_eligible: bool = True
    description: str = ""
    rate_class_note: str = ""
    kwh_savings: float = 0.0
    ncp_savings: float = 0.0
    cp_savings: float = 0.0
    capacity_override: Optional[Dict[str, Any]] = None


class AnalysisResponse(BaseModel):
    facility: FacilityRequest
    baseline_bill: Dict[str, float]
    solutions: List[SolutionResult]


class QuoteRequest(BaseModel):
    facility: FacilityRequest
    solutions: List[str]
    baseline_bill: Dict[str, float]
    solution_details: List[SolutionResult]
    customer_email: Optional[str] = None
    answers: Optional[Dict[str, Any]] = None


class UtilityRateClass(BaseModel):
    utility: str
    rate_classes: List[str]
    load_factor: Optional[float] = None


class DeleteRecordsRequest(BaseModel):
    record_keys: List[Dict[str, str]]  # Changed from timestamps


class QuoteStatusUpdate(BaseModel):
    requested: bool
    requested_date: Optional[str] = None
    installers_contacted: List[str] = []


class QuoteUpdateRequest(BaseModel):
    status: Optional[QuoteStatusUpdate] = None


class IncentiveRequest(BaseModel):
    name: str
    basis: str
    unit: Optional[str] = None
    formula: Optional[str] = None
    tiers: Optional[List[Dict[str, Any]]] = None
    frequency: str
    duration: Optional[int] = None
    cap: Optional[Union[float, str]] = None
    taxability: bool = True
    effective_date: Optional[str] = None
    geocode: Optional[Dict[str, List[str]]] = None  # {"places"|"cdps"|"counties"|"unincorporated_counties": [FIPS, ...]}
    notes: Optional[str] = None
    eligibility_criteria: Dict[str, Any] = {}
    applicable_solutions: List[str]


class IncentiveEvaluation(BaseModel):
    name: str
    capex_reduction: float
    annual_revenue: float
    total_value: float
    applicable: bool
    eligibility_met: bool
    reason: Optional[str] = None
    geocode_caveat: Optional[str] = None


class AnalysisDataRequest(BaseModel):
    facility: FacilityRequest
    analysis_records: List[Dict[str, Any]]
    sort_code: Optional[str] = None


class TariffRequest(BaseModel):
    utility: str
    rate_class: str
    effective_date: Optional[str] = None
    voltage: Optional[str] = None
    segment: Optional[str] = None      # "residential" | "business"
    li_eligible: Optional[bool] = None  # residential only: qualifies for LI discount
    non_demand_rate_class: Optional[bool] = False
    notes: Optional[str] = None
    delivery: TariffDelivery
    li_discount_tiers: Optional[List[Dict]] = None
    rate_transitions: Optional[List[Dict]] = None


class TariffUpdateRequest(BaseModel):
    effective_date: Optional[str] = None
    voltage: Optional[str] = None
    segment: Optional[str] = None      # "residential" | "business"
    li_eligible: Optional[bool] = None  # residential only: qualifies for LI discount
    non_demand_rate_class: Optional[bool] = False
    notes: Optional[str] = None
    delivery: TariffDelivery
    li_discount_tiers: Optional[List[Dict]] = None
    rate_transitions: Optional[List[Dict]] = None

class FormulaTestRequest(BaseModel):
    formula: str
    variables: Optional[Dict[str, Union[int, float, str]]] = None

class UtilityConfigRequest(BaseModel):
    key: str
    utility_name: str
    state: str
    service_area: str = ""
    representative_city: str = ""
    hdd: float
    seasonal_cop: float
    solar_yield: Optional[float] = None
    export_credit_rate: Optional[float] = None
    load_factor: Optional[float] = None

    def to_entry(self) -> dict:
        entry = {
            "utility_name": self.utility_name,
            "state": self.state,
            "service_area": self.service_area,
            "representative_city": self.representative_city,
            "hdd": self.hdd,
            "seasonal_cop": self.seasonal_cop,
        }
        if self.solar_yield is not None:
            entry["solar_yield"] = self.solar_yield
        if self.export_credit_rate is not None:
            entry["export_credit_rate"] = self.export_credit_rate
        if self.load_factor is not None:
            entry["load_factor"] = self.load_factor
        return entry

# -------------------------
# Authentication Helper Functions
# -------------------------
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")

def _load_users_map() -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(USERS_FILE):
        raise HTTPException(status_code=500, detail="Users file missing on server.")

    with open(USERS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
        users = data.get("users")

        if isinstance(users, dict):
            return users
        elif isinstance(users, list):
            return {u.get("email") or u.get("username", f"u{idx}"): u for idx, u in enumerate(users)}
        return {}


def _as_list(scope_val: Any) -> List[str]:
    if scope_val is None or scope_val == "":
        return []
    if isinstance(scope_val, list):
        return [str(s).strip() for s in scope_val if str(s).strip()]
    if isinstance(scope_val, str):
        parts = re.split(r"[,\s;]+", scope_val)
        return [p for p in (s.strip() for s in parts) if p]
    return []


def _verify_password(stored_hash: str, provided: str) -> bool:
    if not stored_hash:
        return True
    if stored_hash.startswith("plain:"):
        return provided == stored_hash.split("plain:", 1)[1]
    if stored_hash.startswith("sha256:"):
        return sha256(provided.encode("utf-8")).hexdigest() == stored_hash.split("sha256:", 1)[1]
    if _SHA256_HEX.match(stored_hash):
        return sha256(provided.encode("utf-8")).hexdigest() == stored_hash
    return provided == stored_hash


def _find_user(users_map: Dict[str, Dict[str, Any]], username_or_email: str) -> Optional[tuple[str, Dict[str, Any]]]:
    key = username_or_email.strip()
    for email_key in users_map.keys():
        if email_key.lower() == key.lower():
            return email_key, users_map[email_key]
    for email_key, u in users_map.items():
        if str(u.get("username", "")).strip() == key:
            return email_key, u
    return None


def _find_user_by_api_key(api_key: str) -> Optional[tuple[str, Dict[str, Any]]]:
    users_map = _load_users_map()
    for email_key, u in users_map.items():
        if api_key and api_key == u.get("api_key"):
            return email_key, u
    return None


def _user_info_from_record(email_key: str, u: Dict[str, Any]) -> UserInfo:
    return UserInfo(
        user_id=email_key,
        name=u.get("name") or u.get("username") or email_key,
        tier=u.get("tier", "basic"),
        client_scope=_as_list(u.get("client_scope")),
        access_scope=u.get("access_scope") or "residential",
        has_password=bool(u.get("password_hash", "")),
    )

# Email Verification Endpoints
@app.post("/api/register-free")
async def register_free(request: Request):
    """
    Disabled (2026-11-10): self-service free registration was gated by a
    password ("FreeEnergy") printed in plain text and pre-filled on
    chargg-landing.html's own signup form — not a real credential — and a
    free account's client_scope fell through to "default"'s entitlement in
    production (all_utilities: true), so anyone with an email address could
    mint themselves access to every utility in the system. Closed as a real
    open gate, not a routine deprecation. The original implementation
    (magic-link provisioning via pending_users.json, client_manager.
    register_free_user) is preserved in git history if this is ever
    revisited with real gating.
    """
    raise HTTPException(
        status_code=410,
        detail="Free self-service registration is no longer available. Contact Sustaine for access."
    )


@app.get("/api/verify-token")
async def verify_token(token: str):
    """Disabled (2026-11-10) alongside /api/register-free — see its docstring."""
    raise HTTPException(
        status_code=410,
        detail="Free self-service registration is no longer available. Contact Sustaine for access."
    )


# -------------------------
# Authentication Endpoints
# -------------------------
@app.post("/api/login", response_model=LoginOut)
def login(body: LoginIn):
    users_map = _load_users_map()
    found = _find_user(users_map, body.username)
    if not found:
        raise HTTPException(status_code=401, detail="Invalid username or password")

    email_key, user = found
    if not user.get("active", True):
        raise HTTPException(status_code=403, detail="User inactive")

    stored = user.get("password_hash", "")
    if not _verify_password(stored, body.password):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    api_key = user.get("api_key") or str(uuid4())
    info = _user_info_from_record(email_key, user)

    return LoginOut(
        api_key=api_key,
        user_id=info.user_id,
        name=info.name,
        tier=info.tier,
        client_scope=info.client_scope,
        access_scope=info.access_scope,
    )

@app.post("/api/auth/verify", response_model=UserInfo)
def verify_token(body: VerifyIn):
    users_map = _load_users_map()
    for email_key, u in users_map.items():
        if body.api_key and body.api_key == u.get("api_key"):
            if not u.get("active", True):
                raise HTTPException(status_code=403, detail="User inactive")
            return _user_info_from_record(email_key, u)
    raise HTTPException(status_code=401, detail="Invalid API key")

@app.get("/api/current-user", response_model=UserInfo)
def current_user(x_api_key: Optional[str] = Header(None)):
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing API key")

    found = _find_user_by_api_key(x_api_key)
    if not found:
        raise HTTPException(status_code=401, detail="Invalid API key")

    email_key, user = found
    if not user.get("active", True):
        raise HTTPException(status_code=403, detail="User inactive")

    return _user_info_from_record(email_key, user)


@app.post("/api/set-password")
async def set_password(
        request: Request,
        client: ClientConfig = Depends(get_current_client)
):
    """
    Set or change a user's password.
    Requires a valid API key (user must already be authenticated).
    Works identically for first-time set and password change.
    """
    body = await request.json()
    password = body.get("password", "").strip()

    # Basic validation
    if not password:
        raise HTTPException(status_code=400, detail="Password is required.")
    if len(password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters."
        )

    new_hash = hashlib.sha256(password.encode()).hexdigest()

    # Write to disk
    with _users_lock:
        users_data = load_users()
        if client.user_id not in users_data["users"]:
            raise HTTPException(status_code=404, detail="User not found.")
        users_data["users"][client.user_id]["password_hash"] = new_hash
        save_users(users_data)

    # Update in-memory client_manager so auth works immediately
    if client.user_id in client_manager.users:
        client_manager.users[client.user_id].password_hash = new_hash

    return {"status": "ok", "message": "Password updated successfully."}


# Global engine instances
tariff_lookup = None
savings_engine = None
solution_config = None


# ============================================================================
# NEW PYDANTIC MODELS FOR PARTNER ENDPOINTS
# ============================================================================

class TrackEventRequest(BaseModel):
    client_id: str
    event_type: str  # 'link_clicked', 'analysis_completed', 'account_created'
    session_id: str
    metadata: Dict[str, Any] = {}


# ============================================================================
# NEW PUBLIC PARTNER ENDPOINTS
# ============================================================================

@app.get("/api/public/partner/{slug}")
async def get_partner_branding(slug: str):
    """
    PUBLIC endpoint - Get partner branding info by slug.
    No authentication required.

    Returns client_id, company name, and logo_url for the partner.
    """
    try:
        # Load clients config
        clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
        if not clients_path.exists():
            raise HTTPException(status_code=404, detail="Clients configuration not found")

        clients_data = json.loads(clients_path.read_text())

        # Find client by partner_slug. Note: "partner_slug" here predates the
        # new partner-credential model — it's chargg.org's own branded-URL
        # slug for one of its resold clients, unrelated to partner_id. Only
        # sustaine's clients have one today.
        sustaine_clients = clients_data.get("partners", {}).get("sustaine", {}).get("clients", {})
        for client_id, client_info in sustaine_clients.items():
            if client_info.get("partner_slug") == slug:
                return {
                    "client_id": client_id,
                    "company_name": client_info.get("name", client_id),
                    "logo_url": client_info.get("logo_url", "using_logo.png")
                }

        raise HTTPException(status_code=404, detail=f"Partner '{slug}' not found")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load partner info: {str(e)}")


@app.post("/api/public/track-event")
async def track_partner_event(request: TrackEventRequest):
    """
    PUBLIC endpoint - Track partner link events.
    No authentication required.

    Events:
    - link_clicked: User visited partner link
    - analysis_completed: User finished modeling solutions
    - account_created: User signed up (tracked from signup endpoint)
    """
    try:
        # Validate event type
        valid_events = ['link_clicked', 'analysis_completed', 'account_created']
        if request.event_type not in valid_events:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid event_type. Must be one of: {', '.join(valid_events)}"
            )

        # Get storage adapter (uses SQLite by default)
        from storage_config import get_storage
        storage = get_storage()

        # Check if we have a lead_events table method
        # If using SQLite, we need to add the record directly
        if hasattr(storage, 'execute_query'):
            # SQLite adapter - insert directly
            storage.execute_query(
                """INSERT INTO lead_events (client_id, event_type, session_id, metadata, timestamp)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (
                    request.client_id,
                    request.event_type,
                    request.session_id,
                    json.dumps(request.metadata)
                )
            )
        else:
            # Fallback for other storage types - could log to file
            print(f"Lead event: {request.client_id} - {request.event_type} - {request.session_id}")

        return {"status": "success", "event_type": request.event_type}

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error tracking event: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to track event: {str(e)}")


@app.get("/api/client-branding/{client_id}")
async def get_client_branding(
        client_id: str,
        partner_id: str = "",
        x_api_key: Optional[str] = Header(None)
):
    """
    Get client branding info (logo, name). Public — never requires a key
    (every current caller is already logged in and calls this via
    authenticatedFetch anyway, but this stays callable with no session so a
    future pre-login page isn't blocked).

    partner_id resolution: an authenticated caller's own partner_id always
    wins (read straight off their X-API-Key, same boundary as everywhere
    else in this file) — nothing for the frontend to pass explicitly in the
    normal case. ?partner_id= is only an escape hatch for a genuinely
    unauthenticated caller; defaults to "sustaine" if neither is available,
    matching this endpoint's behavior from before partner_id existed here.

    logo_url is ALWAYS a URL now, never a bare sentinel like the old
    "using_logo.png" default: a real stored http(s) URL passes through
    unchanged, otherwise this always returns this client's own
    /api/client-logo/<partner_id>/<client_id> — whether or not a logo has
    actually been uploaded. A client with nothing uploaded gets a URL that
    404s, which renders as a broken image, deliberately: that's the signal
    this client still needs a logo, not a silent fallback to Chargg's own
    branding.
    """
    try:
        resolved_client = client_manager.authenticate(x_api_key) if x_api_key else None
        effective_partner_id = resolved_client.partner_id if resolved_client else (partner_id.strip() or "sustaine")

        clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
        if not clients_path.exists():
            raise HTTPException(status_code=404, detail="Clients configuration not found")

        clients_data = json.loads(clients_path.read_text())

        client_info = clients_data.get("partners", {}).get(effective_partner_id, {}).get("clients", {}).get(client_id)
        if not client_info:
            raise HTTPException(status_code=404, detail=f"Client '{client_id}' not found")

        stored_logo = client_info.get("logo_url", "")
        if stored_logo.startswith("http://") or stored_logo.startswith("https://"):
            logo_url = stored_logo
        else:
            logo_url = f"/api/client-logo/{effective_partner_id}/{client_id}"

        return {
            "client_id": client_id,
            "partner_id": effective_partner_id,
            "company_name": client_info.get("name", client_id),
            "logo_url": logo_url,
            "allowed_utilities": client_info.get("allowed_utilities", [])
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load client branding: {str(e)}")


ALLOWED_LOGO_CONTENT_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2MB — a logo, not a bill scan


@app.post("/api/admin/clients/{client_id}/logo")
async def upload_client_logo(
        client_id: str,
        file: UploadFile = File(...),
        partner_id: str = "",
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Upload a client's logo (superadmin for any partner, or partner_admin
    for their own partner only) — same partner/client boundary as every
    other client-scoped admin route (_resolve_client_scope_for_lookup,
    defined below; used here as a forward reference, resolved fine since
    this only runs at request time, long after module load).

    Stored at data/clients/<partner_id>/<client_id>/logo.<ext> — see
    data_store.save_client_logo's own docstring for why that location
    specifically, not frontend/ and not a shared pool.
    """
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    resolved_partner_id, _ = _resolve_client_scope_for_lookup(client_id, client, partner_id)

    if file.content_type not in ALLOWED_LOGO_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="Logo must be PNG, JPEG, or WebP.")

    content = await file.read()
    if len(content) > MAX_LOGO_BYTES:
        raise HTTPException(status_code=400, detail="Logo must be 2MB or smaller.")

    data_store.save_client_logo(client_id, resolved_partner_id, ALLOWED_LOGO_CONTENT_TYPES[file.content_type], content)

    return {
        "partner_id": resolved_partner_id,
        "client_id": client_id,
        "logo_url": f"/api/client-logo/{resolved_partner_id}/{client_id}"
    }


@app.get("/api/client-logo/{partner_id}/{client_id}")
async def get_client_logo(partner_id: str, client_id: str):
    """
    Serves a client's uploaded logo file directly — public, no auth, since
    this is referenced as a bare <img src> URL and a browser's own image
    fetch never attaches the X-API-Key header. No fallback to a default
    image: a client with nothing uploaded gets a 404, which is a broken
    image in the page — see get_client_branding's docstring for why that's
    the deliberate behavior, not a bug.
    """
    logo_path = data_store.find_client_logo(client_id, partner_id)
    if not logo_path:
        raise HTTPException(status_code=404, detail="No logo uploaded for this client.")
    return FileResponse(logo_path)


def initialize_engine():
    """Initialize the savings engine with tariff and solution data"""
    global tariff_lookup, savings_engine, solution_config

    try:
        # Use the original load_tariff_library function with DataStore path
        # This ensures proper data structure for the SavingsEngine
        tariff_path = Path(DATA_DIR) / "shared" / "tariff_library.json"
        tariff_data = load_tariff_library(str(tariff_path))

        if not tariff_data:
            tariff_data = make_placeholder_tariff()

        tariff_lookup = lambda u, r: tariff_data.get((u, r), [])
        savings_engine = SavingsEngine(tariff_lookup)

        # Load solutions for default client initially
        solutions_data = data_store.load_solutions_config("default")
        solution_config = SolutionConfig(solutions_data)

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise RuntimeError(f"Could not initialize engine: {e}")


def calculate_fixed_components(utility: str, rate_class: str) -> Dict[str, float]:
    """Calculate monthly fixed charges from tariff data"""
    try:
        # Load shared tariff library using DataStore
        tariff_data_dict = data_store.load_tariff_library()

        # Find the matching tariff
        for rate_class_data in tariff_data_dict.get("rate_classes", []):
            if (rate_class_data.get("utility") == utility and
                    rate_class_data.get("rate_class") == rate_class):

                fixed_components = rate_class_data.get("delivery", {}).get("fixed_components", [])

                fixed_breakdown = {}
                total_fixed = 0.0

                for component in fixed_components:
                    name = component.get("name", "Unknown")
                    rate = component.get("rate", 0.0)
                    fixed_breakdown[name] = rate
                    total_fixed += rate

                return fixed_breakdown

        return {}

    except Exception as e:
        print(f"Error calculating fixed components: {e}")
        return {}


def calculate_enhanced_baseline(facility: Facility) -> Dict[str, float]:
    """
    Calculate baseline bill. Used to also layer "Fixed_<name>" duplicate
    keys onto price_yearly's own output via calculate_fixed_components —
    removed (2026-11-09): those keys always mirrored component names
    price_yearly already produces (delivery.fixed_components, e.g.
    "Customer Charge"), the TOTAL/monthly bump they were meant to carry
    was dead code (gated on a "Fixed Charges Total" key calculate_fixed_
    components never actually sets), and nothing downstream read the
    Fixed_ keys themselves — except apply_li_discount's TOTAL/DELIVERY_
    TOTAL recompute, which sums every non-reserved key in the dict and so
    silently double-counted every fixed component on any low-income
    analysis (confirmed live: a 5% LI discount on ComEd Residential Single
    Family raised the annual bill from $2,134 to $2,247 instead of
    lowering it). calculate_fixed_components itself is unaffected and
    still used by /api/estimate-residential-usage.
    """
    try:
        return savings_engine.price_yearly(facility)
    except Exception as e:
        print(f"Error in enhanced baseline calculation: {e}")
        return savings_engine.price_yearly(facility)


def format_financial_result(value: float) -> float:
    """Format financial values, handling NaN and infinity"""
    if math.isnan(value) or math.isinf(value):
        return 0.0
    return round(value, 2)


def format_payback(value: float) -> float:
    """Format payback values, converting infinity to large number for JSON"""
    if math.isnan(value) or math.isinf(value):
        return 9999.0
    return round(value, 1)


def format_irr(irr_value: Optional[float]) -> Optional[float]:
    """Format IRR as percentage, handling special cases"""
    if irr_value is None:
        return None
    if math.isinf(irr_value):
        return 999.9
    if math.isnan(irr_value):
        return None
    return round(irr_value * 100, 1)


def send_quote_request_email(quote_request: QuoteRequest):
    """Send email notification for quote request"""
    try:
        smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
        smtp_port = int(os.getenv('SMTP_PORT', '587'))
        smtp_username = os.getenv('SMTP_USERNAME', '')
        smtp_password = os.getenv('SMTP_PASSWORD', '')

        if not smtp_username or not smtp_password:
            print("WARNING: Email credentials not configured. Quote request email not sent.")
            return

        msg = MIMEMultipart()
        msg['From'] = smtp_username
        msg['To'] = 'info@sustaine.com'
        msg['Subject'] = f'Quote Request from {quote_request.facility.company}'

        body = f"""
New Quote Request Received

FACILITY DETAILS:
Company: {quote_request.facility.company}
Address: {quote_request.facility.address or 'Not provided'}
Utility: {quote_request.facility.utility}
Rate Class: {quote_request.facility.rate_class}
Annual kWh: {quote_request.facility.annual_kwh:,}
Peak kW: {quote_request.facility.peak_kw}

BASELINE BILL:
Annual Total: ${quote_request.baseline_bill.get('TOTAL', 0):,.2f}

REQUESTED SOLUTIONS:
{chr(10).join([f"• {solution}" for solution in quote_request.solutions])}

SOLUTION DETAILS:
"""

        for solution in quote_request.solution_details:
            body += f"""
{solution.name}:
  - Annual Savings: ${solution.annual_savings:,.2f}
  - CapEx (with incentives): ${solution.adjusted_capex:,.2f}
  - Payback: {solution.payback_years:.1f} years
  - IRR: {solution.irr_percent or 0:.1f}%
  - Applicable Incentives: {', '.join(solution.applicable_incentives) if solution.applicable_incentives else 'None'}
"""

        body += f"""

Request submitted on: {datetime.now().strftime('%Y-%m-%d at %H:%M:%S')}

Please follow up with {quote_request.facility.company} to discuss their energy savings opportunities.
        """

        msg.attach(MIMEText(body, 'plain'))

        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_username, smtp_password)
        text = msg.as_string()
        server.sendmail(smtp_username, 'info@sustaine.com', text)
        server.quit()

        print(f"Quote request email sent successfully for {quote_request.facility.company}")

    except Exception as e:
        print(f"Failed to send quote request email: {str(e)}")


def send_new_quote_notification_email(quote_data: dict, segment: Optional[str]):
    """Internal notification that a new quote landed in quotes.json via
    POST /api/save-quote — manual stand-in until installer hand-off is
    automated. Goes only to malcolm.smith@sustaine.com for now. resi-results.html
    and match.html (residential vs. business) both post to the same endpoint,
    so segment is resolved server-side via resolve_segment() rather than
    trusted from the client, same as everywhere else segment matters."""
    try:
        smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
        smtp_port = int(os.getenv('SMTP_PORT', '587'))
        smtp_username = os.getenv('SMTP_USERNAME', '')
        smtp_password = os.getenv('SMTP_PASSWORD', '')

        if not smtp_username or not smtp_password:
            print("WARNING: Email credentials not configured. New-quote notification not sent.")
            return

        notify_to = 'malcolm.smith@sustaine.com'
        facility = quote_data.get('facility', {})
        segment_label = segment or 'unknown segment'

        msg = MIMEMultipart()
        msg['From'] = smtp_username
        msg['To'] = notify_to
        msg['Subject'] = f"New {segment_label} quote request — {facility.get('company', 'Unknown')}"

        body = f"""New quote request saved to quotes.json

Segment: {segment_label}
Company: {facility.get('company', 'Unknown')}
Address: {facility.get('address') or 'Not provided'}
Utility: {facility.get('utility', 'Unknown')}
Rate Class: {facility.get('rate_class', 'Unknown')}
Customer Email: {quote_data.get('customer_email') or 'Not provided'}

Solutions requested:
{chr(10).join(f"- {s}" for s in quote_data.get('solutions', []))}

Submitted: {quote_data.get('timestamp', '')}
"""

        msg.attach(MIMEText(body, 'plain'))

        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_username, smtp_password)
        server.sendmail(smtp_username, notify_to, msg.as_string())
        server.quit()

        print(f"New-quote notification sent for {facility.get('company', 'Unknown')} ({segment_label})")

    except Exception as e:
        print(f"Failed to send new-quote notification email: {str(e)}")

# NEW - helper functions to calculate the reductions for kwh, kwCP, kwNCP based on the percentage returned
def calculate_kwh_reduction(solution_data, facility: Facility) -> float:
    """Calculate absolute kWh reduction from solution. Always based on a percentage = NO pathway for absolute kWh reduction"""
    # solution_data.kwh_reduction_pct already has the percentage value
    return facility.annual_kwh * (solution_data.kwh_reduction_pct / 100.0)

def calculate_ncp_reduction(solution_data, facility: Facility) -> float:
    """Calculate absolute non-coincident peak reduction from solution"""
    if solution_data.ncp_mode == "percent":
        # ncp_value is the percentage (e.g., 4.4094 means 4.4094%)
        return facility.peak_kw * (solution_data.ncp_value / 100.0)
    else:  # mode == "kw" ==> ncp_value is a kw amount (shouldn't happen based on allowed inputs, but handle it)
        return solution_data.ncp_value


def calculate_cp_reduction(solution_data, facility: Facility) -> float:
    """Calculate absolute coincident peak reduction from solution"""
    if solution_data.cp_mode == "percent":
        # cp_value is the percentage (e.g., 20.18 means 20.18%)
        return facility.peak_kw * (solution_data.cp_value / 100.0)
    else:  # mode == "kw"  ==> cp_value is a kw amount (shouldn't happen based on allowed inputs, but handle it)
        return solution_data.cp_value


async def _resolve_geocode(address: str, needed: bool = True) -> Optional[dict]:
    """Resolve an address against the Census geocoder once, returning whichever of
    Incorporated Places / Census Designated Places / Counties it has. An address is
    in at most one of place_geoid/cdp_geoid, never both (Census definition — a CDP is
    exactly the unincorporated-area counterpart to an incorporated place), but always
    has a county_geoid if it resolves at all.

    None if not needed/no address. Otherwise always a dict; 'resolved': False means
    Census could not match the address at all (bad/incomplete address) — distinct
    from a resolved address that simply has no entry in one of these layers (e.g. an
    unincorporated address legitimately has no Incorporated Place — that's not a
    failure, see evaluate_incentive's geocode matching)."""
    if not needed or not address or not address.strip():
        return None
    failed = {"resolved": False, "place_geoid": None, "cdp_geoid": None, "county_geoid": None}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                "https://geocoding.geo.census.gov/geocoder/geographies/onelineaddress",
                params={
                    "address": address,
                    "benchmark": "Public_AR_Current",
                    "vintage": "Current_Current",
                    "layers": "Incorporated Places,Census Designated Places,Counties",
                    "format": "json",
                },
            )
        if resp.status_code != 200:
            return failed
        matches = resp.json().get("result", {}).get("addressMatches", [])
        if not matches:
            return failed
        geographies = matches[0].get("geographies", {})
        places = geographies.get("Incorporated Places", [])
        cdps = geographies.get("Census Designated Places", [])
        counties = geographies.get("Counties", [])
        return {
            "resolved": True,
            "place_geoid": places[0].get("GEOID") if places else None,
            "cdp_geoid": cdps[0].get("GEOID") if cdps else None,
            "county_geoid": counties[0].get("GEOID") if counties else None,
        }
    except Exception:
        return failed


def evaluate_incentive(incentive: dict, solution_name: str, solution_data, facility: Facility, geocode_result: Optional[dict] = None,
                       fuel_kwh_per_unit: float = 29.307, non_demand_rate_class: bool = False) -> IncentiveEvaluation:
    """Evaluate if an incentive applies to a solution and calculate its value using formula engine"""

    #print(f"\n=== EVALUATING INCENTIVE: {incentive['name']} for {solution_name} ===")
    #print(f"Incentive basis: {incentive.get('basis', 'NOT SET')}")
    #print(f"Incentive formula: {incentive.get('formula', 'NOT SET')}")

    if solution_name not in incentive.get("applicable_solutions", []):
        #print(f"❌ Solution {solution_name} not in applicable solutions")
        return IncentiveEvaluation(
            name=incentive["name"],
            capex_reduction=0.0,
            annual_revenue=0.0,
            total_value=0.0,
            applicable=False,
            eligibility_met=False,
            reason="Solution not in applicable solutions list"
        )

    criteria = incentive.get("eligibility_criteria", {})
    eligibility_met = True
    reason = None

    if "utilities" in criteria:
        if facility.utility not in criteria["utilities"]:
            eligibility_met = False
            reason = f"Utility {facility.utility} not eligible"

    if "rate_classes" in criteria and eligibility_met:
        if facility.rate_class not in criteria["rate_classes"]:
            eligibility_met = False
            reason = f"Rate class {facility.rate_class} not eligible"

    if "min_annual_kwh" in criteria and eligibility_met:
        if facility.annual_kwh < criteria["min_annual_kwh"]:
            eligibility_met = False
            reason = f"Annual kWh {facility.annual_kwh} below minimum"

    if "max_annual_kwh" in criteria and eligibility_met:
        if facility.annual_kwh > criteria["max_annual_kwh"]:
            eligibility_met = False
            reason = f"Annual kWh {facility.annual_kwh} above maximum"

    if "min_peak_kw" in criteria and eligibility_met:
        if facility.peak_kw < criteria["min_peak_kw"]:
            eligibility_met = False
            reason = f"Peak kW {facility.peak_kw} below minimum"

    if "max_peak_kw" in criteria and eligibility_met:
        if facility.peak_kw > criteria["max_peak_kw"]:
            eligibility_met = False
            reason = f"Peak kW {facility.peak_kw} above maximum"

    if "segment" in criteria and eligibility_met:
        if facility.segment != criteria["segment"]:
            eligibility_met = False
            reason = f"Segment {facility.segment!r} does not match required {criteria['segment']!r}"

    if criteria.get("low_income_only") and eligibility_met:
        if not facility.low_income:
            eligibility_met = False
            reason = "Incentive is for low-income customers only"

    if "min_capacity" in criteria and eligibility_met:
        solution_capacity = getattr(solution_data, 'capacity', 0)
        if solution_capacity < criteria["min_capacity"]:
            eligibility_met = False
            reason = f"Solution capacity {solution_capacity} below minimum {criteria['min_capacity']}"

    if "max_capacity" in criteria and eligibility_met:
        solution_capacity = getattr(solution_data, 'capacity', 0)
        if solution_capacity > criteria["max_capacity"]:
            eligibility_met = False
            reason = f"Solution capacity {solution_capacity} above maximum {criteria['max_capacity']}"

    if not eligibility_met:
        #print(f"❌ Eligibility not met: {reason}")
        return IncentiveEvaluation(
            name=incentive["name"],
            capex_reduction=0.0,
            annual_revenue=0.0,
            total_value=0.0,
            applicable=True,
            eligibility_met=False,
            reason=reason
        )

    print(f"✅ Eligibility criteria met")

    # Geocode check — only if the incentive has a local eligibility restriction.
    # incentive["geocode"] is a dict of FIPS allow-lists by layer:
    #   places                  — incorporated place GEOID, e.g. a specific member city
    #   cdps                    — Census Designated Place GEOID, a named unincorporated community
    #   counties                — county GEOID, matches regardless of incorporation (whole-county
    #                             programs like DRCOG, which cover member cities AND unincorporated area)
    #   unincorporated_counties — county GEOID, but only when the address has NO incorporated
    #                             place (programs like SDCP that cover specific member cities
    #                             PLUS their county's unincorporated remainder, but not every
    #                             other incorporated city that happens to share the county)
    incentive_geocode = incentive.get("geocode")
    if incentive_geocode:
        if geocode_result is None:
            return IncentiveEvaluation(
                name=incentive["name"], capex_reduction=0.0, annual_revenue=0.0,
                total_value=0.0, applicable=True, eligibility_met=True,
                geocode_caveat="Address required to verify local eligibility",
            )
        elif not geocode_result["resolved"]:
            return IncentiveEvaluation(
                name=incentive["name"], capex_reduction=0.0, annual_revenue=0.0,
                total_value=0.0, applicable=True, eligibility_met=True,
                geocode_caveat="Could not verify local eligibility — enter a full street address",
            )
        else:
            place_geoid = geocode_result.get("place_geoid")
            cdp_geoid = geocode_result.get("cdp_geoid")
            county_geoid = geocode_result.get("county_geoid")
            matched = (
                (place_geoid and place_geoid in incentive_geocode.get("places", [])) or
                (cdp_geoid and cdp_geoid in incentive_geocode.get("cdps", [])) or
                (county_geoid and county_geoid in incentive_geocode.get("counties", [])) or
                (not place_geoid and county_geoid and county_geoid in incentive_geocode.get("unincorporated_counties", []))
            )
            if not matched:
                return IncentiveEvaluation(
                    name=incentive["name"], capex_reduction=0.0, annual_revenue=0.0,
                    total_value=0.0, applicable=True, eligibility_met=False,
                    reason="Address not in eligible area",
                )

    capex_reduction = 0.0
    annual_revenue = 0.0
    basis = incentive.get("basis", "")
    formula_text = incentive.get("formula", "")

    # Threshold tier lookup: find the first tier whose up_to >= capacity, use its value as formula_text
    if incentive.get("tiers"):
        solution_capacity = getattr(solution_data, 'capacity', 0)
        formula_text = str(incentive["tiers"][-1].get("value", ""))
        for tier in incentive["tiers"]:
            if "up_to" not in tier or solution_capacity <= tier["up_to"]:
                formula_text = str(tier["value"])
                break

    _sol_capacity = getattr(solution_data, 'capacity', 0)
    formula_variables = {
        'capex': getattr(solution_data, 'capex', 0),
        'annual_kwh': facility.annual_kwh,
        'peak_kw': facility.peak_kw,
        'capacity': _sol_capacity,
        'solar_capacity_kw': _sol_capacity,  # alias — Solar capacity formula returns kW
        'annual_savings': 0,
        'lifetime_years': getattr(solution_data, 'lifetime_years', 20),
        'opex': getattr(solution_data, 'opex', 0),
        'sheddable_kw': getattr(facility, 'sheddable_kw', 0),
        'utility': facility.utility,
        'rate_class': facility.rate_class,
        'fuel_type': getattr(facility, 'fuel_type', 'natural_gas'),
        'fuel_kwh_per_unit': fuel_kwh_per_unit,
        'non_demand_rate_class': non_demand_rate_class,
        'annual_gas_therms': getattr(facility, 'annual_gas_therms', 0),
        'kwh_reduction': calculate_kwh_reduction(solution_data, facility),
        'ncp_reduction_kw': calculate_ncp_reduction(solution_data, facility),
        'cp_reduction_kw': calculate_cp_reduction(solution_data, facility),
        'total_kwh_rate': getattr(facility, 'total_kwh_rate', 0.0),
        'total_ncp_rate': getattr(facility, 'total_ncp_rate', 0.0),
        'total_cp_rate': getattr(facility, 'total_cp_rate', 0.0),
    }

    try:
        if basis == "percentage_capex":
            try:
                pct = float(formula_text) / 100.0
            except ValueError:
                pct = formula_builder.evaluate_formula(formula_text, formula_variables) / 100.0
            if incentive.get("frequency") == "one_time_capex":
                capex_reduction = solution_data.capex * pct
            else:
                annual_revenue = solution_data.capex * pct
                if incentive.get("frequency") == "monthly":
                    annual_revenue = annual_revenue * 12
                elif incentive.get("frequency") == "quarterly":
                    annual_revenue = annual_revenue * 4

        elif basis == "dollars_per_unit":
            try:
                rate = float(formula_text)
            except ValueError:
                rate = formula_builder.evaluate_formula(formula_text, formula_variables)
            unit_value = formula_variables['capacity']
            if incentive.get("frequency") == "one_time_capex":
                capex_reduction = rate * unit_value
            else:
                annual_revenue = rate * unit_value
                if incentive.get("frequency") == "monthly":
                    annual_revenue = annual_revenue * 12
                elif incentive.get("frequency") == "quarterly":
                    annual_revenue = annual_revenue * 4

        elif basis == "formula":
            if incentive.get("frequency") == "one_time_capex":
                capex_reduction = formula_builder.evaluate_formula(formula_text, formula_variables)
            else:
                annual_revenue = formula_builder.evaluate_formula(formula_text, formula_variables)
                if incentive.get("frequency") == "monthly":
                    annual_revenue = annual_revenue * 12
                elif incentive.get("frequency") == "quarterly":
                    annual_revenue = annual_revenue * 4

        capex_reduction = max(0.0, capex_reduction)
        annual_revenue = max(0.0, annual_revenue)

    except (FormulaError, Exception) as e:
        print(f"🔴 ERROR evaluating incentive {incentive['name']}: {e}")
        capex_reduction = 0.0
        annual_revenue = 0.0

    cap_raw = incentive.get("cap")
    if cap_raw is not None:
        if isinstance(cap_raw, str):
            try:
                cap_raw = formula_builder.evaluate_formula(cap_raw, formula_variables)
            except Exception as e:
                print(f"⚠️  Cap formula error for {incentive.get('name')}: {e}")
                cap_raw = None
        if cap_raw:
            capex_reduction = min(capex_reduction, float(cap_raw))
            annual_revenue = min(annual_revenue, float(cap_raw))

    duration = incentive.get("duration")
    total_value = capex_reduction
    if annual_revenue > 0:
        if duration:
            total_value += annual_revenue * duration
        else:
            total_value += annual_revenue * formula_variables['lifetime_years']

    return IncentiveEvaluation(
        name=incentive["name"],
        capex_reduction=capex_reduction,
        annual_revenue=annual_revenue,
        total_value=total_value,
        applicable=True,
        eligibility_met=True,
        reason=None
    )


# API Endpoints
@app.on_event("startup")
async def startup_event():
    """Initialize the engine when the server starts"""
    try:
        initialize_engine()
    except Exception as e:
        print(f"STARTUP ERROR: {e}")
    # Seed/refresh the GitHub backup branch from the live disk copy.
    # Skipped automatically when nothing changed since the last backup.
    schedule_backup(Path(DATA_DIR) / "shared", "Startup snapshot of live admin data")


def _load_clients_config() -> Dict[str, Any]:
    clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
    if not clients_path.exists():
        return {}
    return json.loads(clients_path.read_text())


def _client_in_partner(client_scope: str, partner_id: str) -> bool:
    """Does this client_scope have a real configured entry under this
    partner? Used to validate a partner_admin/superadmin's assignment of a
    user or sub-resource to a client — distinct from entitlement resolution
    (resolve_utility_entitlement), which falls back to "default" on a miss;
    here a miss should be rejected outright rather than silently redirected."""
    clients = _load_clients_config().get("partners", {}).get(partner_id, {}).get("clients", {})
    return client_scope in clients


@app.get("/api/clients")
async def get_clients(
        partner_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
) -> List[Dict[str, Any]]:
    """
    Get list of client organizations (Super Admin, or Partner Admin for their
    own partner only). Superadmin's default result (no partner_id given) is
    unchanged from before partner_admin existed: distinct client_scopes from
    user accounts plus "sustaine"'s clients_config.json entries. A superadmin
    passing partner_id instead gets exactly that partner's configured clients
    — used when choosing a client for a user under some other partner. A
    partner_admin always sees exactly their own partner's configured clients
    (partner_id, if passed, is ignored for them) — there may be no users yet
    for a freshly-onboarded one, so that set comes from clients_config.json
    directly rather than being derived from existing users.
    """
    try:
        if client.tier not in ("superadmin", "partner_admin"):
            raise HTTPException(
                status_code=403,
                detail="Only Super Admins or Partner Admins can view the client list"
            )

        config_data = _load_clients_config()

        if client.tier == "partner_admin":
            if not client.partner_id:
                raise HTTPException(status_code=403, detail="Your account has no partner scope.")
            clients_data = config_data.get("partners", {}).get(client.partner_id, {}).get("clients", {})
            clients_list = [
                {
                    "client_id": client_id,
                    "name": info.get("name", client_id.replace("_", " ").title()),
                    "description": info.get("description", ""),
                    "active": info.get("active", True),
                }
                for client_id, info in clients_data.items()
            ]
            clients_list.sort(key=lambda x: x["name"])
            return clients_list

        if partner_id:
            clients_data = config_data.get("partners", {}).get(partner_id, {}).get("clients", {})
            clients_list = [
                {
                    "client_id": client_id,
                    "name": info.get("name", client_id.replace("_", " ").title()),
                    "description": info.get("description", ""),
                    "active": info.get("active", True),
                }
                for client_id, info in clients_data.items()
            ]
            clients_list.sort(key=lambda x: x["name"])
            return clients_list

        # Get distinct client scopes from users
        client_scopes = set()
        for user in client_manager.users.values():
            if user.client_scope:
                client_scopes.add(user.client_scope)

        # Add "default" if not present
        client_scopes.add("default")

        # Load client metadata from clients_config.json
        clients_list = []
        try:
            # Internal users/admin UI only ever see "sustaine"'s own
            # clients today — there's no cross-partner client admin yet.
            clients_data = config_data.get("partners", {}).get("sustaine", {}).get("clients", {})

            for client_id in client_scopes:
                client_info = clients_data.get(client_id, {})
                clients_list.append({
                    "client_id": client_id,
                    "name": client_info.get("name", client_id.replace("_", " ").title()),
                    "description": client_info.get("description", "")
                })
        except Exception as e:
            print(f"Error loading clients metadata: {e}")
            # Fallback
            for client_id in client_scopes:
                clients_list.append({
                    "client_id": client_id,
                    "name": client_id.replace("_", " ").title()
                })

        clients_list.sort(key=lambda x: x["name"])
        return clients_list

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load clients: {str(e)}"
        )


@app.get("/api/admin/users")
async def list_users(
        partner_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    List users with email, tier, and client_scope — superadmin sees
    everyone by default, or just one partner's users if partner_id is given
    (same optional-narrowing shape as /api/clients and /api/admin/
    utilities-catalog); partner_admin always sees only their own partner's
    users (partner_id, if passed, is ignored for them — same convention as
    create_client_admin); client_admin sees only their own client's users.
    Same boundary as _get_user_scoped, applied as a filter rather than a 404.
    """
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Superadmin, partner admin, or client admin access required")

    users_path = Path(DATA_DIR) / "shared" / "users_config.json"
    users_data = json.loads(users_path.read_text()).get("users", {})

    def _in_scope(u: Dict[str, Any]) -> bool:
        if client.tier == "client_admin":
            return u.get("client_scope") == client.client_scope
        if client.tier == "partner_admin":
            return (u.get("partner_id") or "sustaine") == client.partner_id
        # superadmin
        if partner_id:
            return (u.get("partner_id") or "sustaine") == partner_id.strip()
        return True

    return [
        {
            "email": u.get("email") or uid,
            "name": u.get("name", ""),
            "tier": u.get("tier", ""),
            "client_scope": u.get("client_scope", ""),
            "created": u.get("created", ""),
            "active": u.get("active", True),
        }
        for uid, u in users_data.items()
        if _in_scope(u)
    ]


def _resolve_admin_assignment(
        client: ClientConfig, tier_in: str, client_scope_in: str, partner_id_in: str
) -> Tuple[str, str, str]:
    """
    Resolves the effective (tier, client_scope, partner_id) an acting admin
    may assign to a user they're creating/editing, enforcing each tier's
    boundary:

    - client_admin: forced to tier='user' and their own client_scope (and
      transitively their own partner_id) — unchanged from before partner_admin
      existed.
    - partner_admin: capped to PARTNER_ADMIN_ASSIGNABLE_TIERS (can set up
      client_admins for their partner's clients, same as superadmin can, but
      can't mint another partner_admin or a superadmin); forced to their own
      partner_id; client_scope must be a real client configured under that
      partner, not an arbitrary string.
    - superadmin: full freedom — any VALID_USER_TIERS tier, any client_scope,
      any partner_id (blank defaults to "sustaine").
    """
    if client.tier == "client_admin":
        if not client.client_scope:
            raise HTTPException(status_code=403, detail="Your account has no client scope to add users under.")
        return "user", client.client_scope, client.partner_id

    if client.tier == "partner_admin":
        if not client.partner_id:
            raise HTTPException(status_code=403, detail="Your account has no partner scope.")
        if tier_in not in PARTNER_ADMIN_ASSIGNABLE_TIERS:
            raise HTTPException(
                status_code=400,
                detail=f"tier must be one of {sorted(PARTNER_ADMIN_ASSIGNABLE_TIERS)} for partner admins",
            )
        client_scope = client_scope_in.strip()
        if not client_scope or not _client_in_partner(client_scope, client.partner_id):
            raise HTTPException(
                status_code=400,
                detail=f"'{client_scope}' is not a configured client under your partner.",
            )
        return tier_in, client_scope, client.partner_id

    # superadmin
    if tier_in not in VALID_USER_TIERS:
        raise HTTPException(status_code=400, detail=f"tier must be one of {sorted(VALID_USER_TIERS)}")
    return tier_in, client_scope_in.strip(), (partner_id_in or "sustaine").strip() or "sustaine"


@app.post("/api/admin/users")
async def create_user_admin(
        body: AdminCreateUserRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Create a new user account — superadmin (any tier/client/partner),
    partner_admin (user/client_admin tier, any client within their own
    partner), or client_admin (plain user within their own client only).
    See _resolve_admin_assignment for the exact boundary each tier gets.
    """
    if client.tier not in ("superadmin", "client_admin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin, partner admin, or client admin access required")

    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    if body.access_scope not in VALID_ACCESS_SCOPES:
        raise HTTPException(status_code=400, detail=f"access_scope must be one of {sorted(VALID_ACCESS_SCOPES)}")

    tier, client_scope, partner_id = _resolve_admin_assignment(client, body.tier, body.client_scope, body.partner_id)

    try:
        user = client_manager.create_user(
            user_id=email,
            name=body.name.strip(),
            username=email,
            password=body.password,
            tier=tier,
            client_scope=client_scope,
            email=email,
            notes=body.notes.strip(),
            access_scope=body.access_scope,
            partner_id=partner_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "email": user.email,
        "name": user.name,
        "tier": user.tier,
        "client_scope": user.client_scope,
        "partner_id": user.partner_id,
        "access_scope": user.access_scope,
        "temporary_password": body.password,
    }


def _get_user_scoped(email: str, client: ClientConfig):
    """
    Look up a user by email, enforcing client_admin's own-client boundary and
    partner_admin's own-partner boundary. 404s rather than 403s for an
    out-of-scope target, so neither can use this to detect that a user
    outside their scope exists.
    """
    target = client_manager.get_user_by_id(email)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if client.tier == "client_admin" and target.client_scope != client.client_scope:
        raise HTTPException(status_code=404, detail="User not found")
    if client.tier == "partner_admin" and target.partner_id != client.partner_id:
        raise HTTPException(status_code=404, detail="User not found")
    return target


@app.get("/api/admin/users/{email}")
async def get_user_admin(
        email: str,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Look up one user by email (superadmin, partner_admin for their own partner, or client_admin for their own client)."""
    if client.tier not in ("superadmin", "client_admin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin, partner admin, or client admin access required")

    user = _get_user_scoped(email.strip().lower(), client)
    return {
        "email": user.email,
        "name": user.name,
        "tier": user.tier,
        "client_scope": user.client_scope,
        "partner_id": user.partner_id,
        "access_scope": user.access_scope,
        "notes": user.notes,
        "active": user.active,
    }


@app.put("/api/admin/users/{email}")
async def update_user_admin(
        email: str,
        body: AdminUpdateUserRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update an existing user — same tier boundaries as create_user_admin (see _resolve_admin_assignment)."""
    if client.tier not in ("superadmin", "client_admin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin, partner admin, or client admin access required")

    email = email.strip().lower()
    target = _get_user_scoped(email, client)

    if body.password and len(body.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    if body.access_scope not in VALID_ACCESS_SCOPES:
        raise HTTPException(status_code=400, detail=f"access_scope must be one of {sorted(VALID_ACCESS_SCOPES)}")

    tier, client_scope, partner_id = _resolve_admin_assignment(client, body.tier, body.client_scope, body.partner_id)

    try:
        user = client_manager.update_user(
            user_id=email,
            name=body.name.strip(),
            tier=tier,
            client_scope=client_scope,
            access_scope=body.access_scope,
            notes=body.notes.strip(),
            password=body.password or None,
            partner_id=partner_id,
            active=body.active,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "email": user.email,
        "name": user.name,
        "tier": user.tier,
        "client_scope": user.client_scope,
        "partner_id": user.partner_id,
        "access_scope": user.access_scope,
        "active": user.active,
        "password_changed": bool(body.password),
    }


@app.delete("/api/admin/users/{email}")
async def delete_user_admin(
        email: str,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Deactivate a user (superadmin, partner_admin for their own partner, or
    client_admin for their own client only).
    This is a soft delete — the record stays, but active=False blocks both
    fresh logins and any API key already issued to them.
    """
    if client.tier not in ("superadmin", "client_admin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin, partner admin, or client admin access required")

    email = email.strip().lower()
    if email == client.user_id:
        raise HTTPException(status_code=400, detail="You can't deactivate your own account.")

    _get_user_scoped(email, client)  # enforces the client_admin/partner_admin scope boundary

    try:
        client_manager.deactivate_user(email)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return {"message": f"Deactivated {email}"}


class AdminCreateClientRequest(BaseModel):
    client_id: str
    name: str
    description: str = ""
    allowed_utilities: List[str] = []
    all_utilities: bool = False
    partner_id: str = ""  # superadmin only; blank = "sustaine". Ignored for partner_admin callers, who are always forced to their own partner_id.


@app.post("/api/admin/clients")
async def create_client_admin(
        body: AdminCreateClientRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Onboard a new client under a partner (superadmin for any partner, or
    partner_admin for their own partner only) — the "set up clients" half of
    partner_admin's scope, alongside user management above. Previously this
    had no API at all; a client entry in clients_config.json could only be
    added by hand-editing the file.

    Deliberately does NOT validate allowed_utilities/all_utilities against
    the partner's own ceiling (see client_manager.resolve_utility_entitlement)
    — that resolver already intersects client-level and partner-level
    entitlement at read time, so a client created here wider than its
    partner's ceiling is automatically capped on every actual access check;
    there's nothing unsafe about allowing it at creation time too.

    Does, separately, require SOME explicit choice — all_utilities, or a
    non-empty allowed_utilities — never both left at their empty defaults.
    That's a different concern from the ceiling-conformance one above: this
    isn't checking the choice is valid relative to the partner, only that a
    real choice was made at all, rather than silently landing on zero access.
    """
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    if client.tier == "partner_admin":
        if not client.partner_id:
            raise HTTPException(status_code=403, detail="Your account has no partner scope.")
        partner_id = client.partner_id
    else:
        partner_id = (body.partner_id or "sustaine").strip() or "sustaine"

    client_id = body.client_id.strip()
    if not client_id or not re.match(r'^[A-Za-z0-9_-]+$', client_id):
        raise HTTPException(status_code=400, detail="client_id must be non-empty and contain only letters, digits, underscores, or hyphens.")

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required.")

    if not body.all_utilities and not body.allowed_utilities:
        raise HTTPException(status_code=400, detail="allowed_utilities must include at least one utility, or all_utilities must be true.")

    config_data = _load_clients_config()
    partners = config_data.setdefault("partners", {})
    if partner_id not in partners:
        raise HTTPException(status_code=404, detail=f"Partner '{partner_id}' not found.")

    clients = partners[partner_id].setdefault("clients", {})
    if client_id in clients:
        raise HTTPException(status_code=409, detail=f"Client '{client_id}' already exists under this partner.")

    new_entry: Dict[str, Any] = {
        "name": name,
        "description": body.description.strip(),
        "created": datetime.utcnow().strftime("%Y-%m-%d"),
        "active": True,
    }
    if body.all_utilities:
        new_entry["all_utilities"] = True
    else:
        new_entry["allowed_utilities"] = body.allowed_utilities

    clients[client_id] = new_entry

    clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
    clients_path.write_text(json.dumps(config_data, indent=2))

    # Physically provision the client's data directory. No solutions_config.json
    # needs provisioning inside it — load_solutions_config() already falls back
    # to this partner's "default" on a miss (see data_store.py). Note:
    # load_solution_questions() doesn't thread partner_id yet and always falls
    # back under "sustaine" — a pre-existing gap, same shape as the one already
    # tracked for free-signup provisioning; harmless until a non-"sustaine"
    # partner's client actually reaches the "Next Steps" quiz.
    data_store._get_client_path(client_id, partner_id=partner_id)

    return {"partner_id": partner_id, "client_id": client_id, **new_entry}


def _resolve_client_scope_for_lookup(
        client_id: str, client: ClientConfig, partner_id_override: str = ""
) -> Tuple[str, Dict[str, Any]]:
    """
    Resolve (effective_partner_id, client_entry) for a GET/PUT on one
    existing client, enforcing the same boundary as everywhere else:
    partner_admin only ever sees their own partner's clients (404, not 403,
    on a miss OR a cross-partner id — never distinguished); superadmin can
    target any partner via partner_id_override (blank = "sustaine", matching
    create_client_admin's own default).
    """
    if client.tier == "partner_admin":
        if not client.partner_id:
            raise HTTPException(status_code=403, detail="Your account has no partner scope.")
        partner_id = client.partner_id
    else:
        partner_id = (partner_id_override or "sustaine").strip() or "sustaine"

    clients = _load_clients_config().get("partners", {}).get(partner_id, {}).get("clients", {})
    entry = clients.get(client_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Client not found")

    return partner_id, entry


@app.get("/api/admin/clients/{client_id}")
async def get_client_admin(
        client_id: str,
        partner_id: str = "",
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Look up one client's current config (superadmin for any partner via
    ?partner_id=, or partner_admin for their own partner only)."""
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    resolved_partner_id, entry = _resolve_client_scope_for_lookup(client_id, client, partner_id)
    return {"partner_id": resolved_partner_id, "client_id": client_id, "active": True, **entry}


class AdminUpdateClientRequest(BaseModel):
    name: str
    description: str = ""
    allowed_utilities: List[str] = []
    all_utilities: bool = False
    partner_id: str = ""  # superadmin only; blank = "sustaine". Ignored for partner_admin callers.
    active: bool = True


@app.put("/api/admin/clients/{client_id}")
async def update_client_admin(
        client_id: str,
        body: AdminUpdateClientRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Update an existing client's name/description/utility access (superadmin
    for any partner, or partner_admin for their own partner only). The only
    way to widen/narrow a client's allowed_utilities was previously hand-
    editing clients_config.json directly — this is that, as an endpoint.

    Deliberately out of scope: renaming client_id (the directory/key — would
    mean physically moving data/clients/<partner>/<client_id>/) and moving a
    client to a different partner — both require real data migration, not a
    field update, and neither was asked for. Deactivating a client (soft
    delete) is handled by DELETE on this same path, not here — but this
    endpoint can also reactivate one, by submitting active=true.

    Same no-ceiling-validation reasoning as create_client_admin: widening
    allowed_utilities past the partner's own ceiling is harmless since
    resolve_utility_entitlement intersects at read time regardless of what's
    stored here. Does still require an explicit choice (all_utilities, or a
    non-empty allowed_utilities) — same "must choose, never silently zero"
    rule as create_client_admin, not a ceiling check.
    """
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    resolved_partner_id, entry = _resolve_client_scope_for_lookup(client_id, client, body.partner_id)

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required.")

    if not body.all_utilities and not body.allowed_utilities:
        raise HTTPException(status_code=400, detail="allowed_utilities must include at least one utility, or all_utilities must be true.")

    # Preserve every field this endpoint doesn't manage (created,
    # installer_source, logo_url, contact, ...) — start from the existing
    # entry, only overwrite what was actually submitted.
    updated_entry = dict(entry)
    updated_entry["name"] = name
    updated_entry["description"] = body.description.strip()
    updated_entry["active"] = body.active
    if body.all_utilities:
        updated_entry["all_utilities"] = True
        updated_entry.pop("allowed_utilities", None)
    else:
        updated_entry.pop("all_utilities", None)
        updated_entry["allowed_utilities"] = body.allowed_utilities

    config_data = _load_clients_config()
    config_data["partners"][resolved_partner_id]["clients"][client_id] = updated_entry

    clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
    clients_path.write_text(json.dumps(config_data, indent=2))

    return {"partner_id": resolved_partner_id, "client_id": client_id, **updated_entry}


@app.delete("/api/admin/clients/{client_id}")
async def deactivate_client_admin(
        client_id: str,
        partner_id: str = "",
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Deactivate a client (superadmin for any partner via ?partner_id=, or
    partner_admin for their own partner only) — soft delete, same pattern as
    delete_user_admin: the record and its data/clients/<id>/ directory stay,
    only active flips to False. Doesn't touch any user already assigned to
    this client_scope; that's a separate, conscious decision for whoever
    manages those accounts, not an automatic cascade.
    """
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    resolved_partner_id, entry = _resolve_client_scope_for_lookup(client_id, client, partner_id)

    updated_entry = dict(entry)
    updated_entry["active"] = False

    config_data = _load_clients_config()
    config_data["partners"][resolved_partner_id]["clients"][client_id] = updated_entry

    clients_path = Path(DATA_DIR) / "shared" / "clients_config.json"
    clients_path.write_text(json.dumps(config_data, indent=2))

    return {"message": f"Deactivated {client_id}"}


@app.get("/api/admin/utilities-catalog")
async def get_utilities_catalog(
        partner_id: str = "",
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Full sorted list of distinct utility names across the entire tariff
    library (superadmin or partner_admin) — the same source /v1/coverage
    draws from. Neither existing utility endpoint fits here: /api/utilities
    is filtered down to the caller's own access (wrong — this needs the full
    catalog to choose from), and /api/utilities-config is superadmin-only in
    a way that would block partner_admin.

    Optional partner_id narrows the list to that partner's own utility
    ceiling — used by clients-admin.html so the picker only ever offers
    utilities that partner can actually grant, rather than the whole
    catalog with most of it silently capped away at
    client_manager.resolve_utility_entitlement with no indication in the UI.
    partner_admin is always forced to their own partner_id regardless of
    what's passed, same boundary as everywhere else (_resolve_client_scope_
    for_lookup, create_client_admin). Left blank — as partners-admin.html
    does, setting a partner's OWN ceiling, which has nothing above it to be
    filtered against — returns the full, unfiltered catalog, unchanged from
    before this filter existed.
    """
    if client.tier not in ("superadmin", "partner_admin"):
        raise HTTPException(status_code=403, detail="Superadmin or partner admin access required")

    tariff_data = data_store.load_tariff_library()
    utilities = sorted({rc.get("utility", "") for rc in tariff_data.get("rate_classes", []) if rc.get("utility")})

    effective_partner_id = client.partner_id if client.tier == "partner_admin" else partner_id.strip()
    if not effective_partner_id:
        return utilities

    partner = partner_manager.get_partner(effective_partner_id)
    if not partner or partner.all_utilities:
        return utilities

    allowed = set(partner.allowed_utilities)
    return [u for u in utilities if u in allowed]


@app.get("/api/admin/partners-catalog")
async def get_partners_catalog(client: ClientConfig = Depends(get_current_client_optional)):
    """
    List of configured partners (superadmin only — this is for choosing which
    partner a new user or client belongs to, a decision only a superadmin
    makes; partner_admin and client_admin are already fixed to one partner).
    """
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    config_data = _load_clients_config()
    partners = config_data.get("partners", {})
    partners_list = [
        {
            "partner_id": partner_id,
            "name": info.get("name", partner_id),
            "active": info.get("active", True),
        }
        for partner_id, info in partners.items()
    ]
    partners_list.sort(key=lambda x: x["name"])
    return partners_list


class AdminCreatePartnerRequest(BaseModel):
    partner_id: str
    name: str
    contact: str = ""
    notes: str = ""
    allowed_utilities: List[str] = []
    all_utilities: bool = False


class AdminUpdatePartnerRequest(BaseModel):
    name: str
    contact: str = ""
    notes: str = ""
    active: bool = True
    allowed_utilities: List[str] = []
    all_utilities: bool = False


@app.get("/api/admin/partners")
async def list_partners_admin(client: ClientConfig = Depends(get_current_client_optional)):
    """List partners with basic details (superadmin only) — the "Existing
    partners" list for Manage Partners. Deliberately omits credentials;
    issuing/rotating those is still Python-only (PartnerManager.issue_credential),
    not exposed here."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    partners = partner_manager.list_partners()
    return [
        {
            "partner_id": p["partner_id"],
            "name": p["name"],
            "active": p["active"],
            "credential_count": len(p["credentials"]),
        }
        for p in sorted(partners, key=lambda x: x["name"])
    ]


@app.get("/api/admin/partners/{partner_id}")
async def get_partner_admin(partner_id: str, client: ClientConfig = Depends(get_current_client_optional)):
    """Look up one partner's details (superadmin only)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    partner = partner_manager.get_partner(partner_id)
    if not partner:
        raise HTTPException(status_code=404, detail="Partner not found")

    return {
        "partner_id": partner.partner_id,
        "name": partner.name,
        "contact": partner.contact,
        "notes": partner.notes,
        "active": partner.active,
        "all_utilities": partner.all_utilities,
        "allowed_utilities": partner.allowed_utilities,
        "credential_count": len(partner.credentials),
    }


@app.post("/api/admin/partners")
async def create_partner_admin(
        body: AdminCreatePartnerRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Onboard a new partner (superadmin only). Previously this had no API at
    all — PartnerManager.create_partner() could only be called from a Python
    shell. Deliberately doesn't issue a /v1/ credential here: that's a
    separate, consequential decision (sandbox vs. production, rate limit,
    solutions profile) that still goes through PartnerManager.issue_credential
    directly — see its SANDBOX_CONFIRMATION_PROMPT gate.

    Requires an explicit utility ceiling (all_utilities, or a non-empty
    allowed_utilities) — there's no more implicit "neither" default at the
    partner level (see client_manager.resolve_utility_entitlement). Checked
    here as a normal 400 for the expected case; create_partner() checks it
    again independently so this can't be bypassed by a caller that skips
    this route.
    """
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    partner_id = body.partner_id.strip()
    if not partner_id or not re.match(r'^[A-Za-z0-9_-]+$', partner_id):
        raise HTTPException(status_code=400, detail="partner_id must be non-empty and contain only letters, digits, underscores, or hyphens.")

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required.")

    if not body.all_utilities and not body.allowed_utilities:
        raise HTTPException(status_code=400, detail="allowed_utilities must include at least one utility, or all_utilities must be true.")

    try:
        partner = partner_manager.create_partner(
            partner_id=partner_id,
            name=name,
            contact=body.contact.strip(),
            notes=body.notes.strip(),
            all_utilities=body.all_utilities,
            allowed_utilities=body.allowed_utilities,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return {
        "partner_id": partner.partner_id,
        "name": partner.name,
        "contact": partner.contact,
        "notes": partner.notes,
        "active": partner.active,
        "all_utilities": partner.all_utilities,
        "allowed_utilities": partner.allowed_utilities,
    }


@app.put("/api/admin/partners/{partner_id}")
async def update_partner_admin(
        partner_id: str,
        body: AdminUpdatePartnerRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update a partner's name/contact/notes/utility ceiling, or reactivate
    one (active=true) (superadmin only). Deactivating goes through DELETE on
    this same path.

    Requires an explicit utility ceiling on every call, same reasoning as
    create_partner_admin — checked here as a 400 (not the 404 that a
    not-found ValueError from update_partner() would otherwise map to)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required.")

    if not body.all_utilities and not body.allowed_utilities:
        raise HTTPException(status_code=400, detail="allowed_utilities must include at least one utility, or all_utilities must be true.")

    try:
        partner = partner_manager.update_partner(
            partner_id=partner_id,
            name=name,
            contact=body.contact.strip(),
            notes=body.notes.strip(),
            active=body.active,
            all_utilities=body.all_utilities,
            allowed_utilities=body.allowed_utilities,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return {
        "partner_id": partner.partner_id,
        "name": partner.name,
        "contact": partner.contact,
        "notes": partner.notes,
        "active": partner.active,
        "all_utilities": partner.all_utilities,
        "allowed_utilities": partner.allowed_utilities,
    }


@app.delete("/api/admin/partners/{partner_id}")
async def deactivate_partner_admin(partner_id: str, client: ClientConfig = Depends(get_current_client_optional)):
    """
    Deactivate a partner (superadmin only) — soft delete, same pattern as
    client/user deactivation: the record, its clients, and its credentials
    all stay; only active flips to False. PartnerManager.authenticate()
    already checks the partner's active flag on every /v1/* request, so this
    blocks all of that partner's credentials immediately, without touching
    them individually.
    """
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    partner = partner_manager.get_partner(partner_id)
    if not partner:
        raise HTTPException(status_code=404, detail="Partner not found")

    partner_manager.update_partner(
        partner_id=partner_id,
        name=partner.name,
        contact=partner.contact,
        notes=partner.notes,
        active=False,
        all_utilities=partner.all_utilities,
        allowed_utilities=partner.allowed_utilities,
    )
    return {"message": f"Deactivated {partner_id}"}


@app.post("/api/admin/sync-solution-questions")
async def sync_solution_questions(
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Copy default solution-questions.json to every client that doesn't have one (superadmin only)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin only")

    source = Path(DATA_DIR) / "clients" / "default" / "solution-questions.json"
    if not source.exists():
        raise HTTPException(status_code=404, detail="Default solution-questions.json not found")

    source_text = source.read_text()

    clients_dir = Path(DATA_DIR) / "clients"
    results = []
    for client_dir in sorted(clients_dir.iterdir()):
        if not client_dir.is_dir() or client_dir.name == "default":
            continue
        dest = client_dir / "solution-questions.json"
        existed = dest.exists()
        dest.write_text(source_text)
        results.append({"client": client_dir.name, "action": "updated" if existed else "created"})

    return {"synced": len(results), "clients": results}


class CreateOneTimeSecretRequest(BaseModel):
    value: str
    label: str = ""
    ttl_hours: float = 24.0


@app.post("/api/admin/one-time-secrets")
async def create_one_time_secret(
        body: CreateOneTimeSecretRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Create a one-time-view link for handing someone a secret (a partner's
    /v1/ bearer token, most likely) without it sitting permanently in an
    email or Slack thread (superadmin only — same tier that can issue
    partner credentials in the first place). See one_time_secret.py for how
    the link behaves: single view, then gone, independent of ttl_hours.
    """
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")

    value = body.value.strip()
    if not value:
        raise HTTPException(status_code=400, detail="value is required.")
    if not (0 < body.ttl_hours <= 24 * 30):
        raise HTTPException(status_code=400, detail="ttl_hours must be greater than 0 and at most 720 (30 days).")

    token = one_time_secret.create_secret(
        value, label=body.label.strip(), ttl_seconds=int(body.ttl_hours * 3600)
    )
    return {"token": token, "url": f"{FRONTEND_BASE}/secret/{token}"}


@app.get("/api/secrets/{token}")
async def peek_one_time_secret(token: str):
    """Label/expiry without consuming — lets the viewer page show a "click
    to reveal" confirmation before the secret is actually burned, so an
    email or chat link-preview bot prefetching this URL (always a GET) can't
    destroy it before the real recipient opens the link. The real reveal is
    the POST below."""
    meta = one_time_secret.peek_meta(token)
    if not meta:
        raise HTTPException(status_code=404, detail="This link has already been used or has expired.")
    return meta


@app.post("/api/secrets/{token}/reveal")
async def reveal_one_time_secret(token: str):
    """Consume the secret and return it. Only the first call for a given
    token ever gets a value — everyone after that, including a page reload,
    gets the same 404 as an expired link."""
    value = one_time_secret.consume_secret(token)
    if value is None:
        raise HTTPException(status_code=404, detail="This link has already been used or has expired.")
    return {"value": value}


@app.get("/secret/{token}")
async def serve_one_time_secret_page(token: str):
    """Public viewer page for a one-time-secret link — no auth, the
    recipient has no account here. Token validity is checked by the page's
    own JS calling the two routes above, not here."""
    return FileResponse(frontend_path / "secret.html")


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "engine_loaded": savings_engine is not None}


# Formula Builder API Endpoints

@app.post("/api/test-formula")
async def test_formula_endpoint(
        request: FormulaTestRequest,
        client: ClientConfig = Depends(get_current_client)
):
    """Test a formula with provided or default variables (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        formula = request.formula
        test_variables = request.variables

        if not formula:
            raise HTTPException(status_code=400, detail="Formula is required")

        result = formula_builder.test_formula(formula, test_variables)

        return {
            "success": True,
            "result": result
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }


@app.get("/api/formula-info")
async def get_formula_info(client: ClientConfig = Depends(get_current_client)):
    """Get information about available formula variables and functions (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    return {
        "variables": formula_builder.get_variable_descriptions(),
        "functions": formula_builder.get_function_descriptions(),
        "operators": ["+", "-", "*", "/", "**", "%", "//"],
        "comparisons": ["==", "!=", "<", "<=", ">", ">="],
        "boolean": ["and", "or", "not"],
        "examples": [
            "capex * 0.20",
            "min(capex * 0.30, 50000)",
            "annual_savings / capex",
            "capacity * 500 if capacity > 100 else capacity * 600",
            "sqrt(peak_kw) * 1000",
            "max(sheddable_kw * 200, 5000)",
        ]
    }


# ============================================
# QUOTES ENDPOINTS - For managing quotes created from match.html
# These all work with quotes.json
# ============================================

@app.get("/api/quotes")
async def get_quotes(
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Get quotes for a client — scoped by tier, same split as
    /api/energy-matching-data: client_admin/superadmin see every quote
    saved for the client, everyone else sees only their own. Previously had
    no tier check at all, so a plain "user" got every other user's saved
    quotes for the client, installer contacts included (QuoteStatusUpdate.
    installers_contacted) — the one thing the partner-facing API treats as
    never exposed in either direction."""
    try:
        # Determine which client's quotes to load
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only access quotes for your own client: {client.client_scope}"
                )

        # Load quotes from quotes.json
        quotes_data = data_store.load_quotes(target_client_id)

        if client.tier in ("client_admin", "superadmin"):
            return quotes_data

        # End users (and any other tier) see only quotes they personally saved.
        own_quotes = [
            q for q in quotes_data.get("quote_requests", [])
            if q.get("user_id") == client.user_id
        ]
        return {**quotes_data, "quote_requests": own_quotes}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load quotes: {str(e)}")


@app.post("/api/save-quote")  # Consider renaming from save-quote-request for clarity
async def save_quote(
        quote_request: QuoteRequest,  # Could rename this model to just "Quote"
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Save a new quote to quotes.json"""
    try:
        if not quote_request.facility.company:
            raise HTTPException(status_code=400, detail="Company name is required")

        if not quote_request.solutions:
            raise HTTPException(status_code=400, detail="At least one solution must be selected")

        # Verify utility access
        verify_utility_access(client, quote_request.facility.utility)

        # Determine which client's quotes to save to
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only save quotes for your own client: {client.client_scope}"
                )

        segment = resolve_segment(quote_request.facility.utility, quote_request.facility.rate_class)

        quote_data = {
            "timestamp": datetime.now().isoformat(),
            "user_id": client.user_id,
            "segment": segment,
            "facility": quote_request.facility.dict(),
            "solutions": quote_request.solutions,
            "baseline_bill": quote_request.baseline_bill,
            "solution_details": [solution.dict() for solution in quote_request.solution_details],
            "customer_email": quote_request.customer_email,
            "answers": quote_request.answers
        }

        # Load existing quotes from quotes.json
        existing_data = data_store.load_quotes(target_client_id)

        # Ensure the quote_requests key exists (keeping this key for backward compatibility)
        if "quote_requests" not in existing_data:
            existing_data["quote_requests"] = []

        existing_data["quote_requests"].append(quote_data)

        # Save back to quotes.json
        data_store.save_quotes(target_client_id, existing_data)

        send_new_quote_notification_email(quote_data, segment)

        print(f"Quote saved for {quote_request.facility.company} by user {client.user_id} to client {target_client_id}")

        return {
            "message": "Quote saved successfully",
            "client_id": target_client_id,
            "user_id": client.user_id,
            "company": quote_request.facility.company,
            "solutions_count": len(quote_request.solutions),
            "timestamp": quote_data["timestamp"]
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"Quote save error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to save quote: {str(e)}")


@app.put("/api/quotes")
async def update_all_quotes(
        quotes_data: dict,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Replace all quotes data (used by frontend for bulk updates).

    client_admin/superadmin replace the whole file, as before. Everyone
    else's GET /api/quotes only ever returns their own quotes (see that
    endpoint), so quote-viewer.html's save-after-edit round-trip only ever
    carries their own records here too — but the body is caller-supplied,
    so this still can't trust it blindly: other users' quotes are preserved
    untouched, and every incoming quote has its user_id forced to the
    caller's own, so a non-admin can't inject or reassign a quote into (or
    out of) someone else's ownership by editing the request body."""
    try:
        # Determine which client's quotes to save
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only update quotes for your own client: {client.client_scope}"
                )

        if client.tier in ("client_admin", "superadmin"):
            data_store.save_quotes(target_client_id, quotes_data)
        else:
            existing = data_store.load_quotes(target_client_id)
            others_quotes = [
                q for q in existing.get("quote_requests", [])
                if q.get("user_id") != client.user_id
            ]
            own_quotes = []
            for q in quotes_data.get("quote_requests", []):
                q["user_id"] = client.user_id
                own_quotes.append(q)
            quotes_data = {**existing, **quotes_data, "quote_requests": others_quotes + own_quotes}
            data_store.save_quotes(target_client_id, quotes_data)

        return {
            "message": "Quotes updated successfully",
            "client_id": target_client_id,
            "total_quotes": len(quotes_data.get("quote_requests", []))
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save quotes: {str(e)}")


@app.put("/api/quotes/{quote_index}")
async def update_single_quote(
        quote_index: int = FastAPIPath(..., ge=0),
        update_data: QuoteUpdateRequest = None,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update a specific quote (primarily for status updates when vendor is contacted)"""
    try:
        # Determine which client's quotes to update
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only update quotes for your own client: {client.client_scope}"
                )

        # Load from quotes.json (NOT quote-requests.json)
        data = data_store.load_quotes(target_client_id)  # ← FIXED
        quotes = data.get("quote_requests", [])

        if quote_index >= len(quotes):
            raise HTTPException(status_code=404, detail="Quote index not found")

        quote = quotes[quote_index]

        # Non-admins can only touch their own quote — 404, not 403, so a
        # valid index belonging to someone else isn't distinguishable from
        # a missing one.
        if client.tier not in ("superadmin", "client_admin") and quote.get("user_id") != client.user_id:
            raise HTTPException(status_code=404, detail="Quote index not found")

        # Update vendor request status if provided
        if update_data and update_data.status:
            if "status" not in quote:
                quote["status"] = {}

            quote["status"]["requested"] = update_data.status.requested
            quote["status"]["requested_date"] = update_data.status.requested_date
            quote["status"]["installers_contacted"] = update_data.status.installers_contacted

        # Save back to quotes.json
        data_store.save_quotes(target_client_id, data)  # ← FIXED

        return {
            "message": "Quote updated successfully",
            "client_id": target_client_id,
            "quote_index": quote_index
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update quote: {str(e)}")


@app.patch("/api/quotes/{quote_index}/status")
async def update_quote_vendor_status(
        quote_index: int = FastAPIPath(..., ge=0),
        status_update: QuoteStatusUpdate = None,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update vendor request status for a specific quote"""
    try:
        # Determine which client's quotes to update
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only update quotes for your own client: {client.client_scope}"
                )

        # Load from quotes.json
        data = data_store.load_quotes(target_client_id)  # ← FIXED
        quotes = data.get("quote_requests", [])

        if quote_index >= len(quotes):
            raise HTTPException(status_code=404, detail="Quote index not found")

        quote = quotes[quote_index]

        # Non-admins can only touch their own quote — 404, not 403, same
        # reasoning as update_single_quote above.
        if client.tier not in ("superadmin", "client_admin") and quote.get("user_id") != client.user_id:
            raise HTTPException(status_code=404, detail="Quote index not found")

        if "status" not in quote:
            quote["status"] = {}

        # Update vendor request tracking
        quote["status"]["requested"] = status_update.requested
        quote["status"]["requested_date"] = status_update.requested_date
        quote["status"]["installers_contacted"] = status_update.installers_contacted

        # Save back to quotes.json
        data_store.save_quotes(target_client_id, data)  # ← FIXED

        return {
            "message": "Quote vendor status updated successfully",
            "client_id": target_client_id,
            "quote_index": quote_index,
            "status": quote["status"]
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update quote status: {str(e)}")


@app.delete("/api/quotes/{quote_index}")
async def delete_quote(
        quote_index: int,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Delete a specific quote"""
    try:
        # Determine which client's quotes to modify
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only delete quotes for your own client: {client.client_scope}"
                )

        # Load from quotes.json
        quotes_data = data_store.load_quotes(target_client_id)

        if quote_index < 0 or quote_index >= len(quotes_data.get("quote_requests", [])):
            raise HTTPException(status_code=404, detail="Quote not found")

        # Non-admins can only delete their own quote — 404, not 403, same
        # reasoning as update_single_quote above.
        target_quote = quotes_data["quote_requests"][quote_index]
        if client.tier not in ("superadmin", "client_admin") and target_quote.get("user_id") != client.user_id:
            raise HTTPException(status_code=404, detail="Quote not found")

        deleted_quote = quotes_data["quote_requests"].pop(quote_index)

        # Save back to quotes.json
        data_store.save_quotes(target_client_id, quotes_data)

        return {
            "message": "Quote deleted successfully",
            "client_id": target_client_id,
            "deleted_quote": deleted_quote.get("facility", {}).get("company", "Unknown")
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete quote: {str(e)}")


# ============================================
# LEGACY/FUTURE ENDPOINTS
# ============================================

@app.post("/api/request-quote")
async def send_quote_to_vendors_email(
        quote_request: QuoteRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Send quote request email to vendors (legacy endpoint - not currently used)"""
    try:
        if not quote_request.facility.company:
            raise HTTPException(status_code=400, detail="Company name is required")

        if not quote_request.solutions:
            raise HTTPException(status_code=400, detail="At least one solution must be selected")

        # Verify utility access
        verify_utility_access(client, quote_request.facility.utility)

        send_quote_request_email(quote_request)

        return {
            "message": "Quote request emailed to vendors successfully",
            "company": quote_request.facility.company,
            "solutions_count": len(quote_request.solutions),
            "timestamp": datetime.now().isoformat()
        }

    except Exception as e:
        print(f"Quote request error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to process quote request: {str(e)}")

# Removed legacy endpoint for @app.post("/api/save-quote-request")
# Add endpoint to get cliamte data by utility
@app.get("/api/climate-data")
async def get_climate_data(client: ClientConfig = Depends(get_current_client_optional)):
    """Get climate data for utilities"""
    try:
        climate_data_path = Path(DATA_DIR) / "shared" / "utilities.json"
        if not climate_data_path.exists():
            raise HTTPException(status_code=404, detail="Climate data file not found")

        climate_data = json.loads(climate_data_path.read_text())
        return climate_data

    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Climate data file not found")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load climate data: {str(e)}")


@app.get("/api/fuel-rate-check")
async def fuel_rate_check(
        utility: str,
        fuel_type: str,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Check whether a fuel rate is configured for the given utility's state."""
    try:
        climate_path = Path(DATA_DIR) / "shared" / "utilities.json"
        rates_path = Path(DATA_DIR) / "shared" / "state_rates.json"
        climate = json.loads(climate_path.read_text())
        rates = json.loads(rates_path.read_text())

        utilities = climate.get("utilities", {})
        if utility not in utilities:
            return {"available": False, "reason": f"Utility '{utility}' not found in climate data"}

        state = utilities[utility]["state"]

        rate_key_map = {
            "natural_gas": "gas_rates",
            "propane": "propane_rates",
            "fuel_oil": "fuel_oil_rates"
        }
        rate_key = rate_key_map.get(fuel_type)
        if not rate_key:
            return {"available": False, "reason": f"Unknown fuel type: {fuel_type}"}

        if state not in rates.get(rate_key, {}):
            fuel_label = {"natural_gas": "Natural Gas", "propane": "Propane", "fuel_oil": "Fuel Oil"}.get(fuel_type, fuel_type)
            return {"available": False, "state": state, "reason": f"{fuel_label} rate not yet configured for {state}"}

        return {"available": True, "state": state, "rate": rates[rate_key][state]}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Fuel rate check failed: {str(e)}")


# Tariff Endpoints (SHARED with utility filtering)

@app.get("/api/tariff-library")
async def get_tariff_library(client: ClientConfig = Depends(get_current_client_optional)):
    """Load and return tariff library content, filtered by client's allowed utilities"""
    try:
        raw_data = data_store.load_tariff_library()

        # Filter rate classes by allowed utilities
        filtered_rate_classes = [
            rc for rc in raw_data.get("rate_classes", [])
            if client.is_utility_allowed(rc.get("utility", ""))
        ]

        # Non-superadmins get rate-class names and the handful of flags the
        # live UI actually reads (segment, non_demand_rate_class, low-income
        # eligibility/tiers) - never the underlying $/kWh and $/kW pricing
        # components, voltage, effective_date, notes, or rate_transitions.
        if client.tier != "superadmin":
            filtered_rate_classes = [
                {
                    "utility": rc.get("utility"),
                    "rate_class": rc.get("rate_class"),
                    "segment": rc.get("segment"),
                    "non_demand_rate_class": rc.get("non_demand_rate_class"),
                    "li_eligible": rc.get("li_eligible"),
                    "customer_class": rc.get("customer_class"),
                    "li_discount_tiers": rc.get("li_discount_tiers"),
                }
                for rc in filtered_rate_classes
            ]

        return {
            "version": raw_data.get("version"),
            "notes": raw_data.get("notes"),
            "rate_classes": filtered_rate_classes
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load tariff library: {str(e)}")


@app.get("/api/utilities", response_model=List[UtilityRateClass])
async def get_utilities(client: ClientConfig = Depends(get_current_client_optional)):
    """Get utilities filtered by client access"""
    try:
        tariff_data_dict = data_store.load_tariff_library()

        utilities = {}
        for rate_class_data in tariff_data_dict.get("rate_classes", []):
            utility = rate_class_data.get("utility")
            rate_class = rate_class_data.get("rate_class")

            # Filter by client's allowed utilities
            if not client.is_utility_allowed(utility):
                continue

            if utility not in utilities:
                utilities[utility] = []
            utilities[utility].append(rate_class)

        utilities_json_path = Path(DATA_DIR) / "shared" / "utilities.json"
        utilities_json = json.loads(utilities_json_path.read_text()) if utilities_json_path.exists() else {}
        util_meta = utilities_json.get("utilities", {})

        return [
            UtilityRateClass(
                utility=utility,
                rate_classes=rate_classes,
                load_factor=util_meta.get(utility, {}).get("load_factor"),
            )
            for utility, rate_classes in utilities.items()
        ]

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to load utilities: {str(e)}")


@app.get("/api/tariffs", response_model=List[TariffInfo])
async def get_tariffs(client: ClientConfig = Depends(get_current_client_optional)):
    """Get all tariffs, filtered by client's allowed utilities"""
    if not tariff_lookup:
        raise HTTPException(status_code=500, detail="Engine not initialized")

    try:
        raw_data = data_store.load_tariff_library()
    except Exception:
        return []

    tariffs = []
    for rate_class_data in raw_data.get("rate_classes", []):
        utility = rate_class_data.get("utility", "")

        # Filter based on client's allowed utilities
        if not client.is_utility_allowed(utility):
            continue

        rate_class = rate_class_data.get("rate_class", "")

        # Filter based on client's residential/business access_scope — same
        # gap as /api/analyze had: this listing was utility-scoped only.
        if not client.is_segment_allowed(rate_class_data.get("segment")):
            continue

        # Backward compat: old data uses customer_class="low_income"; new data uses li_eligible=True
        li_eligible = rate_class_data.get("li_eligible")
        if li_eligible is None and rate_class_data.get("customer_class") == "low_income":
            li_eligible = True

        # Actual pricing (delivery components) and ancillary metadata
        # (voltage, effective_date, notes, rate_transitions) are superadmin
        # only - non-admin callers (including free users) only ever need
        # the names plus the few flags match.html/resi-match.html actually
        # read: segment, non_demand_rate_class, and low-income eligibility.
        if client.tier == "superadmin":
            delivery_data = rate_class_data.get("delivery", {})
            delivery = TariffDelivery(
                demand_components=[
                    TariffComponent(**comp) for comp in delivery_data.get("demand_components", [])
                ],
                energy_components=[
                    TariffComponent(**comp) for comp in delivery_data.get("energy_components", [])
                ],
                fixed_components=[
                    TariffComponent(**comp) for comp in delivery_data.get("fixed_components", [])
                ]
            )
            effective_date = rate_class_data.get("effective_date")
            voltage = rate_class_data.get("voltage")
            notes = rate_class_data.get("notes")
            rate_transitions = rate_class_data.get("rate_transitions")
        else:
            delivery = TariffDelivery()
            effective_date = None
            voltage = None
            notes = None
            rate_transitions = None

        tariffs.append(TariffInfo(
            utility=utility,
            rate_class=rate_class,
            effective_date=effective_date,
            voltage=voltage,
            segment=rate_class_data.get("segment"),
            li_eligible=li_eligible,
            non_demand_rate_class=rate_class_data.get("non_demand_rate_class") or False,
            notes=notes,
            delivery=delivery,
            li_discount_tiers=rate_class_data.get("li_discount_tiers"),
            rate_transitions=rate_transitions
        ))

    return tariffs


@app.get("/api/tariff-library-all")
async def get_all_tariff_library(
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Get lightweight list of all utilities and rate classes for CSV validation.
    Returns ONLY utility names and rate class names (no pricing data).
    Admin only - used by batch upload for validation.
    """
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    try:
        raw_data = data_store.load_tariff_library()

        # Extract only utility and rate_class (no pricing/tariff details)
        lightweight_data = []
        for item in raw_data.get("rate_classes", []):
            lightweight_data.append({
                "utility": item.get("utility"),
                "rate_class": item.get("rate_class")
            })

        return {
            "rate_classes": lightweight_data,
            "version": raw_data.get("version")
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load tariff library: {str(e)}")

@app.post("/api/tariffs", response_model=dict)
async def create_tariff(
        tariff_request: TariffRequest,
        client: ClientConfig = Depends(get_current_client)
):
    """Create a new tariff with the three-array delivery structure (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        # Verify client has access to this utility
        verify_utility_access(client, tariff_request.utility)

        raw_data = data_store.load_tariff_library()

        # Check if utility/rate_class combination already exists
        existing = next((rc for rc in raw_data["rate_classes"]
                         if rc.get("utility") == tariff_request.utility and
                         rc.get("rate_class") == tariff_request.rate_class), None)

        if existing:
            raise HTTPException(status_code=400, detail="Tariff already exists. Use PUT to update.")

        new_tariff = {
            "utility": tariff_request.utility,
            "rate_class": tariff_request.rate_class,
            "effective_date": tariff_request.effective_date,
            "voltage": tariff_request.voltage,
            "segment": tariff_request.segment,
            "li_eligible": tariff_request.li_eligible,
            "non_demand_rate_class": tariff_request.non_demand_rate_class or False,
            "notes": tariff_request.notes,
            "li_discount_tiers": tariff_request.li_discount_tiers,
            "rate_transitions": tariff_request.rate_transitions or [],
            "delivery": {
                "demand_components": [comp.dict() for comp in tariff_request.delivery.demand_components],
                "energy_components": [comp.dict() for comp in tariff_request.delivery.energy_components],
                "fixed_components": [comp.dict() for comp in tariff_request.delivery.fixed_components]
            }
        }

        raw_data["rate_classes"].append(new_tariff)
        data_store.save_tariff_library(raw_data)
        initialize_engine()

        return {"message": "Tariff created successfully", "utility": tariff_request.utility,
                "rate_class": tariff_request.rate_class}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create tariff: {str(e)}")


@app.put("/api/tariffs/{utility}/{rate_class}", response_model=dict)
async def update_tariff(
        utility: str,
        rate_class: str,
        tariff_update: TariffUpdateRequest,
        client: ClientConfig = Depends(get_current_client)
):
    """Update an existing tariff with the three-array delivery structure (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        # Verify client has access to this utility
        verify_utility_access(client, utility)

        raw_data = data_store.load_tariff_library()

        tariff_index = None
        for i, rc in enumerate(raw_data["rate_classes"]):
            if rc.get("utility") == utility and rc.get("rate_class") == rate_class:
                tariff_index = i
                break

        if tariff_index is None:
            raise HTTPException(status_code=404, detail="Tariff not found")

        existing_tariff = raw_data["rate_classes"][tariff_index]

        if tariff_update.effective_date is not None:
            existing_tariff["effective_date"] = tariff_update.effective_date
        if tariff_update.voltage is not None:
            existing_tariff["voltage"] = tariff_update.voltage
        if tariff_update.segment is not None:
            existing_tariff["segment"] = tariff_update.segment
        existing_tariff["li_eligible"] = tariff_update.li_eligible
        existing_tariff["non_demand_rate_class"] = tariff_update.non_demand_rate_class or False
        # Remove legacy customer_class field if present
        existing_tariff.pop("customer_class", None)
        if tariff_update.notes is not None:
            existing_tariff["notes"] = tariff_update.notes
        existing_tariff["li_discount_tiers"] = tariff_update.li_discount_tiers
        existing_tariff["rate_transitions"] = tariff_update.rate_transitions or []

        existing_tariff["delivery"] = {
            "demand_components": [comp.dict() for comp in tariff_update.delivery.demand_components],
            "energy_components": [comp.dict() for comp in tariff_update.delivery.energy_components],
            "fixed_components": [comp.dict() for comp in tariff_update.delivery.fixed_components]
        }

        data_store.save_tariff_library(raw_data)
        initialize_engine()

        return {"message": "Tariff updated successfully", "utility": utility, "rate_class": rate_class}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update tariff: {str(e)}")


@app.delete("/api/tariffs/{utility}/{rate_class}", response_model=dict)
async def delete_tariff(
        utility: str,
        rate_class: str,
        client: ClientConfig = Depends(get_current_client)
):
    """Delete a tariff (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        # Verify client has access to this utility
        verify_utility_access(client, utility)

        raw_data = data_store.load_tariff_library()

        original_count = len(raw_data["rate_classes"])
        raw_data["rate_classes"] = [
            rc for rc in raw_data["rate_classes"]
            if not (rc.get("utility") == utility and rc.get("rate_class") == rate_class)
        ]

        if len(raw_data["rate_classes"]) == original_count:
            raise HTTPException(status_code=404, detail="Tariff not found")

        data_store.save_tariff_library(raw_data)
        initialize_engine()

        return {"message": "Tariff deleted successfully", "utility": utility, "rate_class": rate_class}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete tariff: {str(e)}")


# Utilities Config Endpoints (superadmin only — manages utilities.json master registry)

@app.get("/api/state-codes")
async def get_state_codes(client: ClientConfig = Depends(get_current_client)):
    """Return sorted list of two-letter state codes present in state_rates.json. (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        path = Path(DATA_DIR) / "shared" / "state_rates.json"
        data = json.loads(path.read_text())
        codes = sorted(data.get("electric_rates_residential", {}).keys())
        return {"states": codes}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load state codes: {str(e)}")


@app.get("/api/utilities-config")
async def get_utilities_config(client: ClientConfig = Depends(get_current_client_optional)):
    """Return the full utilities.json registry (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_utilities_config()
        return data.get("utilities", {})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load utilities config: {str(e)}")


@app.get("/api/state-rates-config")
async def get_state_rates_config(client: ClientConfig = Depends(get_current_client_optional)):
    """Return full state_rates.json (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        path = Path(DATA_DIR) / "shared" / "state_rates.json"
        return json.loads(path.read_text())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load state rates: {str(e)}")


@app.post("/api/state-rates-config/reload")
async def reload_state_rates_config(client: ClientConfig = Depends(get_current_client_optional)):
    """Reload state_rates.json from disk into the formula engine's in-memory cache (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        reload_state_rates_data()
        return {"message": "State rates reloaded"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to reload state rates: {str(e)}")


@app.post("/api/utilities-config")
async def create_utility_config(
        body: UtilityConfigRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Create a new utility entry in utilities.json"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_utilities_config()
        utilities = data.get("utilities", {})
        if body.key in utilities:
            raise HTTPException(status_code=400, detail=f"Utility '{body.key}' already exists")
        utilities[body.key] = body.to_entry()
        data["utilities"] = utilities
        data_store.save_utilities_config(data)
        reload_climate_data()
        return {"message": "Utility created", "key": body.key}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create utility: {str(e)}")


@app.put("/api/utilities-config/{key:path}")
async def update_utility_config(
        key: str,
        body: UtilityConfigRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update an existing utility entry (supports key rename via body.key)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_utilities_config()
        utilities = data.get("utilities", {})
        if key not in utilities:
            raise HTTPException(status_code=404, detail=f"Utility '{key}' not found")
        if body.key != key:
            if body.key in utilities:
                raise HTTPException(status_code=400, detail=f"Utility key '{body.key}' already exists")
            del utilities[key]
        utilities[body.key] = body.to_entry()
        data["utilities"] = utilities
        data_store.save_utilities_config(data)
        reload_climate_data()
        return {"message": "Utility updated", "key": body.key}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update utility: {str(e)}")


@app.delete("/api/utilities-config/{key:path}")
async def delete_utility_config(
        key: str,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Delete a utility entry from utilities.json"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_utilities_config()
        utilities = data.get("utilities", {})
        if key not in utilities:
            raise HTTPException(status_code=404, detail=f"Utility '{key}' not found")

        # Block delete if rate classes exist for this utility
        tariff_data = data_store.load_tariff_library()
        rate_class_count = sum(
            1 for rc in tariff_data.get("rate_classes", [])
            if rc.get("utility") == key
        )
        if rate_class_count > 0:
            raise HTTPException(
                status_code=409,
                detail=f'"{key}" cannot be deleted — it has {rate_class_count} rate class(es) in the tariff library. '
                       f'Use Tariff Administration to delete all rate classes for this utility first.'
            )

        del utilities[key]
        data["utilities"] = utilities
        data_store.save_utilities_config(data)
        return {"message": "Utility deleted", "key": key}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete utility: {str(e)}")


# Incentive Endpoints (SHARED, consider making admin-only in production)

@app.get("/api/incentives", response_model=Dict[str, Any])
async def get_incentives(client: ClientConfig = Depends(get_current_client)):
    """Get all available incentive programs (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_incentives()
        return data.get("incentives", {})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load incentives: {str(e)}")


@app.post("/api/incentives", response_model=dict)
async def create_incentive(
        incentive_request: IncentiveRequest,
        client: ClientConfig = Depends(get_current_client)
):
    """Create a new incentive program (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_incentives()

        if incentive_request.name in data["incentives"]:
            raise HTTPException(status_code=400, detail="Incentive already exists")

        data["incentives"][incentive_request.name] = incentive_request.dict()
        data_store.save_incentives(data)

        return {"message": "Incentive created successfully", "name": incentive_request.name}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create incentive: {str(e)}")


@app.put("/api/incentives/{incentive_name:path}", response_model=dict)
async def update_incentive(
        incentive_name: str,
        incentive_request: IncentiveRequest,
        client: ClientConfig = Depends(get_current_client)
):
    """Update an existing incentive program (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_incentives()

        if incentive_name not in data["incentives"]:
            raise HTTPException(status_code=404, detail="Incentive not found")

        if incentive_request.name != incentive_name:
            if incentive_request.name in data["incentives"]:
                raise HTTPException(status_code=400, detail="An incentive with the new name already exists")
            del data["incentives"][incentive_name]

        data["incentives"][incentive_request.name] = incentive_request.dict()
        data_store.save_incentives(data)

        return {"message": "Incentive updated successfully", "name": incentive_request.name}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update incentive: {str(e)}")


@app.delete("/api/incentives/{incentive_name:path}", response_model=dict)
async def delete_incentive(
        incentive_name: str,
        client: ClientConfig = Depends(get_current_client)
):
    """Delete an incentive program (superadmin only)"""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        data = data_store.load_incentives()

        if incentive_name not in data["incentives"]:
            raise HTTPException(status_code=404, detail="Incentive not found")

        del data["incentives"][incentive_name]
        data_store.save_incentives(data)

        return {"message": "Incentive deleted successfully", "name": incentive_name}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete incentive: {str(e)}")


# Solution Endpoints (CLIENT-SPECIFIC)

@app.get("/api/solutions")
async def get_solutions(
        client_id: Optional[str] = None,
        partner_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Get client-specific solution configurations.

    Query Parameters:
    - client_id: (Super Admin only) Specify which client's solutions to load
    - partner_id: (Super Admin only) Specify which partner that client lives
      under — blank defaults to "sustaine", unchanged from before this
      parameter existed.

    Behavior:
    - Super Admin: Can specify partner_id/client_id to load any client's
      solutions under any partner; gets the full definition (capacity/capex/
      opex/savings formulas included).
    - Partner Admin / Client Admin: Always loads their own client_scope's
      solutions under their own partner_id (previously hardcoded to
      "sustaine" regardless — the same gap /api/questions had before its own
      fix), redacted down to just the name/solution_id — the formulas are
      Sustaine's own proprietary pricing logic and were never meant to be
      externally visible, the same reasoning already applied to tariff
      pricing data (see /api/tariff-library). Checked the one real caller at
      this tier (questions-admin.html's Next Steps quiz builder) before
      redacting: it loads this response but never reads anything from it
      beyond a console.log of the key count, so there's no feature that
      actually needs the formulas here, only the name list.
    - End User: No access
    """
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")

    # Determine which (partner, client) solutions to load
    if client.tier == "superadmin":
        target_partner_id = (partner_id or "sustaine").strip() or "sustaine"
        target_client_id = client_id or "default"
    else:
        # Client Admin / Partner Admin can only access their own partner/client
        target_partner_id = client.partner_id
        target_client_id = client.client_scope

        # If they try to specify a different client_id, deny
        if client_id and client_id != client.client_scope:
            raise HTTPException(
                status_code=403,
                detail=f"You can only access solutions for your own client: {client.client_scope}"
            )

    solutions_data = data_store.load_solutions_config(target_client_id, partner_id=target_partner_id)
    solutions = solutions_data.get("solutions", {})

    if client.tier == "superadmin":
        return solutions

    return {
        name: {"solution_id": sol.get("solution_id") or name}
        for name, sol in solutions.items()
    }


@app.put("/api/solutions")
async def update_solutions(
        solutions_data: Dict[str, Any],
        client_id: Optional[str] = None,
        partner_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Update client-specific solution configurations (superadmin only).

    Query Parameters:
    - client_id: Specify which client's solutions to update (defaults to "default")
    - partner_id: Specify which partner that client lives under (defaults to
      "sustaine", unchanged from before this parameter existed)

    Previously also allowed partner_admin/client_admin, scoped to their own
    client_scope — but the only caller of this endpoint, solutions-admin.html,
    already gates its whole page to superadmin, so that was a real gap
    between what the UI enforces and what the API actually allowed (a
    partner_admin/client_admin could write solution formulas directly via
    this endpoint even though the dedicated page would never let them in).
    Changing a solution's capex/opex/savings formula is a much
    higher-stakes action than reading solution names for display — unlike
    GET /api/solutions above, which stays open to client_admin because
    questions-admin.html's Next Steps quiz builder genuinely needs it.
    """
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    try:
        if "solutions" not in solutions_data:
            raise HTTPException(status_code=400, detail="Invalid format: 'solutions' key required")

        target_partner_id = (partner_id or "sustaine").strip() or "sustaine"
        target_client_id = client_id or "default"

        data_store.save_solutions_config(target_client_id, solutions_data, partner_id=target_partner_id)

        # The in-memory global only ever represents sustaine/default
        # specifically (see initialize_engine()) — guard on partner_id too,
        # not just client_id == "default", so saving some OTHER partner's
        # "default" client never overwrites it with the wrong catalog.
        if target_client_id == "default" and target_partner_id == "sustaine":
            global solution_config
            solution_config = SolutionConfig(solutions_data)

        return {
            "message": "Solutions updated successfully",
            "partner_id": target_partner_id,
            "client_id": target_client_id,
            "count": len(solutions_data["solutions"])
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update solutions: {str(e)}")


# Residential bill -> engine-input estimation.
#
# peak_kw is estimated from annual_kwh via ResidentialLoadFactor(utility), which
# reads a per-utility load_factor from utilities.json (default 0.25 if absent).
#
# IMPORTANT: do not "simplify" this to peak_kw=0. Demand-charge dollar savings
# (NCP/CP) are already correctly $0 for residential regardless of peak_kw, since
# they're derived from the tariff's actual kW-basis components (bucket_totals(),
# blended_kw_rate_year()), which are deliberately empty for residential rate
# classes today. But several solutions size/cost themselves directly off peak_kw
# independent of the tariff -- e.g. Storage's capacity is peak_kw * 3, and
# Efficiency - LEDs' capacity is peak_kw * 0.25, feeding straight into capex.
# peak_kw=0 would make those price out as literal $0 solutions, not "correctly
# zero" the way demand savings are.


@app.post("/api/estimate-residential-usage")
async def estimate_residential_usage(
        req: ResidentialUsageEstimateRequest,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """
    Estimate annual_kwh (if not already known, e.g. from a parsed bill photo) and
    peak_kw for a residential facility, for use as /api/analyze inputs. This is an
    intake-time estimate, not a bill calculation -- the real bill is priced
    precisely afterward by the engine via /api/analyze using whatever annual_kwh
    this produces.
    """
    try:
        annual_kwh = req.annual_kwh

        if annual_kwh is None:
            if req.monthly_bill is None:
                raise HTTPException(status_code=400, detail="Provide either monthly_bill or annual_kwh")

            tariff_data = data_store.load_tariff_library()
            rate_class_data = next(
                (rc for rc in tariff_data.get("rate_classes", [])
                 if rc.get("utility") == req.utility and rc.get("rate_class") == req.rate_class),
                None
            )
            if not rate_class_data:
                raise HTTPException(status_code=404, detail="Rate class not found")

            # Blended $/kWh: sum of kWh-basis delivery components (same "basis" field
            # bucket_totals() keys off of) plus any supply-side per-kWh pricing.
            # Approximation: assumes the per-kWh rate doesn't vary by season -- true for
            # the residential rate classes on file today. Good enough for an intake-time
            # estimate; the real bill gets priced precisely by the engine afterward.
            delivery = rate_class_data.get("delivery", {})
            kwh_rate_total = sum(
                c.get("rate", 0.0) for c in delivery.get("energy_components", [])
                if c.get("basis") == "kWh"
            )
            supply = rate_class_data.get("supply") or {}
            supply_energy = supply.get("energy") or {}
            if supply_energy.get("rate_per_kwh"):
                kwh_rate_total += supply_energy["rate_per_kwh"]
            kwh_rate_total += supply.get("ancillary_kwh", 0.0) or 0.0

            if kwh_rate_total <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="Rate class has no per-kWh pricing; cannot estimate usage from a bill amount"
                )

            fixed_monthly = sum(calculate_fixed_components(req.utility, req.rate_class).values())
            monthly_kwh = max(0.0, (req.monthly_bill - fixed_monthly) / kwh_rate_total)
            annual_kwh = monthly_kwh * 12

        lf = ResidentialLoadFactor(req.utility)
        peak_kw = annual_kwh / (8760 * lf)

        annual_gas_therms = None
        if req.monthly_heating_bill:
            facility_state = resolve_facility_state(req.utility)
            if facility_state:
                rate_key_map = {
                    "natural_gas": "gas_rates",
                    "propane": "propane_rates",
                    "fuel_oil": "fuel_oil_rates",
                }
                rate_key = rate_key_map.get(req.fuel_type or "natural_gas", "gas_rates")
                sr = load_state_rates(Path("../../data/shared/state_rates.json"))
                fuel_rate = sr.get(rate_key, {}).get(facility_state)
                if fuel_rate and fuel_rate > 0:
                    annual_gas_therms = round((req.monthly_heating_bill * 12) / fuel_rate, 1)

        return {
            "annual_kwh": round(annual_kwh),
            "peak_kw": round(peak_kw, 2),
            "assumed_load_factor": lf,
            "annual_gas_therms": annual_gas_therms,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to estimate residential usage: {str(e)}")


# Analysis Endpoints (CLIENT-SPECIFIC solutions + utility verification)

async def compute_analysis(
    facility: Facility,
    client_solution_config: SolutionConfig,
    cap_overrides: Optional[Dict[str, Dict[str, float]]] = None,
    li_discount_percent: Optional[float] = None,
    li_discount_applies_to: str = "total",
    solar_roof_kw: Optional[float] = None,
) -> Tuple[Dict[str, float], List["SolutionResult"]]:
    """
    Core engine computation shared by every caller that runs a facility
    against a solution set: prices the baseline bill, evaluates every
    solution, applies incentives, and ranks by payback. Extracted verbatim
    from /api/analyze (2026-10-23) so /v1/analyses can call the identical
    logic instead of duplicating it — callers own tenancy/input-mapping
    (which client's solutions_config, which fields their request model
    accepts) and their own exception handling; this function raises
    HTTPException/plain exceptions without catching them itself.
    """
    cap_overrides = cap_overrides or {}
    state_rates = load_state_rates(Path("../../data/shared/state_rates.json"))

    baseline = calculate_enhanced_baseline(facility)

    # Apply LI discount before bucket_totals so solution savings are
    # computed against the discounted baseline, not the undiscounted one.
    if li_discount_percent:
        baseline = savings_engine.apply_li_discount(
            facility, baseline, li_discount_percent, li_discount_applies_to or "total"
        )

    baseline_total = baseline.get('TOTAL', 0.0)

    buckets = savings_engine.bucket_totals(facility, baseline)
    total_kwh_rate = buckets["kwh_total"] / facility.annual_kwh if facility.annual_kwh > 0 else 0.0
    total_ncp_rate = buckets["kw_ncp_total"] / facility.peak_kw if facility.peak_kw > 0 else 0.0
    total_cp_rate = buckets["kw_cp_total"] / facility.peak_kw if facility.peak_kw > 0 else 0.0
    facility.total_kwh_rate = total_kwh_rate
    facility.total_ncp_rate = total_ncp_rate
    facility.total_cp_rate = total_cp_rate
    print(f"Calculated rates - kWh: ${total_kwh_rate:.4f}, NCP: ${total_ncp_rate:.2f}, CP: ${total_cp_rate:.2f}")

    # Compute fuel_kwh_per_unit from state_rates.json conversion_factors
    conv = state_rates.get("calculation_helpers", {}).get("conversion_factors", {})
    fuel_kwh_map = {
        "natural_gas": conv.get("therm_to_kwh_thermal", 29.307),
        "propane":     conv.get("propane_gallon_to_kwh", 26.78),
        "fuel_oil":    conv.get("fuel_oil_gallon_to_kwh", 40.59)
    }
    fuel_kwh_per_unit = fuel_kwh_map.get(facility.fuel_type, 29.307)

    # Add fuel bill to baseline if provided
    if facility.annual_gas_therms:
        rate_key_map = {
            "natural_gas": "gas_rates",
            "propane": "propane_rates",
            "fuel_oil": "fuel_oil_rates"
        }
        rate_key = rate_key_map.get(facility.fuel_type, "gas_rates")
        fuel_label = {"natural_gas": "Natural Gas", "propane": "Propane", "fuel_oil": "Fuel Oil"}.get(facility.fuel_type, facility.fuel_type)

        if facility.facility_state not in state_rates.get(rate_key, {}):
            raise HTTPException(
                status_code=400,
                detail=f"{fuel_label} rate not found for state: {facility.facility_state}. "
                       f"Cannot calculate fuel bill."
            )

        fuel_rate = state_rates[rate_key][facility.facility_state]
        gas_bill = facility.annual_gas_therms * fuel_rate
        baseline['Gas'] = gas_bill
        baseline_total += gas_bill
        baseline['TOTAL'] = baseline_total

    # Load shared incentives
    incentives_data = data_store.load_incentives().get("incentives", {})

    # Build alt rate class lookup: solution_name -> (alt_rate_class, kwh_rate, ncp_rate, cp_rate)
    # Tariff records with applies_to_solutions trigger rate class transitions for those solutions.
    alt_rate_class_lookup = {}
    raw_tariff_data = data_store.load_tariff_library()
    for rc_record in raw_tariff_data.get("rate_classes", []):
        if rc_record.get("utility") != facility.utility:
            continue
        rate_transitions = rc_record.get("rate_transitions") or []
        matching = [p for p in rate_transitions if p.get("from_rate_class") == facility.rate_class]
        if not matching:
            continue
        alt_rc = rc_record["rate_class"]
        orig_rc = facility.rate_class
        facility.rate_class = alt_rc
        try:
            alt_baseline_prices = savings_engine.price_yearly(facility)
            alt_buckets = savings_engine.bucket_totals(facility, alt_baseline_prices)
            alt_kwh_rate = alt_buckets["kwh_total"] / facility.annual_kwh if facility.annual_kwh > 0 else 0.0
            alt_ncp_rate = alt_buckets["kw_ncp_total"] / facility.peak_kw if facility.peak_kw > 0 else 0.0
            alt_cp_rate = alt_buckets["kw_cp_total"] / facility.peak_kw if facility.peak_kw > 0 else 0.0
        except Exception:
            alt_kwh_rate = alt_ncp_rate = alt_cp_rate = 0.0
        finally:
            facility.rate_class = orig_rc
        if alt_kwh_rate > 0:
            for pair in matching:
                sol_name = pair.get("solution")
                if sol_name:
                    alt_rate_class_lookup[sol_name] = (alt_rc, alt_kwh_rate, alt_ncp_rate, alt_cp_rate)

    # Derive non_demand_rate_class from tariff component structure (primary signal)
    # plus the manual admin flag (override / belt-and-suspenders).
    # A rate class with no kW-basis components IS non-demand regardless of the flag;
    # the flag can also force non-demand on a rate class that technically has a kW
    # component that is negligible or inapplicable.
    _tariff_rc_record = next(
        (rc for rc in raw_tariff_data.get("rate_classes", [])
         if rc.get("utility") == facility.utility and rc.get("rate_class") == facility.rate_class),
        None
    )
    _rc = _tariff_rc_record or {}
    _rc_has_demand = bool((_rc.get("delivery") or {}).get("demand_components", []))
    non_demand_rate_class = (not _rc_has_demand) or bool(_rc.get("non_demand_rate_class", False))

    # Geocode facility address once if any incentive has a local geocode restriction
    _has_geocode_incentives = any(v.get("geocode") for v in incentives_data.values())
    geocode_result = await _resolve_geocode(facility.address, needed=_has_geocode_incentives)

    # Evaluate all solutions with incentives
    solution_results = []
    solution_names = list(client_solution_config.data.get("solutions", {}).keys())

    for name in solution_names:

        try:
            # Check if solution is unavailable for this utility
            solution_def = client_solution_config.data.get("solutions", {}).get(name, {})
            unavailable_utilities = solution_def.get("unavailable_utilities", [])
            if facility.utility in unavailable_utilities:
                print(f"Skipping solution '{name}' - unavailable for utility '{facility.utility}'")
                continue

            # Check if solution is unavailable for this specific (utility, rate_class) pair.
            # A whole-utility exclusion above already covers every rate class under that
            # utility, present and future, with no per-rate-class bookkeeping needed; this
            # is only for surgical excludes within an otherwise-available utility.
            unavailable_rate_classes = solution_def.get("unavailable_rate_classes", [])
            if any(
                pair.get("utility") == facility.utility and pair.get("rate_class") == facility.rate_class
                for pair in unavailable_rate_classes
            ):
                print(f"Skipping solution '{name}' - unavailable for rate class '{facility.utility} / {facility.rate_class}'")
                continue

            alt_info = alt_rate_class_lookup.get(name)
            if alt_info:
                alt_rc, use_kwh_rate, use_ncp_rate, use_cp_rate = alt_info
                rate_class_note = f"Must ask {facility.utility} for their {alt_rc} rate."
            else:
                use_kwh_rate, use_ncp_rate, use_cp_rate = total_kwh_rate, total_ncp_rate, total_cp_rate
                rate_class_note = ""

            ev = client_solution_config.evaluate(
                name,
                annual_kwh=facility.annual_kwh,
                peak_kw=facility.peak_kw,
                annual_energy_bill=baseline_total,
                facility_state=facility.facility_state,
                annual_gas_therms=facility.annual_gas_therms,
                utility=facility.utility,
                rate_class=facility.rate_class,
                fuel_type=facility.fuel_type,
                fuel_kwh_per_unit=fuel_kwh_per_unit,
                total_kwh_rate=use_kwh_rate,
                total_ncp_rate=use_ncp_rate,
                total_cp_rate=use_cp_rate,
                solar_capacity_kw=solar_roof_kw,
                sheddable_kw=getattr(facility, 'sheddable_kw', 0) or 0,
                non_demand_rate_class=non_demand_rate_class,
                capacity_override_inputs=cap_overrides.get(name)
            )

            kwh_reduced = calculate_kwh_reduction(ev, facility)
            ncp_kw_reduced = calculate_ncp_reduction(ev, facility)
            cp_kw_reduced = calculate_cp_reduction(ev, facility)

            print(f"\n=== Solution: {name} ===")
            print(f"Capacity: {ev.capacity} {ev.capacity_unit}")
            print(f"kWh Reduced: {kwh_reduced:,.2f} kWh/year")
            print(f"NCP kW Reduced: {ncp_kw_reduced:.2f} kW")
            print(f"CP kW Reduced: {cp_kw_reduced:.2f} kW")
            print("=" * 50)

            if ev.not_applicable or (isinstance(ev.capex, float) and math.isnan(ev.capex)):
                base_savings = 0.0
                net_benefit = 0.0
                original_capex = 0.0
                kwh_sv = ncp_sv = cp_sv = 0.0
            else:
                original_capex = ev.capex
                kwh_sv, ncp_sv, cp_sv = bill_savings_detail(savings_engine, facility, baseline, ev)
                base_savings = kwh_sv + ncp_sv + cp_sv
                net_benefit = base_savings - ev.opex

            total_capex_reduction = 0.0
            total_annual_revenue = 0.0
            applicable_incentives = []
            incentive_details = []

            for incentive_name, incentive_data in incentives_data.items():
                incentive_eval = evaluate_incentive(incentive_data, name, ev, facility, geocode_result,
                                                    fuel_kwh_per_unit=fuel_kwh_per_unit, non_demand_rate_class=non_demand_rate_class)
                if incentive_eval.applicable and incentive_eval.eligibility_met:

                    if incentive_eval.geocode_caveat:
                        applicable_incentives.append(incentive_name)
                        incentive_details.append({
                            "name": incentive_name,
                            "type": "geocode_caveat",
                            "frequency": incentive_data.get("frequency"),
                            "value": 0,
                            "caveat": incentive_eval.geocode_caveat,
                        })

                    elif incentive_data.get("frequency") == "one_time_capex" and incentive_eval.capex_reduction > 0:
                        total_capex_reduction += incentive_eval.capex_reduction
                        applicable_incentives.append(incentive_name)
                        incentive_details.append({
                            "name": incentive_name,
                            "type": "capex_reduction",
                            "frequency": "one_time_capex",
                            "value": incentive_eval.capex_reduction
                        })

                    elif incentive_data.get("frequency") == "annual" and incentive_eval.annual_revenue > 0:
                        total_annual_revenue += incentive_eval.annual_revenue
                        applicable_incentives.append(incentive_name)
                        incentive_details.append({
                            "name": incentive_name,
                            "type": "annual_revenue",
                            "frequency": "annual",
                            "value": incentive_eval.annual_revenue
                        })

            adjusted_capex = max(0.0, original_capex - total_capex_reduction)
            total_annual_savings = base_savings + total_annual_revenue
            adjusted_net_benefit = total_annual_savings - ev.opex

            if adjusted_capex == 0 and adjusted_net_benefit > 0:
                final_irr = float('inf')
                final_payback = 0.0
            elif adjusted_capex == 0 and adjusted_net_benefit == 0:
                final_irr = None
                final_payback = math.inf
            elif adjusted_net_benefit <= 0:
                final_irr = None
                final_payback = math.inf
            else:
                final_payback = simple_payback(adjusted_capex, adjusted_net_benefit)
                adjusted_cfs = [-adjusted_capex] + [adjusted_net_benefit] * ev.lifetime_years
                final_irr = irr(adjusted_cfs)

            broker_margin_config = client_solution_config.data.get("solutions", {}).get(name, {}).get("broker_margin", {"kind": "none"})

            solution_results.append(SolutionResult(
                name=name,
                # Same fallback partner_api.py's /v1/coverage already uses for
                # its catalog (sol.get("solution_id") or name) — without it,
                # any solution missing an explicit solution_id (true of every
                # solution on every client as of 2026-10, since the field is
                # new and nothing backfills or admin-edits it yet) came back
                # as "" here while coverage reported it under its name,
                # making the two endpoints permanently disagree on id.
                solution_id=solution_def.get("solution_id") or name,
                capacity=format_financial_result(ev.capacity),
                capacity_unit=ev.capacity_unit,
                capex=format_financial_result(original_capex),
                original_capex=format_financial_result(original_capex),
                capex_reduction=format_financial_result(total_capex_reduction),
                adjusted_capex=format_financial_result(adjusted_capex),
                opex=format_financial_result(ev.opex),
                lifetime_years=ev.lifetime_years,
                kwh_reduction_pct=ev.kwh_reduction_pct,
                ncp_mode=ev.ncp_mode,
                ncp_value=ev.ncp_value,
                cp_mode=ev.cp_mode,
                cp_value=ev.cp_value,
                not_applicable=ev.not_applicable,
                annual_savings=format_financial_result(total_annual_savings),
                base_annual_savings=format_financial_result(base_savings),
                annual_revenue_from_incentives=format_financial_result(total_annual_revenue),
                net_benefit=format_financial_result(net_benefit),
                payback_years=format_payback(final_payback),
                irr_percent=format_irr(final_irr),
                applicable_incentives=applicable_incentives,
                incentive_details=incentive_details,
                total_incentive_value=format_financial_result(total_capex_reduction),
                broker_margin=broker_margin_config,
                kwh_reduced = kwh_reduced,
                ncp_kw_reduced = ncp_kw_reduced,
                cp_kw_reduced = cp_kw_reduced,
                renter_eligible = solution_def.get("renter_eligible", True),
                description = solution_def.get("description", ""),
                rate_class_note = rate_class_note,
                kwh_savings = format_financial_result(kwh_sv),
                ncp_savings = format_financial_result(ncp_sv),
                cp_savings = format_financial_result(cp_sv),
                capacity_override = solution_def.get("capacity_override")
            ))

        except Exception as e:
            print(f"Error evaluating solution {name}: {e}")
            continue

    solution_results.sort(key=lambda x: (x.payback_years if x.payback_years != math.inf else 9999))

    return baseline, solution_results


@app.post("/api/analyze", response_model=AnalysisResponse)
async def analyze_facility(
        facility_request: FacilityRequest,
        response: Response,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Run complete analysis for a facility including incentive evaluation and fixed components"""
    rate_limit_headers = check_internal_rate_limit(client)
    response.headers.update(rate_limit_headers)

    if not savings_engine:
        raise HTTPException(status_code=500, detail="Engine not initialized")

    try:
        # Verify client has access to this utility
        verify_utility_access(client, facility_request.utility)
        # ...and to this rate class's residential/business segment — the
        # access_scope split frontend pages only ever enforced client-side.
        verify_segment_access(client, resolve_segment(facility_request.utility, facility_request.rate_class))

        # Determine which client's solutions to load
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only analyze with your own client: {client.client_scope}"
                )

        # Load client-specific solutions configuration
        client_solutions_data = data_store.load_solutions_config(target_client_id)
        client_solution_config = SolutionConfig(client_solutions_data)

        cap_overrides: Dict[str, Dict[str, float]] = dict(facility_request.capacity_override_inputs or {})
        # Resolve solar_roof_kw: explicit field wins, legacy solar_capacity_kw as
        # fallback. `is not None`, not `or` — 0 is a real, explicit "zero roof
        # capacity" value here, not the same as "not provided" (an `or` chain
        # would silently collapse an explicit 0 into None, same bug as the one
        # fixed in partner_api.py's /v1/analyses path).
        solar_roof_kw = (
            facility_request.solar_roof_kw
            if facility_request.solar_roof_kw is not None
            else facility_request.solar_capacity_kw
        )

        monthly_data = [
            MonthlyLoad(
                month=date(date.today().year, m, 1),
                kwh=facility_request.annual_kwh / 12.0,
                peak_kw=facility_request.peak_kw
            )
            for m in range(1, 13)
        ]

        facility = Facility(
            id=f"{facility_request.company[:8]}-{facility_request.utility}-{facility_request.rate_class}",
            company=facility_request.company,
            address=facility_request.address or "",
            utility=facility_request.utility,
            rate_class=facility_request.rate_class,
            annual_kwh=facility_request.annual_kwh,
            peak_kw=facility_request.peak_kw,
            monthly=monthly_data,
            facility_state=resolve_facility_state(facility_request.utility),
            annual_gas_therms=facility_request.annual_gas_therms,
            fuel_type=facility_request.fuel_type,
            segment=resolve_segment(facility_request.utility, facility_request.rate_class),
            low_income=facility_request.low_income,
        )

        facility.sheddable_kw = facility_request.sheddable_kw

        baseline, solution_results = await compute_analysis(
            facility,
            client_solution_config,
            cap_overrides=cap_overrides,
            li_discount_percent=facility_request.li_discount_percent,
            li_discount_applies_to=facility_request.li_discount_applies_to,
            solar_roof_kw=solar_roof_kw,
        )

        return AnalysisResponse(
            facility=facility_request,
            baseline_bill=baseline,
            solutions=solution_results
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Analysis failed: {str(e)}")

@app.get("/api/baseline/{utility}/{rate_class}")
async def calculate_baseline(
        utility: str,
        rate_class: str,
        annual_kwh: int,
        peak_kw: float,
        response: Response,
        sheddable_kw: Optional[float] = 0.0,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Calculate baseline bill for given parameters INCLUDING FIXED COMPONENTS"""
    rate_limit_headers = check_internal_rate_limit(client)
    response.headers.update(rate_limit_headers)

    if not savings_engine:
        raise HTTPException(status_code=500, detail="Engine not initialized")

    try:
        # Verify client has access to this utility
        verify_utility_access(client, utility)
        verify_segment_access(client, resolve_segment(utility, rate_class))

        monthly_data = [
            MonthlyLoad(
                month=date(date.today().year, m, 1),
                kwh=annual_kwh / 12.0,
                peak_kw=peak_kw
            )
            for m in range(1, 13)
        ]

        facility = Facility(
            id="temp",
            company="temp",
            address="",
            utility=utility,
            rate_class=rate_class,
            annual_kwh=annual_kwh,
            peak_kw=peak_kw,
            monthly=monthly_data
        )

        facility.sheddable_kw = sheddable_kw

        baseline = calculate_enhanced_baseline(facility)
        return baseline

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Baseline calculation failed: {str(e)}")


# Questions Endpoints (CLIENT-SPECIFIC)

def _resolve_questions_client_id(client_id: Optional[str], client: ClientConfig, action_verb: str) -> Tuple[str, str]:
    """
    Resolve the (partner_id, client_id) a Next Steps questions request
    targets. Mirrors _resolve_client_scope_for_lookup's partner/client
    boundary, since partner_admin's authorization here is the same shape as
    everywhere else — scoped to their own partner_id, free to target ANY
    client under it, never pinned to one fixed client like client_admin is.

    Returns partner_id now (not just client_id) because
    data_store.load_solution_questions/save_solution_questions used to have
    no partner_id parameter at all and always read/wrote under "sustaine" —
    harmless only as long as every real caller happened to be a
    "sustaine"-nested client. partner_admin targeting their own,
    non-"sustaine"-nested client broke that assumption for real, not just
    in theory, so every caller now threads the correct partner_id through
    instead of leaving data_store to assume one.

    - superadmin: ("sustaine", client_id or "default") — matches
      /api/solutions's own sustaine-only reach for superadmin; widening
      that to arbitrary partners is a separate, larger change, not part of
      this fix.
    - partner_admin: (their own partner_id, client_id or their own
      partner's "default" client) — either way, the client_id must belong
      to their own partner_id. 404, never 403, on one that doesn't — same
      reasoning as _resolve_client_scope_for_lookup: a 403 would confirm
      whether that client_id exists at all under some other partner.
    - Everyone else (client_admin, and plain "user" — GET's own callers,
      since that route is deliberately open to any authenticated user for
      the live match.html/resi-results.html Next Steps feature, not just
      admin tiers): their own partner_id and fixed client_scope, as before
      — just their own partner_id now instead of an assumed "sustaine".
    """
    if client.tier == "superadmin":
        return "sustaine", (client_id or "default")

    if client.tier == "partner_admin":
        if not client.partner_id:
            raise HTTPException(status_code=403, detail="Your account has no partner scope.")
        target = client_id or "default"
        partner_clients = _load_clients_config().get("partners", {}).get(client.partner_id, {}).get("clients", {})
        if target not in partner_clients:
            raise HTTPException(status_code=404, detail=f"Client '{target}' not found under your partner.")
        return client.partner_id, target

    if client_id and client_id != client.client_scope:
        raise HTTPException(
            status_code=403,
            detail=f"You can only {action_verb} questions for your own client: {client.client_scope}"
        )
    return client.partner_id, client.client_scope


@app.get("/api/questions")
async def get_questions(
        client_id: Optional[str] = None,  # Add query parameter
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Get client-specific solution questions"""
    target_partner_id, target_client_id = _resolve_questions_client_id(client_id, client, "access")

    try:
        return data_store.load_solution_questions(target_client_id, partner_id=target_partner_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/questions")
async def save_questions(
        questions_data: dict,
        client_id: Optional[str] = None,  # Add query parameter
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Save client-specific questions data (admin only)"""
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    try:
        if not questions_data:
            raise HTTPException(status_code=400, detail="No data received")

        if not isinstance(questions_data, dict):
            raise HTTPException(status_code=400, detail="Invalid data format")

        target_partner_id, target_client_id = _resolve_questions_client_id(client_id, client, "save")

        data_store.save_solution_questions(target_client_id, questions_data, partner_id=target_partner_id)

        return {
            "success": True,
            "message": "Questions saved successfully",
            "client_id": target_client_id,
            "solution_count": len(questions_data),
            "timestamp": datetime.now().isoformat()
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save questions: {str(e)}")


@app.put("/api/questions/{solution_name}")
async def update_solution_questions(
        solution_name: str,
        solution_questions: List[dict],
        client_id: Optional[str] = None,  # Add query parameter
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Update questions for a specific solution (admin only)"""
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    try:
        target_partner_id, target_client_id = _resolve_questions_client_id(client_id, client, "update")

        data = data_store.load_solution_questions(target_client_id, partner_id=target_partner_id)
        data[solution_name] = solution_questions
        data_store.save_solution_questions(target_client_id, data, partner_id=target_partner_id)

        return {
            "success": True,
            "message": f"Questions updated for {solution_name}",
            "question_count": len(solution_questions)
        }

    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update questions: {str(e)}")


@app.delete("/api/questions/{solution_name}")
async def delete_solution_questions(
        solution_name: str,
        client_id: Optional[str] = None,  # Add query parameter
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Delete all questions for a specific solution (admin only)"""
    if client.tier not in ("superadmin", "partner_admin", "client_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    try:
        target_partner_id, target_client_id = _resolve_questions_client_id(client_id, client, "delete")

        data = data_store.load_solution_questions(target_client_id, partner_id=target_partner_id)

        if solution_name not in data:
            raise HTTPException(status_code=404, detail=f"Solution '{solution_name}' not found")

        del data[solution_name]
        data_store.save_solution_questions(target_client_id, data, partner_id=target_partner_id)

        return {
            "success": True,
            "message": f"All questions deleted for {solution_name}"
        }

    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete questions: {str(e)}")

# Analysis Data Endpoints (CLIENT-SPECIFIC)

@app.post("/api/save-analysis-data")
async def save_analysis_data(
        analysis_request: AnalysisDataRequest,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Save analysis data cumulatively using storage adapter"""
    try:
        # Validate the request
        if not analysis_request.facility.company:
            raise HTTPException(status_code=400, detail="Company name is required")

        if not analysis_request.analysis_records:
            raise HTTPException(status_code=400, detail="At least one analysis record required")

        # Determine which client's data to save to
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only save to your own client: {client.client_scope}"
                )

        # NEW: Use storage adapter instead of data_store
        total_records = storage.save_analysis_records(
            records=analysis_request.analysis_records,
            client_id=target_client_id
        )

        print(f"Analysis data saved for {analysis_request.facility.company} - "
              f"{len(analysis_request.analysis_records)} records added to {target_client_id}")

        return {
            "message": "Analysis data saved successfully",
            "client_id": target_client_id,
            "company": analysis_request.facility.company,
            "sort_code": analysis_request.sort_code,
            "records_added": len(analysis_request.analysis_records),
            "total_records": total_records,
            "timestamp": datetime.now().isoformat()
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"Analysis data save error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to save analysis data: {str(e)}")


@app.get("/api/energy-matching-data")
async def get_analysis_data(
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Get client-specific analysis data with user-level filtering"""
    try:
        # Determine which client's data to load
        if client.tier == "superadmin":
            target_client_id = client_id or "default"
        else:
            target_client_id = client.client_scope
            if client_id and client_id != client.client_scope:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only access data for your own client: {client.client_scope}"
                )

        # NEW: Use storage adapter to get all records
        all_records = storage.get_all_records(client_id=target_client_id)

        # Filter based on user tier
        if client.tier == "user":

            # End users see only their own analyses
            filtered_records = [
                record for record in all_records
                if record.get("user_id") == client.user_id
            ]
            return {
                "analysis_records": filtered_records,
                "total_records": len(filtered_records),
                "last_updated": datetime.now().isoformat()
            }

        elif client.tier in ["client_admin", "superadmin"]:
            # Client admins and superadmins see all data for the client
            return {
                "analysis_records": all_records,
                "total_records": len(all_records),
                "last_updated": datetime.now().isoformat()
            }

        else:
            # Fallback: treat as end user
            filtered_records = [
                record for record in all_records
                if record.get("user_id") == client.user_id
            ]
            return {
                "analysis_records": filtered_records,
                "total_records": len(filtered_records),
                "last_updated": datetime.now().isoformat()
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load analysis data: {str(e)}")


@app.post("/api/delete-analysis-records")
async def delete_analysis_records(
        delete_request: DeleteRecordsRequest,
        client_id: Optional[str] = None,
        client: ClientConfig = Depends(get_current_client_optional)
):
    """Delete specific analysis records by composite key with ownership verification"""
    try:
        # Determine effective client
        if client.tier == "superadmin":
            effective_client_id = client_id or client.client_scope
        else:
            effective_client_id = client.client_scope
            # Verify client_id matches if provided
            if client_id and client_id != client.client_scope:
                raise HTTPException(status_code=403, detail="Access denied")

        # Get all records for this client using storage adapter
        all_records = storage.get_all_records(client_id=effective_client_id)

        # Find records to delete and check permissions
        record_ids_to_delete = []
        unauthorized_count = 0

        for key in delete_request.record_keys:
            # Find the matching record
            for record in all_records:
                # Match by composite key: timestamp + solution_type + company_name
                if (record.get("analysis_timestamp") == key.get("analysis_timestamp") and
                        record.get("solution_type") == key.get("solution_type") and
                        record.get("company_name") == key.get("company_name")):

                    # Check if user has permission to delete it
                    if client.tier == "user":
                        # End users can only delete their own records
                        if record.get("user_id") == client.user_id:
                            record_ids_to_delete.append(record["id"])
                        else:
                            # User doesn't own this record - count as unauthorized
                            unauthorized_count += 1
                    else:
                        # Client admins and superadmins can delete any record
                        record_ids_to_delete.append(record["id"])

                    break  # Found the record, move to next key

        # Delete using storage adapter
        deleted_count = 0
        if record_ids_to_delete:
            deleted_count = storage.delete_records(
                record_ids=record_ids_to_delete,
                client_id=effective_client_id
            )

        # Get remaining count
        remaining_count = storage.get_record_count(client_id=effective_client_id)

        # Build response message
        message = f"Successfully deleted {deleted_count} record(s)"
        if unauthorized_count > 0:
            message += f". {unauthorized_count} record(s) skipped (not owned by user)"

        return {
            "deleted_count": deleted_count,
            "unauthorized_count": unauthorized_count,
            "remaining_records": remaining_count,
            "message": message
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete records: {str(e)}")



@app.post("/api/solar-potential")
async def get_solar_potential(
    request: Request,
    client: ClientConfig = Depends(get_current_client_optional)
):
    """Estimate rooftop solar capacity for a given address using Google Solar API."""
    body = await request.json()
    address = (body.get("address") or "").strip()
    if not address:
        raise HTTPException(status_code=400, detail="Address is required")

    api_key = os.environ.get("GOOGLE_SOLAR_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="Solar API not configured")

    try:
        # Step 1: geocode address → lat/lng
        geo_resp = httpx.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"address": address, "key": api_key},
            timeout=10.0
        )
        geo = geo_resp.json()
        if geo.get("status") != "OK" or not geo.get("results"):
            raise HTTPException(status_code=404, detail="Address not found")
        loc = geo["results"][0]["geometry"]["location"]

        # Step 2: fetch building solar insights
        solar_resp = httpx.get(
            "https://solar.googleapis.com/v1/buildingInsights:findClosest",
            params={
                "location.latitude": loc["lat"],
                "location.longitude": loc["lng"],
                "key": api_key
            },
            timeout=10.0
        )
        solar = solar_resp.json()
        if "error" in solar:
            raise HTTPException(status_code=404, detail="No solar data available for this address")

        potential = solar["solarPotential"]
        panel_w = potential["panelCapacityWatts"]
        max_panels = potential["maxArrayPanelsCount"]
        capacity_kw = round((panel_w * max_panels) / 1000, 1)

        # Best config = last entry (most panels)
        configs = potential.get("solarPanelConfigs", [])
        annual_kwh = round(configs[-1]["yearlyEnergyDcKwh"]) if configs else None

        return {
            "capacity_kw": capacity_kw,
            "annual_kwh_estimate": annual_kwh,
            "max_panels": max_panels,
            "panel_watts": panel_w,
            "usable_area_m2": round(potential.get("maxArrayAreaMeters2", 0)),
            "source": "google_solar"
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Solar API error: {str(e)}")


async def parse_bill_fields(content_blocks: list) -> dict:
    """
    Core bill-parsing logic: grounds utility_name/rate_class against the
    real catalog, calls the model, and computes usage_kwh from usage_months
    server-side (avoids LLM arithmetic errors). Shared by /api/parse-bill
    (internal) and /v1/bill-parse (partner, a much smaller reduction of
    this same dict) — callers own file validation and translate a raised
    exception into their own error shape.
    """
    # Load known utility names to guide model matching
    try:
        utilities_path = os.path.join(DATA_DIR, "shared", "utilities.json")
        with open(utilities_path) as f:
            utilities_data = json.load(f)
        known_utilities = list(utilities_data.get("utilities", {}).keys())
    except Exception:
        known_utilities = []

    utility_list_str = "\n".join(f'  - "{u}"' for u in known_utilities) if known_utilities else "  (none configured)"

    # Load known rate classes per utility, same grounding utility_name already
    # gets below — without this, the model free-generates whatever wording a
    # bill happens to print (e.g. "Rate Schedule G-1"), which essentially
    # never matches the exact strings match.html/resi-match.html's rate-class
    # dropdowns use, so the field looked like it "never resolved."
    try:
        rate_class_map: Dict[str, List[str]] = {}
        for rc in data_store.load_tariff_library().get("rate_classes", []):
            u, r = rc.get("utility"), rc.get("rate_class")
            if u and r:
                rate_class_map.setdefault(u, []).append(r)
    except Exception:
        rate_class_map = {}

    rate_class_list_str = "\n".join(
        f'  - "{u}": ' + ", ".join(f'"{r}"' for r in sorted(set(rcs)))
        for u, rcs in sorted(rate_class_map.items())
    ) if rate_class_map else "  (none configured)"

    prompt = f"""You are a utility bill parser. Analyze this bill and extract the following fields.

"usage_months": If a usage history table or chart is present, follow these steps exactly:
1. List every row as (Month Year, kWh) — treat each Month+Year pair as a distinct entry, e.g. Mar 2025 and Mar 2026 are different rows.
2. Sort the rows chronologically and keep only the most recent 12. If there are exactly 12, use all of them. If there are 13 or more, drop the oldest row(s) until exactly 12 remain.
3. Return those 12 rows as a JSON array of integers in chronological order, e.g. [2469, 2388, ...].
If only a single month's usage is shown, return that value as a one-element array and set "single_month" to true. Return null if no usage data is found.

"usage_kwh": Leave this null — it will be computed from usage_months on the server.

For usage data, use only actual metered kWh. Exclude streetlighting or unmetered sub-accounts if multiple accounts appear.

"utility_name": Match the utility on this bill to one of the following known utilities. Return the name exactly as written below, or null if none is a reasonable match:
{utility_list_str}

"rate_class": Match the rate class on this bill to one of that utility's known rate classes, listed below per utility. Return it exactly as written below, or null if none is a reasonable match (including if "utility_name" itself didn't match):
{rate_class_list_str}

Return ONLY a valid JSON object — no markdown, no backticks, no extra text — with these exact keys:
{{
  "utility_name": string or null,
  "service_address": string or null,
  "company_name": string or null,
  "peak_kw": string or null,
  "usage_kwh": null,
  "usage_months": array of integers or null,
  "single_month": boolean or null,
  "gas_therms": string or null,
  "rate_class": string or null,
  "notes": string or null
}}
For "peak_kw": extract the billed peak demand in kW if shown. If the bill shows no peak demand charge or demand measurement at all, return "0". Use null only if the bill is ambiguous about whether demand is metered.
In "notes", list which months were found and how many were kept. Flag any unclear or absent fields. Use null for missing or illegible fields."""

    response = anthropic_client.messages.create(
        model="claude-opus-4-5",
        max_tokens=1000,
        messages=[{
            "role": "user",
            "content": content_blocks + [{"type": "text", "text": prompt}]
        }]
    )
    raw = response.content[0].text
    parsed = json.loads(raw.strip().replace("```json", "").replace("```", ""))

    # Compute usage_kwh from usage_months (avoids LLM arithmetic errors)
    months = parsed.get("usage_months")
    if months and isinstance(months, list) and len(months) > 0:
        if parsed.get("single_month"):
            parsed["usage_kwh"] = f"{months[0]} (single month)"
        else:
            # Enforce 12-month cap — drop oldest if model returned too many
            if len(months) > 12:
                months = months[-12:]
            total = sum(int(m) for m in months)
            parsed["usage_kwh"] = str(total)
            # Append verified sum to notes
            n = parsed.get("notes") or ""
            parsed["notes"] = (n + f" Server-computed sum: {total:,} kWh from {len(months)} months.").strip()

    return parsed


@app.post("/api/parse-bill")
async def parse_bill(
    files: List[UploadFile] = File(...),
    client: ClientConfig = Depends(get_current_client_optional)
):
    ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    content_blocks = []
    for file in files:
        if file.content_type not in ALLOWED_TYPES:
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")
        image_bytes = await file.read()
        if len(image_bytes) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail=f"File too large (max 10MB): {file.filename}")
        b64 = base64.b64encode(image_bytes).decode()
        if file.content_type == "application/pdf":
            content_blocks.append({
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": b64}
            })
        else:
            content_blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": file.content_type, "data": b64}
            })

    try:
        return await parse_bill_fields(content_blocks)
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="Model returned unparseable response")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ---------------------------------------------------------------------------
# Utility Testing System
# ---------------------------------------------------------------------------

def _claude_create(anthropic_client, **kwargs):
    """Call Claude with one automatic retry on rate-limit (waits 70s)."""
    import time as _time
    try:
        return anthropic_client.messages.create(**kwargs)
    except Exception as e:
        if "rate_limit" in str(e).lower() or "429" in str(e):
            print("[claude] Rate limited — waiting 70s before retry")
            _time.sleep(70)
            return anthropic_client.messages.create(**kwargs)
        raise


def _slim_result(case_id: str, output: dict) -> dict:
    """Strip a full /api/analyze response down to the key metrics Claude needs."""
    if "error" in output:
        return {"case_id": case_id, "error": output["error"]}
    solutions = []
    all_incentives = set()
    for s in output.get("solutions", []):
        solutions.append({
            "name": s.get("name"),
            "annual_savings": s.get("annual_savings"),
            "payback_years": s.get("payback_years"),
            "kwh_reduction_pct": s.get("kwh_reduction_pct"),
            "ncp_reduction_pct": s.get("ncp_reduction_pct"),
            "cp_reduction_pct": s.get("cp_reduction_pct"),
        })
        for inc_name in s.get("applicable_incentives", []):
            all_incentives.add(inc_name)
    bill = output.get("baseline_bill") or {}
    total = bill.get("TOTAL") or 0.0
    gas   = bill.get("Gas")   or 0.0
    return {
        "case_id": case_id,
        "annual_bill": total - gas,   # electricity-only; gas skews $/kWh comparison
        "annual_bill_total": total,   # full bill including gas, kept for reference
        "solutions": solutions,
        "incentives_triggered": sorted(all_incentives),
    }


# Standard test profiles — fixed inputs representing the range of customer types
_TEST_PROFILES = [
    {"id": "R",    "label": "Residential",              "annual_kwh": 10000,   "peak_kw": 0,    "sheddable_kw": 0,   "annual_gas_therms": 600,   "segment": "residential", "low_income": False},
    {"id": "R-LI", "label": "Residential (Low Income)", "annual_kwh": 10000,   "peak_kw": 0,    "sheddable_kw": 0,   "annual_gas_therms": 600,   "segment": "residential", "low_income": True},
    {"id": "A",    "label": "Small Commercial",         "annual_kwh": 75000,   "peak_kw": 18,   "sheddable_kw": 4,   "annual_gas_therms": 800,   "segment": "business",    "low_income": False},
    {"id": "B",    "label": "Medium Commercial",        "annual_kwh": 350000,  "peak_kw": 85,   "sheddable_kw": 18,  "annual_gas_therms": 3500,  "segment": "business",    "low_income": False},
    {"id": "C",    "label": "Large Commercial",         "annual_kwh": 2100000, "peak_kw": 400,  "sheddable_kw": 80,  "annual_gas_therms": 12000, "segment": "business",    "low_income": False},
    {"id": "D",    "label": "Very Large Industrial",    "annual_kwh": 9200000, "peak_kw": 1500, "sheddable_kw": 300, "annual_gas_therms": 60000, "segment": "business",    "low_income": False},
]

def _slim_rate_class(rc: dict) -> dict:
    """Reduce a rate class dict to the fields Claude needs for test design."""
    _delivery = (rc.get("delivery") or {})
    demand_comps = _delivery.get("demand_components", [])
    all_comps = demand_comps + _delivery.get("energy_components", []) + _delivery.get("fixed_components", [])
    has_demand = bool(demand_comps)
    has_ncp = any(c.get("peak_method") in ("NCP", "") for c in demand_comps)
    has_cp  = any(c.get("peak_method") in ("CP", "5CP") for c in demand_comps)
    tiers = []
    for c in all_comps:
        if c.get("tiers"):
            for t in c["tiers"]:
                if t.get("limit_kwh"):
                    tiers.append(t["limit_kwh"])
    return {
        "utility": rc.get("utility"),
        "rate_class": rc.get("rate_class"),
        "notes": rc.get("notes", ""),
        "segment": rc.get("segment", ""),
        "has_demand_charges": has_demand,
        "has_ncp_demand": has_ncp,
        "has_cp_demand": has_cp,
        "energy_tier_thresholds_kwh": sorted(set(tiers)),
    }


def _slim_incentive(name: str, inc: dict) -> dict:
    """Reduce an incentive dict to the fields Claude needs for eligibility testing."""
    ec = inc.get("eligibility_criteria", {})
    return {
        "name": name,
        "notes": inc.get("notes", inc.get("description", "")),
        "eligibility_criteria": ec,
        "value_type": inc.get("value_type", ""),
    }


_TEST_PLAN_PROMPT = """You are helping test an energy savings analysis platform called Chargg.
Chargg prices a facility's electricity bill against a utility rate class, then estimates savings and payback for energy solutions (solar, storage, heat pumps, EV charging, peak demand management).

You will be given:
1. All rate classes for a utility, including their pricing structure and notes
2. All incentives that may apply to this utility
3. Six standard test profiles representing different customer sizes

Your task: design a set of test cases that together verify the rate classes and incentives are working correctly.

For each rate class, use the notes and structure to determine which profiles are appropriate (e.g. a residential rate should only use R and R-LI; a small commercial rate capped at 50 kW should not use profiles C or D).
Then add boundary-testing variations where the rate structure has specific thresholds (tier boundaries, demand charge thresholds, etc.) — create inputs just below and just above each threshold.

For each incentive, create:
- One case where ALL eligibility criteria are met (should trigger)
- One case per distinct eligibility criterion where only that criterion fails (should not trigger)
Tag each incentive test case with which incentive it is testing and whether it should trigger.

For each test case, write a plain-English expected behavior description covering:
- Approximate bill range or how it compares to a related case
- Whether demand charges should be present
- Which incentives should appear and which should not
- What each energy solution's savings should roughly look like (direction and rough magnitude)

Limit the total number of test cases to 30. Prioritize the most diagnostic cases — one baseline per rate class, boundary tests for threshold-heavy rates, and the key eligibility pass/fail cases for incentives. Skip redundant profile variations if they add little value.

Output ONLY a JSON array. Each element:
{
  "case_id": "unique string",
  "label": "short human-readable label",
  "rationale": "one sentence explaining what condition this tests",
  "rate_class": "exact rate class string",
  "profile_id": "R|R-LI|A|B|C|D|custom",
  "inputs": {
    "utility": "...", "rate_class": "...", "annual_kwh": int, "peak_kw": float,
    "sheddable_kw": float, "annual_gas_therms": float, "segment": "business|residential",
    "low_income": bool, "facility_state": "XX"
  },
  "expected": {
    "narrative": "plain English description of expected outputs",
    "incentives_expected": ["incentive name", ...],
    "incentives_not_expected": ["incentive name", ...]
  }
}

IMPORTANT: All string values must be on a single line — no literal newlines inside strings. Keep "narrative" to one or two sentences. Do not include explanatory text outside the JSON array."""

_REVIEW_PROMPT = """You are reviewing test results for an energy savings platform called Chargg.
For each test case you will see: what was expected, and what the system actually produced.

Review each case and return a structured report. Use these status values:
- "pass": results match expectations
- "warn": results are plausible but something looks slightly off or worth noting
- "fail": results clearly contradict expectations or contain an implausible value

For fails and warns, write a plain-English explanation of what's wrong and, where possible, suggest the likely cause (e.g. "demand rate may have been entered as $1.20 instead of $12.00").

For incentive checks: a false positive (incentive appears when it shouldn't) or false negative (incentive missing when it should appear) is always a fail.

For bill amounts: do NOT compute or assess $/kWh rates — those will be computed from authoritative EIA data and applied automatically after your response. Instead, assess whether the bill structure looks correct given the rate class: are demand charges present or absent as expected? Does the bill direction make sense relative to similar cases?

For solution savings: fail if kWh reduction % exceeds 100%, warn if any savings percentage is negative, or if payback is under 1 year or over 40 years. Fail if a solution's reduction pattern doesn't match its type (e.g. solar showing near-zero kWh reduction, or peak management showing high kWh reduction but no demand reduction).

Output ONLY a JSON array. Each element:
{
  "case_id": "matching input case_id",
  "status": "pass|warn|fail",
  "solution": "name of the solution or incentive implicated, e.g. 'Solar', 'Heat Pump', 'ITC', 'Baseline bill' — or null if not specific to one",
  "effective_rate_kwh": null,
  "state_avg_kwh": null,
  "summary": "one sentence",
  "detail": "fuller explanation for warns and fails, null for passes",
  "suggested_fix": "where to look and what to check, null for passes"
}

IMPORTANT: All string values must be on a single line — no literal newlines inside strings. Your response must begin immediately with `[` — no preamble, no explanation, no thinking. End with `]`. Nothing outside the JSON array. Return results in the SAME ORDER as the test_cases in the DATA — do not reorder."""


def _parse_kw_bounds(notes: str):
    """Extract (min_kw, max_kw) peak demand bounds from free-form rate class notes."""
    import re
    n = notes.lower()
    min_kw = max_kw = None

    # Range pattern: "100-500 kw", "100 - 500 kw", "100 to 500 kw"
    m = re.search(r'(\d[\d,]*)\s*(?:-|–|to)\s*(\d[\d,]*)\s*kw', n)
    if m:
        return float(m.group(1).replace(',', '')), float(m.group(2).replace(',', ''))

    # Upper bound only: "under/below/less than N kw"
    m = re.search(r'(?:under|below|less than|<)\s*(\d[\d,]*)\s*kw', n)
    if m:
        max_kw = float(m.group(1).replace(',', ''))

    # Lower bound only: "above/over/greater than N kw" or "N kw and above/or more"
    m = re.search(r'(?:above|over|greater than|>)\s*(\d[\d,]*)\s*kw', n)
    if m:
        min_kw = float(m.group(1).replace(',', ''))
    else:
        m = re.search(r'(\d[\d,]*)\s*kw\s*(?:and above|or more|minimum|and up)', n)
        if m:
            min_kw = float(m.group(1).replace(',', ''))

    return min_kw, max_kw


def _load_sector_rates() -> dict:
    """Return {residential: {ST: $/kWh}, commercial: ..., industrial: ...} from state_rates.json."""
    try:
        path = Path(DATA_DIR) / "shared" / "state_rates.json"
        data = json.loads(path.read_text())
        return {
            "residential": data.get("electric_rates_residential", {}),
            "commercial":  data.get("electric_rates_commercial", {}),
            "industrial":  data.get("electric_rates_industrial", {}),
        }
    except Exception as e:
        print(f"[review] Could not load sector rates: {e}")
        return {"residential": {}, "commercial": {}, "industrial": {}}


def _profile_to_sector(profile_id: str, segment: str, peak_kw: float) -> str:
    """Map a test profile to an EIA billing sector for rate lookup."""
    if profile_id in ("R", "R-LI") or segment == "residential":
        return "residential"
    if profile_id in ("C", "D") or (segment == "business" and peak_kw >= 200):
        return "industrial"
    return "commercial"


# ── Deterministic solution pattern checker ────────────────────────────────────

_EPSILON = 0.05   # tolerance in percentage points for hardcoded formula ratios

_SOLUTION_RULES = {
    "Peak Management": {
        "kwh": [("exact",    0.0,  "fail")],
        "ncp": [("positive", None, "fail")],
        "cp":  [("positive", None, "fail")],
    },
    "Storage": {
        "kwh": [("exact",    0.0,  "fail")],
        "ncp": [("positive", None, "fail")],
        "cp":  [("positive", None, "fail"), ("gte_ncp", None, "warn")],
    },
    "Solar": {
        "kwh": [("positive",  None,  "fail"),
                ("max_warn",  100.0, "warn"),
                ("max_fail",  120.0, "fail")],
        "ncp": [("ratio_kwh", 0.2,   "fail")],
        "cp":  [("ratio_kwh", 0.4,   "fail")],
    },
    "Community Solar": {
        "kwh": [("exact", 10.0, "fail")],
        "ncp": [("exact",  0.0, "fail")],
        "cp":  [("exact",  0.0, "fail")],
    },
    "CHP (Cogen)": {
        "kwh":   [("exact",     60.0, "fail")],
        "ncp":   [("ratio_kwh", 0.71, "fail")],
        "cp":    [("ratio_kwh", 0.57, "fail")],
        "cross": [("ncp_gt_cp", None, "warn")],
    },
    "Efficiency - LEDs": {
        # Demand rate classes — load-factor-based range (pass 7–10, warn 5–7/10–12, fail ≤5/≥12)
        "kwh": [("min_fail", 5.0,  "fail"), ("min_warn",  7.0, "warn"),
                ("max_warn", 10.1, "warn"), ("max_fail", 12.0, "fail")],
        # NCP: pass 5.25–7.6, warn 3.75–5.25/7.6–9, fail ≤3.75/≥9
        "ncp": [("min_fail", 3.75, "fail"), ("min_warn", 5.25, "warn"),
                ("max_warn",  7.6, "warn"), ("max_fail",  9.0, "fail")],
        # CP: pass 4.2–6.1, warn 3.0–4.2/6.1–7.2, fail ≤3.0/≥7.2
        "cp":  [("min_fail", 3.0,  "fail"), ("min_warn",  4.2, "warn"),
                ("max_warn",  6.1, "warn"), ("max_fail",  7.2, "fail")],
    },
    "Efficiency - LEDs (non-demand)": {
        # Non-demand (biz or resi) — fixed formula; no demand savings expected
        "kwh": [("exact", 6.3317, "fail")],
        "ncp": [("exact", 0.0,    "fail")],
        "cp":  [("exact", 0.0,    "fail")],
    },
    "Efficiency - HVAC": {
        "kwh": [("nonzero",          None, "warn"),
                ("negative_is_warn", None, "warn")],
        "ncp": [("negative_required", None, "fail"),   # ncp>0 is always wrong
                ("zero_is_warn",      None, "warn")],  # ncp=0 may be residential (no demand)
        "cp":  [("exact",             0.0,  "fail")],
    },
}


def _check_solution_patterns(sol_name: str, kwh: float, ncp: float, cp: float,
                              is_non_demand: bool = False) -> tuple:
    """Apply directional rules for a solution. Returns (status, [issues])."""
    key = (sol_name + " (non-demand)") if is_non_demand and (sol_name + " (non-demand)") in _SOLUTION_RULES else sol_name
    rules = _SOLUTION_RULES.get(key)
    if not rules:
        return "pass", []

    issues: list = []
    worst = "pass"

    def flag(severity: str, msg: str):
        nonlocal worst
        issues.append(msg)
        if severity == "fail" or (severity == "warn" and worst == "pass"):
            worst = severity

    for dim, dim_rules in rules.items():
        if dim == "cross":
            for rule, param, sev in dim_rules:
                if rule == "ncp_gt_cp" and ncp <= cp:
                    flag(sev, f"ncp ({ncp:.1f}%) should exceed cp ({cp:.1f}%)")
            continue

        val = {"kwh": kwh, "ncp": ncp, "cp": cp}.get(dim, 0.0)

        for rule, param, sev in dim_rules:
            if rule == "exact":
                if abs(val - param) > _EPSILON:
                    flag(sev, f"{dim} should be {param:.1f}% but got {val:.2f}%")
            elif rule == "positive":
                if val <= 0:
                    flag(sev, f"{dim} should be > 0 but got {val:.2f}%")
            elif rule == "negative_required":
                if val > 0:
                    flag(sev, f"{dim} should be negative (adds load) but got {val:.2f}%")
            elif rule == "zero_is_warn":
                if val == 0.0:
                    flag(sev, f"{dim} is 0% — no demand charges (residential?) so heat pump load can't register")
            elif rule == "min_warn":
                if val < param:
                    flag(sev, f"{dim} {val:.2f}% below warn floor {param:.2f}%")
            elif rule == "min_fail":
                if val <= param:
                    flag(sev, f"{dim} {val:.2f}% at or below hard floor {param:.2f}%")
            elif rule == "max_warn":
                if val > param:
                    if sol_name == "Solar" and dim == "kwh":
                        flag(sev, f"savings ({val:.1f}%) exceed total bill — check formula or for SREC")
                    else:
                        flag(sev, f"{dim} {val:.2f}% exceeds {param:.4g}%")
            elif rule == "max_fail":
                if val >= param:
                    if sol_name == "Solar" and dim == "kwh":
                        flag(sev, f"savings ({val:.1f}%) exceed total bill — check formula or for SREC")
                    else:
                        flag(sev, f"{dim} {val:.1f}% at or above hard ceiling {param:.0f}%")
            elif rule == "ratio_kwh":
                expected = kwh * param
                if abs(val - expected) > _EPSILON:
                    flag(sev, f"{dim} expected {param}×kwh={expected:.2f}% but got {val:.2f}%")
            elif rule == "nonzero":
                if val == 0.0:
                    flag(sev, f"{dim} is zero — check gas rate availability")
            elif rule == "negative_is_warn":
                if val < 0:
                    flag(sev, f"{dim} is negative ({val:.2f}%) — net electric cost may exceed gas savings")
            elif rule == "gte_ncp":
                if val < ncp:
                    flag(sev, f"cp ({val:.1f}%) should be ≥ ncp ({ncp:.1f}%)")


    return worst, issues


def _incentive_eligibility_issues(inc_name: str, inputs: dict, incentives_data: dict) -> tuple[str, list[str]]:
    """
    Check the 6 eligibility limits for a false-negative incentive case.
    Returns (severity, [issue messages]) where severity is 'fail' or 'warn'.
    - kWh / kW limits: deterministic → 'fail' with specific values
    - capacity limits: can't compute without running formula → 'warn' with floor/ceiling noted
    """
    inc = (incentives_data or {}).get(inc_name, {})
    ec  = inc.get("eligibility_criteria", {})
    if not ec:
        return "fail", []

    issues = []
    severity = "fail"  # default unless only capacity issues found

    kwh = inputs.get("annual_kwh", 0)
    pk  = inputs.get("peak_kw", 0)

    # kWh bounds — deterministic
    if "min_annual_kwh" in ec and kwh < ec["min_annual_kwh"]:
        issues.append(f"annual_kwh {kwh:,} below min {ec['min_annual_kwh']:,} kWh")
    if "max_annual_kwh" in ec and kwh > ec["max_annual_kwh"]:
        issues.append(f"annual_kwh {kwh:,} above max {ec['max_annual_kwh']:,} kWh")

    # kW bounds — deterministic
    if "min_peak_kw" in ec and pk < ec["min_peak_kw"]:
        issues.append(f"peak_kw {pk} below min {ec['min_peak_kw']} kW")
    if "max_peak_kw" in ec and pk > ec["max_peak_kw"]:
        issues.append(f"peak_kw {pk} above max {ec['max_peak_kw']} kW")

    # Capacity bounds — can't compute without running the formula
    cap_issues = []
    if "min_capacity" in ec:
        cap_issues.append(f"min_capacity is {ec['min_capacity']} kW — capacity not computed, may be below floor")
    if "max_capacity" in ec:
        cap_issues.append(f"max_capacity is {ec['max_capacity']} kW — capacity not computed, may exceed ceiling")

    if cap_issues and not issues:
        # Only capacity limits implicated — downgrade to warn
        severity = "warn"
        issues = cap_issues
    elif cap_issues:
        # Both hard and capacity issues — note capacity separately
        issues += [f"also: {m}" for m in cap_issues]

    return severity, issues


def _deterministic_review(test_cases: list, results: list, sector_rates: dict,
                           incentives_data: dict | None = None,
                           tariff_data: dict | None = None) -> dict:
    """Run three-perspective deterministic review. Returns {bill_checks, solution_checks, incentive_checks}."""
    case_map   = {tc["case_id"]: tc for tc in test_cases}
    result_map = {r["case_id"]: r["output"] for r in results}

    # Build lookups keyed by (utility, rate_class) from tariff library
    _non_demand_lookup: dict = {}
    _has_demand_lookup: dict = {}
    for rc in (tariff_data or {}).get("rate_classes", []):
        key = (rc.get("utility", ""), rc.get("rate_class", ""))
        _non_demand_lookup[key] = bool(rc.get("non_demand_rate_class", False))
        _has_demand_lookup[key] = bool((rc.get("delivery") or {}).get("demand_components", []))

    bill_checks:      list = []
    solution_checks:  list = []
    incentive_checks: list = []

    WARN_BAND = 0.20
    FAIL_BAND = 0.35

    for tc in test_cases:
        cid    = tc["case_id"]
        output = result_map.get(cid, {})
        is_inc = cid.startswith("INC-")

        if "error" in output:
            if not is_inc:
                bill_checks.append({
                    "case_id": cid, "label": tc.get("label", cid),
                    "rate_class": tc.get("rate_class"), "profile_id": tc.get("profile_id"),
                    "annual_bill": None, "annual_kwh": None,
                    "effective_rate_kwh": None, "state_avg_kwh": None,
                    "pct_delta": None, "status": "fail",
                    "error": output["error"],
                })
            continue

        bill        = output.get("baseline_bill") or {}
        annual_bill = (bill.get("TOTAL") or 0.0) - (bill.get("Gas") or 0.0)
        annual_kwh  = tc.get("inputs", {}).get("annual_kwh")
        state       = tc.get("inputs", {}).get("facility_state", "")

        # ── P1: Bill $/kWh check (rate-class cases only) ──────────────────────
        if not is_inc:
            item: dict = {
                "case_id": cid, "label": tc.get("label", cid),
                "rate_class": tc.get("rate_class"), "profile_id": tc.get("profile_id"),
                "annual_bill": annual_bill, "annual_kwh": annual_kwh,
                "effective_rate_kwh": None, "state_avg_kwh": None,
                "pct_delta": None, "status": "pass", "error": None,
            }
            if annual_bill and annual_kwh:
                eff = round(annual_bill / annual_kwh, 4)
                sector = _profile_to_sector(
                    tc.get("profile_id", ""),
                    tc.get("inputs", {}).get("segment", "business"),
                    tc.get("inputs", {}).get("peak_kw", 0),
                )
                avg = sector_rates.get(sector, {}).get(state)
                item["effective_rate_kwh"] = eff
                item["state_avg_kwh"]      = avg
                if avg and avg > 0:
                    delta = (eff - avg) / avg
                    item["pct_delta"] = round(delta * 100, 1)
                    if abs(delta) > FAIL_BAND:
                        item["status"] = "fail"
                    elif abs(delta) > WARN_BAND:
                        item["status"] = "warn"
            elif not annual_bill:
                item["status"] = "fail"
                item["error"]  = "No bill calculated"
            bill_checks.append(item)

        # ── P2: Solution pattern checks (rate-class cases only) ───────────────
        if not is_inc:
            for s in output.get("solutions", []):
                if s.get("not_applicable"):
                    solution_checks.append({
                        "solution":   s.get("name"),
                        "case_id":    cid,
                        "label":      tc.get("label", cid),
                        "rate_class": tc.get("rate_class"),
                        "profile_id": tc.get("profile_id"),
                        "status":     "warn",
                        "issues":     ["Not Applicable — engine excluded this solution for this profile; verify this is expected"],
                    })
                    continue
                annual_savings = s.get("annual_savings") or 0
                if abs(annual_savings) < 0.01:
                    continue  # collapse zero-savings solutions

                ncp_mode = s.get("ncp_mode", "percent")
                cp_mode  = s.get("cp_mode",  "percent")
                ncp_pct  = s.get("ncp_value") if ncp_mode == "percent" else None
                cp_pct   = s.get("cp_value")  if cp_mode  == "percent" else None
                kwh_pct  = s.get("kwh_reduction_pct") or 0.0
                capex    = s.get("capex") or 0.0
                sol_name = s.get("name", "")

                _utility    = tc.get("inputs", {}).get("utility", "") or tc.get("utility", "")
                _rate_class = tc.get("rate_class", "")
                _rc_key     = (_utility, _rate_class)
                # Non-demand if: explicitly flagged OR no kW-basis components in tariff library
                # Falls back to test-case inputs flag for saved plans without tariff lookup
                _rc_has_demand = _has_demand_lookup.get(_rc_key, True)
                is_non_demand = (
                    _non_demand_lookup.get(_rc_key, False)
                    or not _rc_has_demand
                    or bool(tc.get("inputs", {}).get("non_demand_rate_class", False))
                )
                status, issues = _check_solution_patterns(
                    sol_name,
                    kwh_pct,
                    ncp_pct if ncp_pct is not None else 0.0,
                    cp_pct  if cp_pct  is not None else 0.0,
                    is_non_demand=is_non_demand,
                )

                def _sev(current: str, new: str) -> str:
                    if new == "fail": return "fail"
                    if new == "warn" and current == "pass": return "warn"
                    return current

                # EC1: savings exceed total bill (mathematically impossible unless SREC revenue)
                savings_pct_of_bill = (
                    round(annual_savings / annual_bill * 100, 1)
                    if annual_bill and annual_bill > 0 else None
                )
                if savings_pct_of_bill is not None and savings_pct_of_bill > 100:
                    has_srec = any(
                        "srec" in inc.lower() or "solar rec" in inc.lower()
                        for inc in (s.get("applicable_incentives") or [])
                    )
                    if has_srec:
                        issues.append(
                            f"savings ({savings_pct_of_bill:.1f}% of bill) exceed total bill — "
                            f"SREC revenue included; verify SREC rate is current"
                        )
                        status = _sev(status, "warn")
                    else:
                        suffix = " or for SREC" if sol_name == "Solar" else ""
                        issues.append(f"savings ({savings_pct_of_bill:.1f}%) exceed total bill — check formula{suffix}")
                        status = _sev(status, "warn") if sol_name == "Solar" else "fail"

                # EC2: NCP or CP expressed in kW — ratio checks silently used 0
                if ncp_mode != "percent":
                    issues.append(f"ncp in '{ncp_mode}' mode — percent ratio checks were skipped")
                    status = _sev(status, "warn")
                if cp_mode != "percent":
                    issues.append(f"cp in '{cp_mode}' mode — percent ratio checks were skipped")
                    status = _sev(status, "warn")

                # EC3: negative annual savings — solution costs more than it saves
                if annual_savings < -0.01:
                    issues.append(f"negative savings (${annual_savings:,.0f}) — solution costs more than it saves")
                    status = _sev(status, "warn")

                # EC4: zero capex with positive savings (Community Solar excluded — subscription model)
                if annual_savings > 0.01 and capex == 0 and sol_name != "Community Solar":
                    issues.append("capex is $0 — check solutions config formula")
                    status = _sev(status, "warn")

                solution_checks.append({
                    "solution":            s.get("name"),
                    "case_id":             cid,
                    "label":               tc.get("label", cid),
                    "rate_class":          tc.get("rate_class"),
                    "profile_id":          tc.get("profile_id"),
                    "kwh_pct":             kwh_pct,
                    "ncp_pct":             ncp_pct,
                    "cp_pct":              cp_pct,
                    "annual_savings":      annual_savings,
                    "annual_bill":         annual_bill,
                    "savings_pct_of_bill": savings_pct_of_bill,
                    "status":              status,
                    "issues":              issues,
                })

        # ── P3: Incentive checks (incentive cases only) ───────────────────────
        if is_inc:
            expected_names     = set(tc.get("expected", {}).get("incentives_expected",     []))
            not_expected_names = set(tc.get("expected", {}).get("incentives_not_expected", []))
            all_watched        = expected_names | not_expected_names

            # Collect triggered incentives from all solutions
            # applicable_incentives = eligible set; incentive_details = set with non-zero value + amount
            applicable: set = set()
            details_by_name: dict = {}
            for s in output.get("solutions", []):
                for iname in s.get("applicable_incentives", []):
                    applicable.add(iname)
                for detail in s.get("incentive_details", []):
                    iname = detail.get("name", "")
                    if iname not in details_by_name:
                        details_by_name[iname] = {
                            "value":     detail.get("value", 0),
                            "frequency": detail.get("frequency", ""),
                            "capex":     s.get("capex") or 0,
                        }
            for iname in sorted(all_watched):
                expect_trigger     = iname in expected_names
                actually_triggered = iname in applicable      # eligible per engine
                status             = "pass" if (expect_trigger == actually_triggered) else "fail"

                amount = frequency = capex = amount_pct = None
                if iname in details_by_name:                  # has a calculated dollar amount
                    d         = details_by_name[iname]
                    amount    = d["value"]
                    frequency = d["frequency"]
                    capex     = d["capex"]
                    if frequency == "one_time_capex" and capex and capex > 0:
                        amount_pct = round(amount / capex * 100, 1)
                    elif frequency == "annual" and annual_bill and annual_bill > 0:
                        amount_pct = round(amount / annual_bill * 100, 1)

                # For false negatives: check eligibility limits to set severity + detail
                elig_detail = None
                if status == "fail" and expect_trigger and not actually_triggered:
                    elig_sev, elig_issues = _incentive_eligibility_issues(
                        iname, tc.get("inputs", {}), incentives_data
                    )
                    if elig_issues:
                        status      = elig_sev
                        elig_detail = "; ".join(elig_issues)

                    if status == "fail":
                        # Check if the applicable solution(s) computed zero capacity —
                        # a formula like (rate * capacity) evaluates to $0, so the incentive
                        # never triggers even though eligibility criteria are met
                        inc_data = (incentives_data or {}).get(iname, {})
                        applicable_sols = set(inc_data.get("applicable_solutions", []))
                        zero_cap = [
                            s.get("name") for s in output.get("solutions", [])
                            if s.get("name") in applicable_sols
                            and not s.get("not_applicable")
                            and (s.get("capacity") or 0) == 0
                        ]
                        if zero_cap:
                            status      = "warn"
                            elig_detail = (
                                f"solution capacity is 0 for {', '.join(zero_cap)} — "
                                f"incentive formula evaluates to $0; use case in "
                                f"resi-match.html should show incentive"
                            )

                incentive_checks.append({
                    "case_id":            cid,
                    "label":              tc.get("label", cid),
                    "incentive_name":     iname,
                    "expected_triggered": expect_trigger,
                    "actually_triggered": actually_triggered,
                    "status":             status,
                    "amount":             amount,
                    "frequency":          frequency,
                    "capex":              capex,
                    "annual_bill":        annual_bill,
                    "amount_pct":         amount_pct,
                    "elig_detail":        elig_detail,
                })

    return {
        "bill_checks":      bill_checks,
        "solution_checks":  solution_checks,
        "incentive_checks": incentive_checks,
    }


_HEATING_KEYWORDS = {
    "heat", "heating", "all-electric", "all electric", "hsp",
    "ets", "rseh", "baseboard", "thermal storage", "space heat",
}

# Incentive naming convention: Source - Solution & Description - Segment
_INCENTIVE_SOLUTION_PREFIXES = [
    "solar", "srec", "hvac", "heat pump", "led", "storage", "peak",
    "demand response", "dr ", "cogen", "chp", "ev ", "ev-",
    "efficiency", "wind", "weatheriz", "insulation",
    "elrp", "mlrp",  # common demand response program codes
]
_INCENTIVE_SEGMENT_RE = re.compile(
    r'\b(business|biz|commercial|residential|resi|low[\s\-]income|both)\b|\bres\.|\bli\b',
    re.I,
)

_FEDERAL_PREFIXES = re.compile(r'^(federal|fed|national)\b', re.I)

def _check_incentive_config(name: str, inc: dict) -> list[str]:
    """Return eligibility-scope warnings for an incentive."""
    warnings = []
    first_part = name.split(" - ")[0].strip()
    if _FEDERAL_PREFIXES.match(first_part):
        return warnings  # nationwide scope is expected for federal/national programs
    ec = inc.get("eligibility_criteria") or {}
    has_utilities    = bool(ec.get("utilities"))
    has_rate_classes = bool(ec.get("rate_classes"))
    has_states       = bool(ec.get("states"))
    if not has_utilities and not has_rate_classes and not has_states:
        warnings.append(
            "No utility, state, or rate class restriction — incentive will appear for every facility; "
            "add eligibility criteria to scope it correctly"
        )
    elif not has_utilities and not has_states:
        warnings.append(
            "No utility or state restriction — incentive will appear for all utilities; "
            "verify this is intentional (e.g. a federal or ISO-wide program)"
        )
    return warnings


def _check_incentive_name(name: str) -> list[str]:
    """Return naming-convention warnings for an incentive. Add new checks here."""
    warnings = []
    parts = [p.strip() for p in name.split(" - ")]

    if len(parts) < 2:
        warnings.append(
            f"Name has {len(parts)} part(s) — convention is Source - Solution - Segment "
            f"(Segment optional; omitting it implies Both)"
        )
        return warnings

    sol_part = parts[1].lower()

    if not any(sol_part.startswith(kw) for kw in _INCENTIVE_SOLUTION_PREFIXES):
        warnings.append(
            f'Middle part "{parts[1]}" should start with a solution name '
            f'(Solar, HVAC, LED, Storage, DR, CHP, EV…)'
        )

    # 2-part name (no segment) is valid — omitted segment implies Both
    if len(parts) < 3:
        return warnings

    seg_part = parts[-1]
    if not _INCENTIVE_SEGMENT_RE.search(seg_part):
        warnings.append(
            f'Last part "{parts[-1]}" should identify segment '
            f'(Biz, Business, Resi, Residential, LI, Low-Income, Both…)'
        )

    return warnings


_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


_BASIS_DISPLAY = {"kwh": "kWh", "kw": "kW", "fixed": "Fixed"}


def _check_month_coverage(rc: dict) -> list[str]:
    """Warn when seasonal components of the same type have month-count anomalies."""
    warnings = []
    delivery = rc.get("delivery") or {}
    all_components = (
        list(delivery.get("demand_components") or [])
        + list(delivery.get("energy_components") or [])
        + list(delivery.get("fixed_components") or [])
    )

    # Group by (section, basis, peak_method) — the natural "sibling" relationship
    groups: dict = defaultdict(list)
    for c in all_components:
        key = (
            (c.get("section") or "delivery").lower(),
            (c.get("basis")   or "").lower(),
            (c.get("peak_method") or "").upper(),
        )
        months = set(c.get("applies_months") or list(range(1, 13)))
        groups[key].append(months)

    for (section, basis, peak_meth), month_sets in groups.items():
        # Only validate groups where at least one component is seasonal
        if not any(len(ms) < 12 for ms in month_sets):
            continue

        count = {m: sum(1 for ms in month_sets if m in ms) for m in range(1, 13)}
        counts_list = list(count.values())

        # Modal = most common appearance count; months that deviate are the anomalies
        modal = max(set(counts_list), key=counts_list.count)
        anomalies = {m: n for m, n in count.items() if n != modal}
        if not anomalies:
            continue

        basis_label = _BASIS_DISPLAY.get(basis, basis.upper() if basis else "?")
        label_parts = [section.title(), basis_label]
        if peak_meth:
            label_parts.append(peak_meth)
        label = " ".join(label_parts)

        parts = []
        for m in sorted(anomalies):
            n = anomalies[m]
            name = _MONTH_ABBR[m - 1]
            if n == 0:
                parts.append(f"{name} not covered")
            elif n < modal:
                parts.append(f"{name} only covered {n}× (expected {modal}×)")
            else:
                parts.append(f"{name} covered {n}× (expected {modal}×)")

        warnings.append(f"Seasonal month mismatch ({label}): {'; '.join(parts)}")

    return warnings


def _check_rate_class_config(rc: dict) -> list[str]:
    """Return a list of configuration warning strings for a rate class. Add new checks here."""
    warnings = []
    name   = (rc.get("rate_class") or "").lower()
    notes  = (rc.get("notes")      or "").lower()
    combined = name + " " + notes
    segment  = (rc.get("segment")  or "").lower()

    # Check: heating rate class should have Rate Transitions configured
    if segment == "residential" and any(kw in combined for kw in _HEATING_KEYWORDS):
        if not rc.get("rate_transitions"):
            warnings.append("Heating rate class — no Rate Transitions configured")

    # Check: seasonal components must together cover all 12 months without gaps or overlaps
    warnings.extend(_check_month_coverage(rc))

    return warnings


_PROFILE_SELECTION_PROMPT = """\
You are selecting test facility profiles for utility rate classes based on each rate class's notes and characteristics.

AVAILABLE TEST PROFILES:
Residential:
  R    — Residential,              10,000 kWh/yr,       0 kW peak
  R-LI — Residential (Low Income), 10,000 kWh/yr,       0 kW peak

Business:
  A    — Small Commercial,          75,000 kWh/yr,      18 kW peak
  B    — Medium Commercial,        350,000 kWh/yr,      85 kW peak
  C    — Large Commercial,       1,200,000 kWh/yr,     400 kW peak
  D    — Very Large Industrial,  6,000,000 kWh/yr,   1,500 kW peak

TASK:
For each rate class, select which profile IDs are appropriate for testing.
- Read the notes to identify size constraints: monthly/annual kWh caps, kW limits, customer size language.
- If notes are absent or uninformative, include ALL profiles for the segment (default behaviour).
- If a constraint excludes some profiles, drop those and explain briefly.
- Keep rationale to 1-2 sentences — state the constraint and which profiles it eliminates.

Return ONLY a JSON array, no other text, no markdown:
[{"rate_class":"<exact name>","selected_profiles":["A"],"rationale":"..."},...]
"""


def _select_profiles_with_claude(rate_classes: list) -> dict:
    """
    Ask Claude which test profiles suit each rate class given its notes.
    Returns {rc_name: {"selected_profiles": [...], "rationale": "..."}}
    Falls back to empty dict (caller uses all-segment default) on any error.
    """
    slim = [
        {
            "rate_class":          rc.get("rate_class", ""),
            "segment":             rc.get("segment", ""),
            "notes":               rc.get("notes", ""),
            "has_demand_charges":  bool((rc.get("delivery") or {}).get("demand_components", [])),
        }
        for rc in rate_classes
    ]
    try:
        response = _claude_create(
            anthropic_client,
            model="claude-haiku-4-5-20251001",
            max_tokens=2000,
            messages=[{
                "role": "user",
                "content": _PROFILE_SELECTION_PROMPT + "\n\nRATE CLASSES:\n" + json.dumps(slim, indent=2),
            }]
        )
        raw = response.content[0].text.strip()
        start = raw.find("[")
        if start < 0:
            raise ValueError("No JSON array in response")
        selections, _ = json.JSONDecoder().raw_decode(raw, start)
        return {
            item["rate_class"]: {
                "selected_profiles": item.get("selected_profiles", []),
                "rationale":         item.get("rationale", ""),
            }
            for item in selections
            if isinstance(item, dict) and item.get("rate_class")
        }
    except Exception as e:
        print(f"[test-utility/plan] Profile selection Claude call failed: {e}")
        return {}


def _generate_test_plan_local(utility_name, facility_state, rate_classes, incentives,
                               profile_selections: dict | None = None):
    """Build test cases deterministically from rate class and incentive data."""
    test_cases = []
    _id_counts = {}
    resi_lf = ResidentialLoadFactor(utility_name)

    def uid(base):
        key = base[:28]
        _id_counts[key] = _id_counts.get(key, 0) + 1
        n = _id_counts[key]
        return f"{key}-{n:02d}" if n > 1 else key

    resi_rc_names, biz_rc_names = [], []

    # ── Rate class baseline and tier-boundary tests ──────────────────────────
    for rc in rate_classes:
        rc_name = rc.get("rate_class", "")
        notes = (rc.get("notes") or "").lower()
        segment = (rc.get("segment") or "").lower()
        if not segment:
            if any(w in notes for w in ["residential", "domestic", "household"]):
                segment = "residential"
            elif any(w in notes for w in ["commercial", "industrial", "business", "general service",
                                           "large", "primary", "secondary", "medium"]):
                segment = "business"

        if segment == "residential":
            resi_rc_names.append(rc_name)
            profiles = [p for p in _TEST_PROFILES if p["segment"] == "residential"]
        elif segment == "business":
            biz_rc_names.append(rc_name)
            profiles = [p for p in _TEST_PROFILES if p["segment"] == "business"]
        else:
            profiles = _TEST_PROFILES  # ambiguous — test all

        # Override profiles from Claude's annotation if available
        if profile_selections and rc_name in profile_selections:
            sel_ids = set(profile_selections[rc_name].get("selected_profiles", []))
            filtered = [p for p in profiles if p["id"] in sel_ids]
            if filtered:
                profiles = filtered

        # Filter profiles by kW bounds parsed from Notes (e.g. "0-100 kW", "1001-10000 kW")
        min_kw, max_kw = _parse_kw_bounds(rc.get("notes") or "")
        if min_kw is not None or max_kw is not None:
            bounded = [p for p in profiles
                       if (min_kw is None or p["peak_kw"] >= min_kw)
                       and (max_kw is None or p["peak_kw"] <= max_kw)]
            if bounded:
                profiles = bounded

        _delivery = (rc.get("delivery") or {})
        _all_comps = (_delivery.get("demand_components", []) +
                      _delivery.get("energy_components", []) +
                      _delivery.get("fixed_components", []))
        has_demand = bool(_delivery.get("demand_components", []))
        tiers = sorted({t["limit_kwh"] for c in _all_comps for t in (c.get("tiers") or []) if t.get("limit_kwh")})
        demand_note = "Demand charges should appear." if has_demand else "No demand charges expected."

        for p in profiles:
            if not has_demand:
                tc_peak_kw = 0.0          # non-demand rate class — no peak billing
            elif p["peak_kw"] == 0:
                tc_peak_kw = round(p["annual_kwh"] / (8760 * resi_lf), 2)
            else:
                tc_peak_kw = p["peak_kw"]
            test_cases.append({
                "case_id": uid(f"{rc_name}-{p['id']}"),
                "label": f"{rc_name} – {p['label']}",
                "rationale": f"Baseline: verify bill structure and solution savings for {p['label']} on {rc_name}.",
                "rate_class": rc_name,
                "profile_id": p["id"],
                "inputs": {
                    "utility": utility_name, "rate_class": rc_name,
                    "annual_kwh": p["annual_kwh"],
                    "peak_kw": tc_peak_kw,
                    "sheddable_kw": p["sheddable_kw"], "annual_gas_therms": p["annual_gas_therms"],
                    "segment": p["segment"], "low_income": p["low_income"],
                    "facility_state": facility_state,
                    "non_demand_rate_class": not has_demand,
                },
                "expected": {
                    "narrative": f"Bill in plausible range for {p['annual_kwh']:,} kWh in {facility_state or 'this state'}. {demand_note}",
                    "incentives_expected": [],
                    "incentives_not_expected": [],
                },
            })

        # Tier boundary cases
        ref = profiles[0]
        for thresh in tiers:
            for delta, side, rate_dir in [(-500, "below", "higher"), (500, "above", "lower")]:
                kwh = max(200, thresh + delta)
                test_cases.append({
                    "case_id": uid(f"{rc_name}-tier"),
                    "label": f"{rc_name} – tier {side} {thresh:,} kWh/yr",
                    "rationale": f"Tier boundary: just {side} the {thresh:,} kWh/yr threshold on {rc_name}.",
                    "rate_class": rc_name,
                    "profile_id": "custom",
                    "inputs": {
                        "utility": utility_name, "rate_class": rc_name,
                        "annual_kwh": int(kwh), "peak_kw": ref["peak_kw"],
                        "sheddable_kw": ref["sheddable_kw"], "annual_gas_therms": ref["annual_gas_therms"],
                        "segment": ref["segment"], "low_income": False,
                        "facility_state": facility_state,
                    },
                    "expected": {
                        "narrative": f"Just {side} the {thresh:,} kWh/yr tier break. Effective $/kWh should be {rate_dir} than the other side.",
                        "incentives_expected": [],
                        "incentives_not_expected": [],
                    },
                })

    # ── Incentive eligibility tests ──────────────────────────────────────────
    for inc_name, inc in incentives.items():
        if not isinstance(inc, dict):
            continue
        ec = inc.get("eligibility_criteria", {})
        notes = (inc.get("notes") or inc.get("description") or "")

        req_segment = (ec.get("segment") or "").lower()
        needs_li = ec.get("low_income_only", False)
        min_kwh = ec.get("min_annual_kwh")
        max_kwh = ec.get("max_annual_kwh")
        min_pk = ec.get("min_peak_kw")
        max_pk = ec.get("max_peak_kw")
        req_rcs = ec.get("rate_classes", [])
        req_rcs_set = set(req_rcs)

        # Rate class selection: prefer a rate class in THIS utility's tariff that's in req_rcs_set.
        tariff_rc_names = [rc.get("rate_class") for rc in rate_classes]
        def _qual_rc_from_tariff(preferred_names):
            if req_rcs_set:
                # Incentive restricts rate classes — only return a match; never fall back to
                # an ineligible class (that would generate a false Expected=yes test case)
                return next((n for n in tariff_rc_names if n in req_rcs_set), None)
            return next((n for n in preferred_names if n), None)

        # Build (profiles, qual_rc) groups — "both"/null gets one group per segment.
        # Never fall back across segment lines: a business incentive must use a business
        # rate class; if none exists for this utility, _seg_groups will be empty and the
        # incentive is skipped (no misleading test cases on wrong-segment rate classes).
        if req_segment == "residential":
            _seg_groups = [(
                [p for p in _TEST_PROFILES if p["segment"] == "residential"
                 and (not needs_li or p["low_income"])],
                _qual_rc_from_tariff(resi_rc_names),
            )]
        elif req_segment in ("", "both"):
            _resi_rc = _qual_rc_from_tariff(resi_rc_names)
            _biz_rc  = _qual_rc_from_tariff(biz_rc_names)
            _seg_groups = []
            if _resi_rc:
                _seg_groups.append(([p for p in _TEST_PROFILES if p["segment"] == "residential"], _resi_rc))
            if _biz_rc:
                _seg_groups.append(([p for p in _TEST_PROFILES if p["segment"] == "business"], _biz_rc))
        else:
            _seg_groups = [(
                [p for p in _TEST_PROFILES if p["segment"] == "business"],
                _qual_rc_from_tariff(biz_rc_names),
            )]

        _seg_groups = [(profs, rc) for profs, rc in _seg_groups if profs and rc]
        if not _seg_groups:
            continue

        # Fail-case baseline uses first group
        seg_profiles, qual_rc = _seg_groups[0]

        def _build_qual_inputs(base_p, _rc=qual_rc):
            """Scale inputs to satisfy eligibility bounds; keep sheddable_kw and gas proportional."""
            kwh = float(base_p["annual_kwh"])
            pk  = float(base_p["peak_kw"]) or round(base_p["annual_kwh"] / (8760 * resi_lf), 2)
            if min_kwh and kwh < min_kwh: kwh = min_kwh * 1.5
            if max_kwh and kwh > max_kwh: kwh = max_kwh * 0.7
            if min_pk  and pk  < min_pk:  pk  = min_pk  * 1.5
            if max_pk  and pk  > max_pk:  pk  = max_pk  * 0.7
            sheddable = (round(pk * base_p["sheddable_kw"] / base_p["peak_kw"], 1)
                         if base_p["peak_kw"] > 0 else 0.0)
            gas = round(kwh * base_p["annual_gas_therms"] / base_p["annual_kwh"])
            return {
                "utility": utility_name, "rate_class": _rc,
                "annual_kwh": int(kwh), "peak_kw": float(pk),
                "sheddable_kw": sheddable, "annual_gas_therms": int(gas),
                "segment": req_segment or base_p["segment"],
                "low_income": needs_li or base_p["low_income"],
                "facility_state": facility_state,
            }

        # One qualifying case per eligible profile across all segment groups
        for _grp_profiles, _grp_rc in _seg_groups:
            for base_p in _grp_profiles:
                inputs = _build_qual_inputs(base_p, _rc=_grp_rc)
                test_cases.append({
                    "case_id": uid(f"INC-{inc_name[:12]}-Q"),
                    "label": f"{inc_name} — should qualify ({base_p['id']})",
                    "rationale": f"Verify {inc_name} appears for a qualifying {base_p['label']} facility.",
                    "rate_class": _grp_rc,
                    "profile_id": base_p["id"],
                    "inputs": inputs,
                    "expected": {
                        "narrative": f"{inc_name} should appear in incentives. Notes: {notes[:120]}",
                        "incentives_expected": [inc_name],
                        "incentives_not_expected": [],
                    },
                })

        # Fail cases use the smallest eligible profile as a base
        qual_inputs = _build_qual_inputs(seg_profiles[0])

        def add_fail(label, rationale, overrides, why, _rc=qual_rc):
            fi = {**qual_inputs, **overrides}
            test_cases.append({
                "case_id": uid(f"INC-{inc_name[:12]}-F"),
                "label": f"{inc_name} — {label}",
                "rationale": rationale,
                "rate_class": fi.get("rate_class", _rc),
                "profile_id": "custom",
                "inputs": fi,
                "expected": {
                    "narrative": f"{inc_name} should NOT appear. {why}",
                    "incentives_expected": [],
                    "incentives_not_expected": [inc_name],
                },
            })

        if req_segment == "residential":
            add_fail("wrong segment", f"{inc_name}: commercial should not qualify",
                     {"segment": "business", "low_income": False, "peak_kw": 18.0, "annual_kwh": 75000},
                     "Requires residential segment.")
        elif req_segment == "business":
            add_fail("wrong segment", f"{inc_name}: residential should not qualify",
                     {"segment": "residential", "low_income": False, "peak_kw": 0.0, "annual_kwh": 10000, "annual_gas_therms": 600},
                     "Requires business segment.")

        if needs_li:
            add_fail("not low-income", f"{inc_name}: non-LI customer should not qualify",
                     {"low_income": False}, "Requires low_income_only.")

        if req_rcs_set:
            other_rc = next((rc.get("rate_class") for rc in rate_classes
                             if rc.get("rate_class") not in req_rcs_set), None)
            if other_rc:
                add_fail(f"wrong rate class ({other_rc})",
                         f"{inc_name}: rate class {other_rc} is not in the eligible list",
                         {"rate_class": other_rc},
                         f"Only applies to: {', '.join(req_rcs)}.")

        if min_kwh:
            add_fail("usage too low", f"{inc_name}: below minimum {int(min_kwh):,} kWh",
                     {"annual_kwh": int(min_kwh * 0.5)}, f"Requires ≥ {int(min_kwh):,} kWh/year.")
        if max_kwh:
            add_fail("usage too high", f"{inc_name}: above maximum {int(max_kwh):,} kWh",
                     {"annual_kwh": int(max_kwh * 1.5)}, f"Requires ≤ {int(max_kwh):,} kWh/year.")
        if min_pk:
            add_fail("peak kW too low", f"{inc_name}: below minimum {min_pk} kW",
                     {"peak_kw": float(min_pk * 0.5)}, f"Requires ≥ {min_pk} kW peak demand.")
        if max_pk:
            add_fail("peak kW too high", f"{inc_name}: above maximum {max_pk} kW",
                     {"peak_kw": float(max_pk * 1.5)}, f"Requires ≤ {max_pk} kW peak demand.")

    return test_cases


@app.post("/api/test-utility/plan")
async def generate_test_plan(
    request: Request,
    client: ClientConfig = Depends(get_current_client)
):
    """Generate a test plan for all rate classes and incentives for a utility
    (superadmin only — built on the same raw, unredacted incentive/tariff
    data that GET /api/incentives and GET /api/tariff-library both restrict
    to superadmin elsewhere; this had no tier check at all)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    body = await request.json()
    utility_name = body.get("utility", "").strip()
    if not utility_name:
        raise HTTPException(status_code=400, detail="utility is required")

    tariff_data = data_store.load_tariff_library()
    rate_classes = [rc for rc in tariff_data.get("rate_classes", []) if rc.get("utility") == utility_name]
    if not rate_classes:
        raise HTTPException(status_code=404, detail=f"No rate classes found for utility '{utility_name}'")

    utilities_path = Path(DATA_DIR) / "shared" / "utilities.json"
    utilities_data = json.loads(utilities_path.read_text()) if utilities_path.exists() else {}
    facility_state = utilities_data.get("utilities", utilities_data).get(utility_name, {}).get("state", "")

    all_incentives = data_store.load_incentives().get("incentives", {})
    applicable_incentives = {
        name: inc for name, inc in all_incentives.items()
        if isinstance(inc, dict) and (
            not inc.get("eligibility_criteria", {}).get("utilities") or
            utility_name in inc.get("eligibility_criteria", {}).get("utilities", [])
        )
    }

    rc_annotations = _select_profiles_with_claude(rate_classes)
    test_cases = _generate_test_plan_local(
        utility_name, facility_state, rate_classes, applicable_incentives,
        profile_selections=rc_annotations,
    )
    incentive_summaries = [
        {
            "name":        name,
            "notes":       inc.get("notes", inc.get("description", "")),
            "eligibility": inc.get("eligibility_criteria", {}),
        }
        for name, inc in applicable_incentives.items()
    ]
    rc_warnings = {
        rc.get("rate_class"): _check_rate_class_config(rc)
        for rc in rate_classes
        if _check_rate_class_config(rc)
    }
    incentive_warnings = {}
    for name, inc in applicable_incentives.items():
        w = _check_incentive_name(name) + _check_incentive_config(name, inc)
        if w:
            incentive_warnings[name] = w
    return {
        "utility":              utility_name,
        "facility_state":       facility_state,
        "test_cases":           test_cases,
        "rc_annotations":       rc_annotations,
        "incentive_summaries":  incentive_summaries,
        "rc_warnings":          rc_warnings,
        "incentive_warnings":   incentive_warnings,
    }


@app.post("/api/test-utility/review")
async def review_test_results(
    request: Request,
    client: ClientConfig = Depends(get_current_client)
):
    """Review actual analysis results against the test plan and return a
    structured report (superadmin only — same reasoning as
    /api/test-utility/plan above; also calls the Anthropic API directly
    with no rate limit, so this isn't just a data-exposure gate)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    body = await request.json()
    test_cases = body.get("test_cases", [])
    results = body.get("results", [])
    if not test_cases or not results:
        raise HTTPException(status_code=400, detail="test_cases and results are required")

    slimmed_results = [_slim_result(r["case_id"], r["output"]) for r in results]
    payload = {"test_cases": test_cases, "actual_results": slimmed_results}

    try:
        response = _claude_create(
            anthropic_client,
            model="claude-sonnet-4-6",
            max_tokens=16000,
            messages=[{
                "role": "user",
                "content": _REVIEW_PROMPT + "\n\nDATA:\n" + json.dumps(payload, indent=2)
            }]
        )
        raw = response.content[0].text.strip()
        start = raw.find('[')
        if start < 0:
            raise ValueError(f"No JSON array found in response. First 200 chars: {raw[:200]}")
        review, _ = json.JSONDecoder().raw_decode(raw, start)

        # Claude sometimes alters case_id strings — force them to match submitted IDs by position
        submitted_ids = [tc["case_id"] for tc in test_cases]
        if len(review) != len(submitted_ids):
            print(f"[test-utility/review] count mismatch: {len(review)} review vs {len(submitted_ids)} submitted")
        for i, item in enumerate(review):
            if i < len(submitted_ids):
                item["case_id"] = submitted_ids[i]

        # Inject real $/kWh metrics from EIA sector rates — replaces Claude's guesses
        sector_rates = _load_sector_rates()
        result_map = {r["case_id"]: r for r in slimmed_results}
        case_map   = {tc["case_id"]: tc for tc in test_cases}
        for item in review:
            tc     = case_map.get(item["case_id"], {})
            actual = result_map.get(item["case_id"], {})
            annual_bill = actual.get("annual_bill")
            annual_kwh  = tc.get("inputs", {}).get("annual_kwh")
            state       = tc.get("inputs", {}).get("facility_state", "")
            if annual_bill and annual_kwh:
                sector = _profile_to_sector(
                    tc.get("profile_id", ""),
                    tc.get("inputs", {}).get("segment", "business"),
                    tc.get("inputs", {}).get("peak_kw", 0),
                )
                item["effective_rate_kwh"] = round(annual_bill / annual_kwh, 4)
                item["state_avg_kwh"]      = sector_rates.get(sector, {}).get(state)

        # Deterministic incentive override — don't let Claude soften hard pass/fail
        for item in review:
            tc     = case_map.get(item["case_id"], {})
            actual = result_map.get(item["case_id"], {})
            triggered  = set(actual.get("incentives_triggered", []))
            expected   = set(tc.get("expected", {}).get("incentives_expected", []))
            not_expected = set(tc.get("expected", {}).get("incentives_not_expected", []))
            false_neg = expected - triggered
            false_pos = not_expected & triggered
            if false_neg or false_pos:
                item["status"] = "fail"
                issues = []
                if false_neg:
                    issues.append(f"Missing: {', '.join(sorted(false_neg))}")
                if false_pos:
                    issues.append(f"Should not appear: {', '.join(sorted(false_pos))}")
                item["detail"] = (item.get("detail") or "") + (" " if item.get("detail") else "") + " | ".join(issues)

        # Deterministic $/kWh threshold override.
        # EIA rates are total-bill/kWh (includes demand charges), same basis as effective_rate_kwh.
        # Bands are wider for commercial/industrial because the sector average spans all sizes,
        # while large-load rate classes (LL, VLL) are priced below that average by design.
        SECTOR_BANDS = {
            "residential": (0.20, 0.30),
            "commercial":  (0.35, 0.55),
            "industrial":  (0.50, 0.80),
        }
        for item in review:
            eff = item.get("effective_rate_kwh")
            avg = item.get("state_avg_kwh")
            if eff and avg and avg > 0:
                tc = case_map.get(item["case_id"], {})
                sector = _profile_to_sector(
                    tc.get("profile_id", ""),
                    tc.get("inputs", {}).get("segment", "business"),
                    tc.get("inputs", {}).get("peak_kw", 0),
                )
                warn_band, fail_band = SECTOR_BANDS.get(sector, (0.35, 0.55))
                pct_delta = abs(eff - avg) / avg
                if pct_delta > fail_band:
                    item["status"] = "fail"
                elif pct_delta > warn_band:
                    if item["status"] != "fail":
                        item["status"] = "warn"
                else:
                    if item["status"] not in ("fail", "warn"):
                        item["status"] = "pass"

        return {"review": review}
    except json.JSONDecodeError as e:
        print(f"[test-utility/review] JSON parse error: {e}\nRaw response (first 500 chars): {raw[:500]}")
        raise HTTPException(status_code=500, detail=f"Model returned unparseable review: {e}")
    except Exception as e:
        print(f"[test-utility/review] Unhandled error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/test-utility/review2")
async def review_test_results_deterministic(
    request: Request,
    client: ClientConfig = Depends(get_current_client)
):
    """Deterministic three-perspective review: bill $/kWh, solution patterns,
    incentive amounts (superadmin only — same reasoning as
    /api/test-utility/plan above)."""
    if client.tier != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    body = await request.json()
    test_cases = body.get("test_cases", [])
    results    = body.get("results", [])
    if not test_cases or not results:
        raise HTTPException(status_code=400, detail="test_cases and results are required")
    try:
        sector_rates    = _load_sector_rates()
        incentives_data = data_store.load_incentives().get("incentives", {})
        tariff_data     = data_store.load_tariff_library()
        review = _deterministic_review(test_cases, results, sector_rates, incentives_data, tariff_data)
        return {"review": review}
    except Exception as e:
        print(f"[test-utility/review2] Error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Mount frontend directory
frontend_path = Path(__file__).parent.parent.parent / "frontend"
if frontend_path.exists():
    app.mount("/", StaticFiles(directory=str(frontend_path), html=True), name="frontend")
else:
    print(f"Warning: Frontend directory not found at {frontend_path}")


if __name__ == "__main__":
    print("Starting server...")
    try:
        import uvicorn

        print("Uvicorn imported successfully")
        uvicorn.run(app, host="0.0.0.0", port=8000, reload=True)
    except Exception as e:
        print(f"Error starting server: {e}")
        import traceback

        traceback.print_exc()
