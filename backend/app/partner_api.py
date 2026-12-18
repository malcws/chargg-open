"""
partner_api.py
---------------
The Sustaine Engine API's partner-facing surface: /v1/*.

Spec: ~/Downloads/sustaine-engine-api-requirements.md (not in this repo).

This module imports api_server lazily (inside function bodies, not at module
load time) to reuse its engine plumbing — compute_analysis, resolve_facility_
state/segment, Facility, SolutionConfig, data_store — without a circular
import: api_server.py includes this router after all of that is defined, and
by the time any route here actually runs, api_server is fully loaded.

Include in api_server.py with:
    from partner_api import router as partner_router
    app.include_router(partner_router)
"""

import asyncio
import base64
import json
import os
import uuid
from datetime import date, datetime
from typing import Optional, List, Dict, Any, Tuple

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

import partner_analysis_store
from client_manager import resolve_utility_entitlement
from partner_auth import get_current_partner, check_rate_limit, check_bill_parse_rate_limit
from partner_manager import PartnerCredential

router = APIRouter()

ANALYSIS_TIMEOUT_SECONDS = 30  # §4.1 hard cap

# EPA eGRID 2023 national average emissions factor — 0.386 kg CO2e/kWh =
# 0.000386 metric tons/kWh. Must stay in sync with match.html's and
# match-sorter.html's own METRIC_TONS_CO2_PER_KWH (same source, same
# value); there's no shared backend constant for it yet since this is the
# first server-side consumer.
METRIC_TONS_CO2_PER_KWH = 0.000386


# ── Request model — §5 ───────────────────────────────────────────────────────

class PartnerFacilityRequest(BaseModel):
    partner_facility_ref: str
    utility: str
    rate_class: str
    annual_kwh: float
    peak_kw: float
    sheddable_kw: Optional[float] = None
    annual_gas_therms: Optional[float] = None
    fuel_type: str = "natural_gas"
    solar_roof_kw: Optional[float] = None
    address: Optional[str] = None
    low_income: bool = False


# ── Response models — §6 ─────────────────────────────────────────────────────

class PartnerIncentiveLineItem(BaseModel):
    name: str
    type: str  # "capex_reduction" | "annual_revenue" | "geocode_caveat"
    value: float


class PartnerSolutionResult(BaseModel):
    solution_id: str
    name: str
    installed_cost: float
    installed_cost_after_incentives: float
    incentives_applied: List[PartnerIncentiveLineItem]
    first_year_savings: float
    pre_incentive_annual_savings: float
    net_benefit_after_opex: float
    payback_years: float
    irr_percent: Optional[float]
    annual_operating_cost: float
    lifetime_years: int
    capacity: float
    capacity_unit: str
    kwh_reduction_pct: float
    ncp_mode: str
    ncp_value: float
    cp_mode: str
    cp_value: float
    kwh_reduced: float
    ncp_kw_reduced: float
    cp_kw_reduced: float
    renter_eligible: bool
    rate_class_note: Optional[str] = None


class PartnerBaselineBill(BaseModel):
    """Priced baseline bill, deliberately reduced to four numbers: the
    partner gets the bottom line, never the tariff's individual charges
    (Supply, BTCR, Capacity Tag, etc.) or their names — those vary per
    utility/rate_class and are not part of this API's contract."""
    total: float
    supply_total: float
    delivery_total: float
    carbon_tons: float


class PartnerAnalysisResponse(BaseModel):
    analysis_id: str
    partner_facility_ref: str
    dataset_version: str
    computed_at: str
    baseline_bill: PartnerBaselineBill
    solutions: List[PartnerSolutionResult]
    note: Optional[str] = None  # set when solutions is empty — §7: a null result is a success


