"""
Partner credential management for the Sustaine Engine API.

Partners now live inside data/shared/clients_config.json, nested one level
above the clients they own (see client_manager.py's DEFAULT_PARTNER_ID /
partner_id handling) — not in a standalone file. A partner entry there looks
like:

    "partners": {
        "<partner_id>": {
            "name": "...",
            "credentials": [ {...}, {...} ],   // this module's concern
            "clients": { "<client_id>": {...} }  // solutions-profile selection,
                                                   // client_manager.py's concern
        }
    }

This module only ever reads/writes the "credentials" list within a partner
entry — every other field (name, clients, description, whatever else gets
added later) is preserved verbatim on save, never reconstructed from parsed
attributes, so a credential rotation can never silently drop unrelated
partner data such as its clients' solutions-profile config.

Credential tokens are hashed at rest (SHA-256, same approach already used for
user passwords in client_manager.py) and shown in full only once, at issuance
or rotation — never stored or logged in plaintext. This is a deliberate step
up from the existing users_config.json convention of storing api_key in
plaintext: partner tokens are long-lived secrets used externally, by other
companies, over the open internet.
"""

from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime
import json
import secrets
import hashlib

from config import DATA_DIR


def _hash_token(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def _has_utility_ceiling(all_utilities: bool, allowed_utilities: List[str]) -> bool:
    """True once a partner has made an explicit utility choice — "all"
    checked, or a non-empty list. False is the old implicit "neither field
    present" artifact (see client_manager.resolve_utility_entitlement) that
    partner create/update/issue_credential now all refuse to leave in
    place — every partner must choose, there's no more silent default."""
    return bool(all_utilities) or bool(allowed_utilities)


class PartnerCredential:
    """One bearer token belonging to a partner. A partner holds >=1 of these."""

    def __init__(self, partner_id: str, key_id: str, data: Dict[str, Any]):
        self.partner_id = partner_id
        self.key_id = key_id
        self.token_hash = data.get("token_hash", "")
        self.label = data.get("label", "")
        self.sandbox = data.get("sandbox", False)
        self.batch_enabled = data.get("batch_enabled", False)
        self.active = data.get("active", True)
        self.created = data.get("created", "")
        self.last_used = data.get("last_used")

        # Which (partner_id, client_id) pair's solutions_config.json this
        # credential computes against — decoupled from the credential's own
        # partner_id (identity/billing) on purpose, so a credential CAN point
        # elsewhere (e.g. "sustaine"/"default") when that's what's wanted.
        # But left unset, this defaults to the credential's OWN partner_id,
        # not a hardcoded "sustaine" — data_store.load_solutions_config()
        # already cascades own client -> own partner's "default" ->
        # sustaine's "default" on its own, so defaulting straight to
        # "sustaine" here would skip that middle step entirely and silently
        # ignore a partner's own "default" client even when one exists.
        self.solutions_partner_id = data.get("solutions_partner_id") or partner_id
        self.solutions_client_id = data.get("solutions_client_id") or "default"

        # §11 rate limiting / §10 sandbox: None means "use the sandbox/
        # production default" (see partner_auth.py) — only set explicitly to
        # override one credential's ceiling. Nothing in partner_api.py reads
        # or writes this from a partner-facing route, so it's Sustaine-only
        # by construction, matching §10's "not self-service-raisable" call.
        self.rate_limit_per_minute = data.get("rate_limit_per_minute")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key_id": self.key_id,
            "solutions_partner_id": self.solutions_partner_id,
            "solutions_client_id": self.solutions_client_id,
            "token_hash": self.token_hash,
            "label": self.label,
            "sandbox": self.sandbox,
            "batch_enabled": self.batch_enabled,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            "active": self.active,
            "created": self.created,
            "last_used": self.last_used,
        }