def _error(status_code: int, category: str, message: str, headers: Optional[Dict[str, str]] = None):
    """
    §7: every error carries a stable, machine-readable category.

    headers is optional and exists for callers that need to attach extra
    response headers to an error — namely create_analysis's rate-limit
    headers (§11: "returned in response headers... on every call", not
    just a successful one). Raising an HTTPException bypasses the
    endpoint's `response: Response` object entirely — FastAPI builds the
    error response purely from the exception, so headers set on `response`
    earlier in the function are silently dropped unless passed here too.
    """
    raise HTTPException(status_code=status_code, detail={"category": category, "message": message}, headers=headers)


async def _resolve_solar_roof_kw_from_address(address: str) -> Optional[float]:
    """
    Best-effort Project Sunroof lookup — mirrors /api/solar-potential's own
    Google Solar API call (api_server.py), kept separate rather than shared
    since it's small and self-contained. Never raises: a bad address or a
    down API just means solar_roof_kw stays unset and the engine falls back
    to its ordinary 100%-of-annual-kWh assumption, exactly as if the partner
    had never supplied an address at all. Loud failure here would be wrong —
    address is explicitly an optional enhancement (§5), not something that
    should be able to fail an entire analysis.
    """
    api_key = os.environ.get("GOOGLE_SOLAR_API_KEY")
    if not api_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            geo_resp = await client.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": address, "key": api_key},
            )
            geo = geo_resp.json()
            if geo.get("status") != "OK" or not geo.get("results"):
                return None
            loc = geo["results"][0]["geometry"]["location"]

            solar_resp = await client.get(
                "https://solar.googleapis.com/v1/buildingInsights:findClosest",
                params={
                    "location.latitude": loc["lat"],
                    "location.longitude": loc["lng"],
                    "key": api_key,
                },
            )
            solar = solar_resp.json()
            if "error" in solar:
                return None
            potential = solar["solarPotential"]
            panel_w = potential["panelCapacityWatts"]
            max_panels = potential["maxArrayPanelsCount"]
            return round((panel_w * max_panels) / 1000, 1)
    except Exception:
        return None