class Partner:
    """
    A partner organization and its credentials. Keeps the full raw dict from
    clients_config.json and only overlays what it actually manages
    (credentials) back onto it on save — fields this module doesn't know
    about (clients, description, future additions) pass through unchanged.
    """

    def __init__(self, partner_id: str, data: Dict[str, Any]):
        self.partner_id = partner_id
        self._raw = dict(data)
        self.name = data.get("name", "")
        self.active = data.get("active", True)
        self.contact = data.get("contact", "")
        self.notes = data.get("notes", "")

        # Utility ceiling for every client nested under this partner — see
        # client_manager.resolve_utility_entitlement. Required going forward
        # (create_partner/update_partner/issue_credential all enforce
        # _has_utility_ceiling), so absence here means either pre-migration
        # data or a direct hand-edit, not a supported state.
        self.all_utilities = bool(data.get("all_utilities", False))
        self.allowed_utilities = list(data.get("allowed_utilities", []))

        self.credentials: Dict[str, PartnerCredential] = {
            cred_data["key_id"]: PartnerCredential(partner_id, cred_data["key_id"], cred_data)
            for cred_data in data.get("credentials", [])
        }

    def to_dict(self) -> Dict[str, Any]:
        merged = dict(self._raw)
        merged["name"] = self.name
        merged["active"] = self.active
        merged["contact"] = self.contact
        merged["notes"] = self.notes
        # Mutually exclusive on disk, same convention as a client entry
        # (api_server.py's create_client_admin/update_client_admin) — only
        # one of the two keys is ever present, never both.
        if self.all_utilities:
            merged["all_utilities"] = True
            merged.pop("allowed_utilities", None)
        else:
            merged.pop("all_utilities", None)
            merged["allowed_utilities"] = self.allowed_utilities
        merged["credentials"] = [cred.to_dict() for cred in self.credentials.values()]
        return merged


class PartnerManager:
    """
    Loads/saves the "partners" section of data/shared/clients_config.json and
    authenticates bearer tokens against it. Mirrors the structure of
    client_manager.ClientManager, but only ever touches credentials — never
    the clients_config.json sections client_manager.py itself owns.
    """

    def __init__(self, config_file: Optional[str] = None):
        self.config_path = (
            Path(config_file)
            if config_file
            else Path(DATA_DIR) / "shared" / "clients_config.json"
        )
        self.partners: Dict[str, Partner] = {}
        self._hash_to_credential: Dict[str, PartnerCredential] = {}
        self._load_config()

    def _load_config(self) -> None:
        if not self.config_path.exists():
            # clients_config.json is load-bearing for the whole product —
            # don't silently create a stub here. An empty partner set is a
            # safe in-memory default until the real file shows up.
            self.partners = {}
            self._hash_to_credential = {}
            return

        data = json.loads(self.config_path.read_text())
        self.partners = {
            partner_id: Partner(partner_id, partner_data)
            for partner_id, partner_data in data.get("partners", {}).items()
        }

        self._hash_to_credential = {}
        for partner in self.partners.values():
            for cred in partner.credentials.values():
                self._hash_to_credential[cred.token_hash] = cred

    def save_config(self) -> None:
        """Read-modify-write: only the "partners" key is replaced — every
        other top-level section of clients_config.json is preserved as-is,
        and within each partner, every field this module doesn't manage
        (clients, description, ...) is preserved via Partner._raw."""
        data = json.loads(self.config_path.read_text()) if self.config_path.exists() else {"version": "2.0"}
        data["partners"] = {
            partner_id: partner.to_dict()
            for partner_id, partner in self.partners.items()
        }
        self.config_path.write_text(json.dumps(data, indent=2))

    def authenticate(self, bearer_token: Optional[str]) -> Optional[PartnerCredential]:
        """Look up a credential by its bearer token. Returns None if missing,
        unknown, or the credential/partner has been deactivated.

        Reloads from disk first — this runs on every /v1/* request and then
        saves (to bump last_used), so without a fresh read it would silently
        overwrite any change made elsewhere (e.g. a client added via the
        Manage Client admin UI) with this process's stale in-memory snapshot
        from whenever it last loaded. Same reasoning applies to every other
        method below; none of them should trust self.partners across calls."""
        self._load_config()
        if not bearer_token:
            return None

        cred = self._hash_to_credential.get(_hash_token(bearer_token))
        if not cred or not cred.active:
            return None

        partner = self.partners.get(cred.partner_id)
        if not partner or not partner.active:
            return None

        cred.last_used = datetime.utcnow().isoformat()
        self.save_config()
        return cred

    def create_partner(
        self,
        partner_id: str,
        name: str,
        contact: str = "",
        notes: str = "",
        all_utilities: bool = False,
        allowed_utilities: Optional[List[str]] = None,
    ) -> Partner:
        self._load_config()
        if partner_id in self.partners:
            raise ValueError(f"Partner {partner_id} already exists")

        allowed_utilities = allowed_utilities or []
        if not _has_utility_ceiling(all_utilities, allowed_utilities):
            raise ValueError(
                "allowed_utilities must include at least one utility, or all_utilities must be true."
            )

        partner = Partner(partner_id, {
            "name": name,
            "active": True,
            "contact": contact,
            "notes": notes,
            "created": datetime.utcnow().strftime("%Y-%m-%d"),
            "credentials": [],
            "clients": {},
        })
        partner.all_utilities = all_utilities
        partner.allowed_utilities = allowed_utilities
        self.partners[partner_id] = partner
        self.save_config()
        return partner

    def get_partner(self, partner_id: str) -> Optional[Partner]:
        self._load_config()
        return self.partners.get(partner_id)

    def update_partner(
        self,
        partner_id: str,
        name: str,
        contact: str = "",
        notes: str = "",
        active: bool = True,
        all_utilities: bool = False,
        allowed_utilities: Optional[List[str]] = None,
    ) -> Partner:
        """Update a partner's own managed fields in place — name, contact,
        notes, active, utility ceiling. Doesn't touch credentials or clients
        (separate concerns: issue_credential/revoke_credential, and
        client_manager.py respectively). active=False here is the
        soft-delete path — same shape as deactivating a user or client: the
        record and everything nested under it (clients, credentials) stays,
        only active flips.

        all_utilities/allowed_utilities are required on every call, same as
        create_partner — a caller that only means to change e.g. `active`
        must still pass the partner's current ceiling through unchanged
        (see deactivate_partner_admin in api_server.py), not omit it."""
        self._load_config()
        partner = self.partners.get(partner_id)
        if not partner:
            raise ValueError(f"Partner {partner_id} not found")

        allowed_utilities = allowed_utilities or []
        if not _has_utility_ceiling(all_utilities, allowed_utilities):
            raise ValueError(
                "allowed_utilities must include at least one utility, or all_utilities must be true."
            )

        partner.name = name
        partner.contact = contact
        partner.notes = notes
        partner.active = active
        partner.all_utilities = all_utilities
        partner.allowed_utilities = allowed_utilities
        self.save_config()
        return partner

    SANDBOX_CONFIRMATION_PROMPT = (
        "Sandbox access can be abused. Are you sure that sandbox access is "
        "appropriate for this partner?"
    )

    def issue_credential(
        self,
        partner_id: str,
        label: str = "primary",
        sandbox: bool = False,
        confirm_sandbox_risk: bool = False,
        batch_enabled: bool = False,
        solutions_partner_id: Optional[str] = None,
        solutions_client_id: Optional[str] = None,
        rate_limit_per_minute: Optional[int] = None,
    ) -> tuple[PartnerCredential, str]:
        """Create a new credential for a partner. Returns (credential, plaintext_token)
        — the plaintext is returned exactly once and never stored.

        sandbox defaults to False. Granting it requires consciously passing
        confirm_sandbox_risk=True — a sandbox credential can be used to run
        real customer analyses at low, hard-to-detect volume and never show
        up as chargeable (see §10: the rate limit alone doesn't catch this;
        it's caught, if at all, by reviewing the logs this still produces).
        This is the code-level enforcement of that same confirmation step —
        whenever a partner-management UI exists, it should surface
        SANDBOX_CONFIRMATION_PROMPT verbatim before setting sandbox=True, not
        silently pass confirm_sandbox_risk=True on the caller's behalf.

        solutions_partner_id/solutions_client_id default to (this credential's
        own partner_id, "default") (see PartnerCredential) — data_store.
        load_solutions_config() falls further back to sustaine/default on its
        own if that partner has no "default" client configured, so this still
        reaches the shared baseline when there's nothing more specific to use.
        Pass both explicitly only when this credential needs to compute
        against some other partner/client's solution set entirely.

        rate_limit_per_minute overrides the sandbox/production default from
        partner_auth.py for this one credential — leave None for the default."""
        self._load_config()
        partner = self.partners.get(partner_id)
        if not partner:
            raise ValueError(f"Partner {partner_id} not found")

        # Defense-in-depth backstop, independent of create_partner/
        # update_partner's own enforcement: catches a partner that predates
        # this requirement, or one some future caller created without going
        # through either of those. A credential against a partner with no
        # real ceiling would currently resolve to zero utilities for every
        # client under it (client_manager.resolve_utility_entitlement), so
        # refuse here rather than silently issue a token that can't do
        # anything.
        if not _has_utility_ceiling(partner.all_utilities, partner.allowed_utilities):
            raise ValueError(
                f"Partner {partner_id} has no utility ceiling set (all_utilities/allowed_utilities). "
                f"Set one via Manage Partners before issuing a credential."
            )

        if sandbox and not confirm_sandbox_risk:
            raise ValueError(
                f"{self.SANDBOX_CONFIRMATION_PROMPT} Pass confirm_sandbox_risk=True "
                f"to proceed."
            )

        # sk_test_/sk_live_, same convention Stripe and most partner APIs use,
        # so which environment a token belongs to is visible at a glance
        # rather than living only in this credential's own "sandbox" field.
        # Existing credentials issued before this change keep their original
        # sk_partner_ prefix — already hashed at rest, nothing to migrate,
        # and this only affects tokens issued from here on.
        token_prefix = "sk_test_" if sandbox else "sk_live_"
        plaintext_token = token_prefix + secrets.token_urlsafe(32)
        key_id = f"{partner_id}_{secrets.token_hex(4)}"

        cred = PartnerCredential(partner_id, key_id, {
            "token_hash": _hash_token(plaintext_token),
            "label": label,
            "sandbox": sandbox,
            "batch_enabled": batch_enabled,
            "active": True,
            "created": datetime.utcnow().strftime("%Y-%m-%d"),
            "last_used": None,
            "solutions_partner_id": solutions_partner_id,
            "solutions_client_id": solutions_client_id,
            "rate_limit_per_minute": rate_limit_per_minute,
        })
        partner.credentials[key_id] = cred
        self._hash_to_credential[cred.token_hash] = cred
        self.save_config()
        return cred, plaintext_token

    def revoke_credential(self, partner_id: str, key_id: str) -> None:
        self._load_config()
        partner = self.partners.get(partner_id)
        if not partner or key_id not in partner.credentials:
            raise ValueError(f"Credential {key_id} not found for partner {partner_id}")

        partner.credentials[key_id].active = False
        self.save_config()

    def list_partners(self) -> List[Dict[str, Any]]:
        """List partners with credential metadata, never token hashes."""
        self._load_config()
        return [
            {
                "partner_id": partner_id,
                "name": partner.name,
                "active": partner.active,
                "credentials": [
                    {
                        "key_id": cred.key_id,
                        "label": cred.label,
                        "sandbox": cred.sandbox,
                        "batch_enabled": cred.batch_enabled,
                        "active": cred.active,
                        "created": cred.created,
                        "last_used": cred.last_used,
                    }
                    for cred in partner.credentials.values()
                ],
            }
            for partner_id, partner in self.partners.items()
        ]