@router.post("/v1/analyses", response_model=PartnerAnalysisResponse)
async def create_analysis(
    req: PartnerFacilityRequest,
    response: Response,
    credential: PartnerCredential = Depends(get_current_partner),
):
    import api_server as _api  # see module docstring — lazy, not circular

    # §11/§10 — before any real work, so a rate-limited caller doesn't pay
    # for engine computation it's about to be rejected for. Kept as a local
    # var (not just applied to `response` and discarded) so every _error()
    # call below can attach it too — see _error's own docstring for why
    # that's necessary.
    rate_limit_headers = check_rate_limit(credential)
    for k, v in rate_limit_headers.items():
        response.headers[k] = v

    if not _api.savings_engine:
        _error(500, "internal", "Engine not initialized", headers=rate_limit_headers)

    # §7 "Insufficient input" — distinct from Validation (type/shape, handled
    # by Pydantic + the global RequestValidationError handler in api_server.py):
    # these values are all well-formed floats, but logically can't produce a
    # meaningful analysis (e.g. zero usage) or are physically nonsensical
    # (negative usage/capacity).
    if req.annual_kwh <= 0:
        _error(422, "insufficient_input", "annual_kwh must be greater than 0 — there's no usage to analyze.", headers=rate_limit_headers)
    if req.peak_kw < 0:
        _error(422, "insufficient_input", "peak_kw cannot be negative.", headers=rate_limit_headers)
    if req.annual_gas_therms is not None and req.annual_gas_therms < 0:
        _error(422, "insufficient_input", "annual_gas_therms cannot be negative.", headers=rate_limit_headers)
    if req.sheddable_kw is not None and req.sheddable_kw < 0:
        _error(422, "insufficient_input", "sheddable_kw cannot be negative.", headers=rate_limit_headers)

    facility_state = _api.resolve_facility_state(req.utility)
    if not facility_state:
        _error(422, "coverage", f"Utility '{req.utility}' is not recognized. Check GET /v1/coverage.", headers=rate_limit_headers)

    segment = _api.resolve_segment(req.utility, req.rate_class)
    if segment is None:
        _error(
            422, "coverage",
            f"Rate class '{req.rate_class}' is not recognized for utility '{req.utility}'. "
            f"Check GET /v1/coverage.",
            headers=rate_limit_headers,
        )

    # §7 "Authentication / authorization" category — distinct from Coverage
    # above: the utility is real and modeled, this credential's access just
    # doesn't currently include it (the partner-level ceiling and/or its
    # client's own allowed_utilities — see client_manager.
    # resolve_utility_entitlement). Mirrors /api/analyze's own
    # verify_utility_access for internal users.
    all_utilities, allowed_utilities = resolve_utility_entitlement(
        credential.solutions_partner_id, credential.solutions_client_id
    )
    if not all_utilities and req.utility not in allowed_utilities:
        _error(
            403, "authorization",
            f"This credential is not entitled to utility '{req.utility}'. "
            f"Check GET /v1/coverage for your current access, or contact Sustaine to request it.",
            headers=rate_limit_headers,
        )

    # Fall back to the address on file for this facility ref if this call
    # omitted one — otherwise solar yield and geocode-gated incentives would
    # silently disappear on a re-analysis just because the partner didn't
    # resend an address they'd already given us once.
    address = req.address or partner_analysis_store.get_last_known_address(
        credential.partner_id, req.partner_facility_ref
    )

    solar_roof_kw = req.solar_roof_kw
    if solar_roof_kw is None and address:
        solar_roof_kw = await _resolve_solar_roof_kw_from_address(address)

    # req.low_income is a bare boolean - the partner has no way to tell us
    # which li_discount_tiers entry applies (that's a per-rate-class detail
    # /api/analyze's own frontend reads out of the tariff and lets the
    # person pick). Resolve it the same conservative way, server-side.
    li_discount_percent, li_discount_applies_to = (None, "total")
    if req.low_income:
        li_discount_percent, li_discount_applies_to = _api.resolve_li_discount(req.utility, req.rate_class)

    monthly_data = [
        _api.MonthlyLoad(
            month=date(date.today().year, m, 1),
            kwh=req.annual_kwh / 12.0,
            peak_kw=req.peak_kw,
        )
        for m in range(1, 13)
    ]

    facility = _api.Facility(
        id=f"partner-{req.partner_facility_ref}"[:64],
        company=req.partner_facility_ref,
        address=address or "",
        utility=req.utility,
        rate_class=req.rate_class,
        annual_kwh=req.annual_kwh,
        peak_kw=req.peak_kw,
        monthly=monthly_data,
        facility_state=facility_state,
        annual_gas_therms=req.annual_gas_therms,
        fuel_type=req.fuel_type,
        segment=segment,
        low_income=req.low_income,
    )
    facility.sheddable_kw = req.sheddable_kw

    solutions_data = _api.data_store.load_solutions_config(
        credential.solutions_client_id, partner_id=credential.solutions_partner_id
    )
    client_solution_config = _api.SolutionConfig(solutions_data)

    try:
        baseline, solution_results = await asyncio.wait_for(
            _api.compute_analysis(
                facility, client_solution_config, solar_roof_kw=solar_roof_kw,
                li_discount_percent=li_discount_percent, li_discount_applies_to=li_discount_applies_to,
            ),
            timeout=ANALYSIS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        _error(504, "timeout", f"Analysis did not complete within {ANALYSIS_TIMEOUT_SECONDS}s.", headers=rate_limit_headers)
    except HTTPException:
        raise
    except Exception as e:
        _error(500, "internal", str(e), headers=rate_limit_headers)

    # Opaque-engine mapping (§1/§6): no broker_margin, no capacity_override,
    # no formulas — only named, valued line items. not_applicable solutions
    # are dropped entirely rather than returned with a flag; they aren't
    # real findings for a partner to rank.
    mapped: List[PartnerSolutionResult] = []
    for sr in solution_results:
        if sr.not_applicable:
            continue
        mapped.append(PartnerSolutionResult(
            solution_id=sr.solution_id,
            name=sr.name,
            installed_cost=sr.original_capex,
            installed_cost_after_incentives=sr.adjusted_capex,
            incentives_applied=[
                PartnerIncentiveLineItem(
                    name=d.get("name", ""),
                    type=d.get("type", ""),
                    value=d.get("value", 0) or 0,
                )
                for d in sr.incentive_details
            ],
            first_year_savings=sr.annual_savings,
            pre_incentive_annual_savings=sr.base_annual_savings,
            net_benefit_after_opex=sr.net_benefit,
            payback_years=sr.payback_years,
            irr_percent=sr.irr_percent,
            annual_operating_cost=sr.opex,
            lifetime_years=sr.lifetime_years,
            capacity=sr.capacity,
            capacity_unit=sr.capacity_unit,
            kwh_reduction_pct=sr.kwh_reduction_pct,
            ncp_mode=sr.ncp_mode,
            ncp_value=sr.ncp_value,
            cp_mode=sr.cp_mode,
            cp_value=sr.cp_value,
            kwh_reduced=sr.kwh_reduced,
            ncp_kw_reduced=sr.ncp_kw_reduced,
            cp_kw_reduced=sr.cp_kw_reduced,
            renter_eligible=sr.renter_eligible,
            rate_class_note=sr.rate_class_note or None,
        ))

    # §7: a null result is a success, not an error.
    note = None
    if not mapped:
        note = "No solutions are currently cost-effective for this facility's inputs."

    # §6: bottom-line only — total/supply_total/delivery_total straight off
    # the engine's own aggregate keys, never the per-component dict those
    # three are summed from (see PartnerBaselineBill's own docstring).
    baseline_bill = PartnerBaselineBill(
        total=round(baseline.get("TOTAL", 0.0), 2),
        supply_total=round(baseline.get("SUPPLY_TOTAL", 0.0), 2),
        delivery_total=round(baseline.get("DELIVERY_TOTAL", 0.0), 2),
        carbon_tons=round(facility.annual_kwh * METRIC_TONS_CO2_PER_KWH, 1),
    )

    response = PartnerAnalysisResponse(
        analysis_id=str(uuid.uuid4()),
        partner_facility_ref=req.partner_facility_ref,
        dataset_version=partner_analysis_store.compute_dataset_version(solutions_data),
        computed_at=datetime.utcnow().isoformat(),
        baseline_bill=baseline_bill,
        solutions=mapped,
        note=note,
    )

    # §8: persist for GET /v1/analyses/{id} and new/duplicate/re_analysis
    # classification. partner_id here is the credential's own identity/
    # billing partner (not solutions_partner_id) — who this analysis belongs
    # to for reconciliation purposes, independent of whose solutions_config.json
    # happened to price it.
    # Store the *effective* address (this call's, or the inherited one) so
    # a later call's get_last_known_address lookup keeps working even if
    # this call itself omitted address — otherwise the fallback chain would
    # break the moment one call in the middle didn't resupply it.
    request_dict = req.model_dump()
    request_dict["address"] = address
    partner_analysis_store.record_analysis(
        analysis_id=response.analysis_id,
        partner_id=credential.partner_id,
        partner_facility_ref=req.partner_facility_ref,
        request_dict=request_dict,
        response_dict=response.model_dump(),
        dataset_version=response.dataset_version,
        computed_at=response.computed_at,
    )

    return response


# ── /v1/coverage — §4.5 ───────────────────────────────────────────────────────
#
# Re-scoped from a public capability listing to an authenticated, commercial
# full-catalog-vs-entitled endpoint: show the calling credential the whole
# universe the engine can price/evaluate, and flag which slice of it this
# credential is actually entitled to — so a partner can see the gap and pay
# for more access. "available" is computed via client_manager.resolve_
# utility_entitlement((solutions_partner_id, solutions_client_id)) — the same
# shared resolver ClientConfig uses internally, including any partner-level
# ceiling over its clients — so this never drifts out of sync with what the
# engine would actually honor.

class CoverageRateClass(BaseModel):
    utility: str
    rate_class: str
    available: bool
    residential: bool


class CoverageSolutionType(BaseModel):
    solution_id: str
    name: str
    description: str
    available: bool


class CoverageResponse(BaseModel):
    rate_classes: List[CoverageRateClass]
    solution_types: List[CoverageSolutionType]


@router.get("/v1/coverage", response_model=CoverageResponse)
async def get_coverage(
    state: Optional[str] = None,
    utility: Optional[str] = None,
    credential: PartnerCredential = Depends(get_current_partner),
):
    import api_server as _api  # see module docstring — lazy, not circular

    all_utilities, allowed_list = resolve_utility_entitlement(
        credential.solutions_partner_id, credential.solutions_client_id
    )
    allowed_utilities = set(allowed_list)

    tariff_data = _api.data_store.load_tariff_library()
    rate_classes: List[CoverageRateClass] = []
    for r in tariff_data.get("rate_classes", []):
        u = r.get("utility", "")
        rc = r.get("rate_class", "")
        # No state/territory field exists on a rate class today — the utility
        # name itself is the only territory signal in the data (e.g. "Eversource
        # (MA) – East"), so both filters are a plain case-insensitive substring
        # match against it rather than a real taxonomy lookup.
        if utility and utility.lower() not in u.lower():
            continue
        if state and state.lower() not in u.lower():
            continue
        rate_classes.append(CoverageRateClass(
            utility=u,
            rate_class=rc,
            available=all_utilities or u in allowed_utilities,
            residential=r.get("segment") == "residential",
        ))
    rate_classes.sort(key=lambda r: (r.utility, r.rate_class))

    solutions_data = _api.data_store.load_solutions_config(
        credential.solutions_client_id, partner_id=credential.solutions_partner_id
    )
    available_solution_ids = {
        sol.get("solution_id") or name
        for name, sol in solutions_data.get("solutions", {}).items()
    }

    # Full solution-type catalog is the union across every client's
    # solutions_config.json on disk, across every partner — not just this
    # credential's own partner. Sustaine's total catalog is what's being sold
    # against; a client's own config is just its current entitled slice of it.
    catalog: Dict[str, Tuple[str, str]] = {}
    for path in sorted(_api.data_store.clients_path.glob("*/*/solutions_config.json")):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        for name, sol in data.get("solutions", {}).items():
            sid = sol.get("solution_id") or name
            catalog.setdefault(sid, (name, sol.get("description", "")))

    solution_types = [
        CoverageSolutionType(solution_id=sid, name=name, description=description, available=sid in available_solution_ids)
        for sid, (name, description) in sorted(catalog.items())
    ]

    return CoverageResponse(rate_classes=rate_classes, solution_types=solution_types)


# ── POST /v1/bill-parse ───────────────────────────────────────────────────────
#
# Extracts just the handful of fields a partner's own intake form needs from
# a photographed/scanned utility bill — utility_name, rate_class, annual_kwh
# — reusing the exact same grounded extraction /api/parse-bill (internal)
# uses, via api_server.parse_bill_fields(). Deliberately NOT a general-purpose
# bill-parsing API: no address/company_name/peak_kw/gas_therms/notes, no raw
# usage_months array. Unlike /v1/analyses, every call here is real, uncapped
# Anthropic spend - see partner_auth.check_bill_parse_rate_limit's much
# tighter, separate limiter for why this exists at all.

class PartnerBillParseResult(BaseModel):
    utility_name: Optional[str] = None
    rate_class: Optional[str] = None
    annual_kwh: Optional[float] = None


_BILL_PARSE_ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
_BILL_PARSE_MAX_BYTES = 10 * 1024 * 1024


@router.post("/v1/bill-parse", response_model=PartnerBillParseResult)
async def parse_bill_partner(
    response: Response,
    files: List[UploadFile] = File(...),
    credential: PartnerCredential = Depends(get_current_partner),
):
    import api_server as _api  # see module docstring — lazy, not circular

    rate_limit_headers = check_bill_parse_rate_limit(credential)
    for k, v in rate_limit_headers.items():
        response.headers[k] = v

    if not files:
        _error(422, "insufficient_input", "No files provided.", headers=rate_limit_headers)

    content_blocks = []
    for file in files:
        if file.content_type not in _BILL_PARSE_ALLOWED_TYPES:
            _error(422, "validation", f"Unsupported file type: {file.content_type}", headers=rate_limit_headers)
        image_bytes = await file.read()
        if len(image_bytes) > _BILL_PARSE_MAX_BYTES:
            _error(422, "validation", f"File too large (max 10MB): {file.filename}", headers=rate_limit_headers)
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
        parsed = await _api.parse_bill_fields(content_blocks)
    except Exception as e:
        _error(500, "internal", str(e), headers=rate_limit_headers)

    annual_kwh = None
    usage_kwh_raw = parsed.get("usage_kwh")
    if usage_kwh_raw:
        digits = "".join(ch for ch in str(usage_kwh_raw) if ch.isdigit())
        if digits:
            annual_kwh = float(digits) * 12 if "single month" in str(usage_kwh_raw) else float(digits)

    return PartnerBillParseResult(
        utility_name=parsed.get("utility_name"),
        rate_class=parsed.get("rate_class"),
        annual_kwh=annual_kwh,
    )


# ── GET /v1/analyses/{analysis_id} — §4.4 ─────────────────────────────────────
#
# Retrieves a previously computed analysis verbatim (not a fresh recompute —
# dataset_version could have moved on since, and "retrieves a previously
# computed analysis" means exactly that). Partner-scoped: resolved §13's open
# question (assume yes) — scoped to the calling credential's own partner_id,
# 404 on a miss OR a cross-partner hit, never distinguished, so this can't be
# used to probe for the existence of another partner's analysis ids.

@router.get("/v1/analyses/{analysis_id}", response_model=PartnerAnalysisResponse)
async def get_analysis(
        analysis_id: str,
        credential: PartnerCredential = Depends(get_current_partner),
):
    record = partner_analysis_store.get_analysis(analysis_id, credential.partner_id)
    if record is None:
        _error(404, "not_found", f"No analysis found with id '{analysis_id}'.")
    return PartnerAnalysisResponse(**record["response"])


# ── GET /v1/solution-questions ────────────────────────────────────────────────
#
# Catalog-style, like /v1/coverage: static per-client content, not tied to any
# one customer or analysis, so it's fetched independently and cached rather
# than bundled into /v1/analyses (which would mean shipping full question
# sets - options, tooltips, disqualifying lists - for every returned solution
# on every call, most of which a customer never actually reaches, and would
# tie a frozen, 24-month-retrievable analysis record to content that changes
# on its own schedule). Not rate-limited, same reasoning as /v1/coverage.

def _translate_question(q: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"id": q["id"], "label": q["label"], "type": q["type"]}
    if "options" in q:
        out["options"] = q["options"]
    if "tooltip" in q:
        out["tooltip"] = q["tooltip"]
    if "disqualifyingAnswers" in q:
        out["disqualifying_answers"] = q["disqualifyingAnswers"]
    if "subQuestion" in q:
        sub = q["subQuestion"]
        out["sub_question"] = {
            "id": sub["id"],
            "label": sub["label"],
            "type": sub["type"],
            "show_when": sub.get("showWhen", []),
        }
    return out


@router.get("/v1/solution-questions")
async def get_solution_questions(
        credential: PartnerCredential = Depends(get_current_partner),
):
    import api_server as _api  # see module docstring — lazy, not circular
    raw = _api.data_store.load_solution_questions(
        credential.solutions_client_id, partner_id=credential.solutions_partner_id
    )
    return {
        solution_id: [_translate_question(q) for q in questions]
        for solution_id, questions in raw.items()
    }


def _resolve_answer_labels(questions: List[Dict[str, Any]], answers: Dict[str, str]) -> List[Dict[str, Any]]:
    """Pairs each submitted answer with its question's current label, so a
    quote request reads e.g. "Roof Condition: Excellent" rather than a bare
    "roof_condition: Excellent" - resolved now, at request time, rather than
    left as a pointer into a question bank that can be reworded later (same
    reasoning as site_address). An id with no match (a stale partner-side
    cached copy of the schema, or a question since removed) is still stored,
    label omitted - never dropped, never rejected, consistent with how
    answers are never validated against the schema at all (see §4.7)."""
    labels: Dict[str, str] = {}
    for q in questions:
        labels[q["id"]] = q["label"]
        sub = q.get("subQuestion")
        if sub:
            labels[sub["id"]] = sub["label"]

    return [
        {"question_id": qid, "label": labels.get(qid), "answer": answer}
        for qid, answer in answers.items()
    ]


# ── POST /v1/quote-requests ───────────────────────────────────────────────────
#
# Deliberately does NOT expose the installer network: the partner names an
# analysis + one solution on it + their customer's contact info, and Sustaine
# handles installer selection and outreach entirely internally (manually for
# now, per the current rollout plan). No installer identity ever appears in
# this contract. site_address comes from the analysis's own address of record
# (not re-collected from the partner) so it can never drift from what was
# actually priced; an analysis with no address on file returns 422 rather
# than producing a quote request an installer couldn't act on - the partner's
# fix is to resubmit /v1/analyses with an address, which is the right outcome
# either way (more accurate analysis, then an informed decision on the quote).

class QuoteRequestCustomer(BaseModel):
    name: str
    company: Optional[str] = None
    email: str
    phone: Optional[str] = None


class QuoteRequestCreate(BaseModel):
    analysis_id: str
    solution_id: str
    customer: QuoteRequestCustomer
    quotes_requested: int = Field(3, ge=1, le=6)
    answers: Optional[Dict[str, str]] = None


class QuoteRequestResponse(BaseModel):
    quote_request_id: str
    status: str


@router.post("/v1/quote-requests", response_model=QuoteRequestResponse, status_code=201)
async def create_quote_request(
        req: QuoteRequestCreate,
        credential: PartnerCredential = Depends(get_current_partner),
):
    analysis = partner_analysis_store.get_analysis(req.analysis_id, credential.partner_id)
    if analysis is None:
        _error(404, "not_found", f"No analysis found with id '{req.analysis_id}'.")

    solution_ids = {s["solution_id"] for s in analysis["response"]["solutions"]}
    if req.solution_id not in solution_ids:
        _error(404, "not_found", f"No solution '{req.solution_id}' on analysis '{req.analysis_id}'.")

    if not analysis.get("address"):
        _error(422, "missing_address",
               "This analysis has no address on file. Installers need a site address to "
               "quote - resubmit /v1/analyses with an address, then request the quote again.")

    resolved_answers = None
    if req.answers:
        import api_server as _api  # see module docstring — lazy, not circular
        questions_data = _api.data_store.load_solution_questions(
            credential.solutions_client_id, partner_id=credential.solutions_partner_id
        )
        resolved_answers = _resolve_answer_labels(questions_data.get(req.solution_id, []), req.answers)

    quote_request_id = str(uuid.uuid4())
    partner_analysis_store.record_quote_request(
        quote_request_id=quote_request_id,
        partner_id=credential.partner_id,
        analysis_id=req.analysis_id,
        solution_id=req.solution_id,
        site_address=analysis["address"],
        customer=req.customer.dict(),
        quotes_requested=req.quotes_requested,
        created_at=datetime.utcnow().isoformat(),
        answers=resolved_answers,
    )
    return QuoteRequestResponse(quote_request_id=quote_request_id, status="received")
