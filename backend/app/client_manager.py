"""
Client authentication and authorization management.
Handles API key validation and utility access control.
"""

from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime
import json
import secrets
import hashlib
import os


def _resolve_data_dir() -> Path:
    """Resolve DATA_DIR the same way api_server.py does: env var, else project-relative fallback."""
    from dotenv import load_dotenv

    env_path = Path(__file__).parent.parent.parent / '.env'
    load_dotenv(dotenv_path=env_path)

    data_dir = os.getenv("DATA_DIR") or "../../data"
    if not os.path.isabs(data_dir):
        backend_dir = Path(__file__).parent.absolute()
        data_dir = str((backend_dir / data_dir).resolve())
    return Path(data_dir)


def resolve_utility_entitlement(partner_id: str, client_id: str) -> Tuple[bool, List[str]]:
    """
    Effective utility entitlement for (partner_id, client_id), reading
    clients_config.json directly. Single source of truth used both by
    ClientConfig (internal users, below) and by partner_api.py (external
    partner credentials) so the ceiling logic below exists in exactly one
    place.

    Fail-closed at both levels: a client with no entry (falls back to
    "default"), or an empty allowed_utilities with no explicit all_utilities,
    gets zero utilities — not all of them. Same rule for the partner.
    Neither level has an implicit "absent means permissive" case anymore —
    every partner is required to carry an explicit all_utilities/
    allowed_utilities choice as of the partner-admin screen enforcing it (see
    PartnerManager.create_partner/update_partner/issue_credential); the one
    pre-existing partner missing it ("sustaine") was migrated to an explicit
    all_utilities: true on 2026-11-02 before this fail-closed behavior shipped,
    preserving its real effective access exactly.

    Partner-level ceiling: a partner's own all_utilities/allowed_utilities
    (siblings of its "clients" dict) bound every client nested under it, even
    one that itself claims all_utilities.
    """
    try:
        clients_path = _resolve_data_dir() / "shared" / "clients_config.json"
        if not clients_path.exists():
            return False, []

        data = json.loads(clients_path.read_text())
        partner_data = data.get("partners", {}).get(partner_id, {})
        clients = partner_data.get("clients", {})

        client_data = clients.get(client_id)
        if client_data is None:
            client_data = clients.get("default", {})

        client_all = bool(client_data.get("all_utilities"))
        client_list = list(client_data.get("allowed_utilities", []))

        partner_all = bool(partner_data.get("all_utilities"))
        partner_list = list(partner_data.get("allowed_utilities", []))

        if partner_all:
            return client_all, client_list
        if client_all:
            return False, partner_list
        return False, sorted(set(client_list) & set(partner_list))
    except Exception as e:
        print(f"Warning: Could not resolve utility entitlement for partner={partner_id} client={client_id}: {e}")
        return False, []


class ClientConfig:
    """Represents a single user account's configuration"""

    def __init__(self, user_id: str, config_data: Dict[str, Any]):
        self.user_id = user_id
        self.api_key = config_data.get("api_key", "")
        self.username = config_data.get("username", "")  # NEW
        self.password_hash = config_data.get("password_hash", "")  # NEW
        self.name = config_data.get("name", "")
        self.email = config_data.get("email", "")
        self.tier = config_data.get("tier", "user")
        self.client_scope = config_data.get("client_scope", "")
        self.access_scope = config_data.get("access_scope") or "residential"  # residential | business | both
        self.active = config_data.get("active", True)
        self.created = config_data.get("created", "")
        self.notes = config_data.get("notes", "")

        # Almost every internal user resolves under the "sustaine" partner
        # (chargg.org's own product and its resold/white-label clients) —
        # this is the default when the field is absent. A partner_admin (or
        # any future non-"sustaine"-scoped human user) carries an explicit
        # partner_id instead, set at creation/update time by
        # create_user_admin/update_user_admin. A partner API credential (see
        # partner_manager.py) is a wholly separate mechanism and never
        # touches ClientConfig at all.
        self.partner_id = config_data.get("partner_id") or "sustaine"

        # Load client-specific settings (allowed_utilities / all_utilities)
        self.all_utilities = False
        self.allowed_utilities = self._load_client_utilities()

    def _load_client_utilities(self) -> List[str]:
        """Resolve allowed utilities for (self.partner_id, self.client_scope),
        including any partner-level ceiling — see resolve_utility_entitlement.

        The only way to get blanket access with no client_scope at all is
        superadmin, which is a role-based fact, not a config omission.
        """
        if not self.client_scope:
            self.all_utilities = True  # superadmin / no client scope = sees everything, by role
            return []

        all_utilities, allowed = resolve_utility_entitlement(self.partner_id, self.client_scope)
        self.all_utilities = all_utilities
        print(
            f"[ClientConfig] Resolved entitlement for {self.client_scope} "
            f"(partner={self.partner_id}): all_utilities={all_utilities}, allowed={allowed}"
        )
        return allowed

    def is_utility_allowed(self, utility: str) -> bool:
        """Check if a utility is allowed for this user"""
        if self.all_utilities:
            return True
        return utility in self.allowed_utilities

    def is_segment_allowed(self, segment: Optional[str]) -> bool:
        """Check if a residential/business rate-class segment is allowed
        under this user's access_scope. Mirrors is_utility_allowed but for
        the residential/business split rather than the utility allowlist.

        superadmin/partner_admin are exempt, same as auth-core.js's
        hasScopeAccess on the frontend. An unresolved segment (legacy
        tariff data missing the field) is allowed through rather than
        blocked, so this never breaks a rate class that predates segment
        tagging."""
        if self.tier in ("superadmin", "partner_admin"):
            return True
        if segment is None:
            return True
        if self.access_scope == "both":
            return True
        return segment == self.access_scope

    def verify_password(self, password: str) -> bool:
        """Verify a password against the stored hash"""
        if not self.password_hash:
            return False
        return self.password_hash == self._hash_password(password)

    @staticmethod
    def _hash_password(password: str) -> str:
        """Hash a password using SHA-256"""
        return hashlib.sha256(password.encode()).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization"""
        return {
            "api_key": self.api_key,
            "username": self.username,
            "password_hash": self.password_hash,
            "name": self.name,
            "email": self.email,
            "tier": self.tier,
            "client_scope": self.client_scope,
            "partner_id": self.partner_id,
            "access_scope": self.access_scope,
            "active": self.active,
            "created": self.created,
            "notes": self.notes
        }


class ClientManager:
    """
    Manages user accounts, API keys, and access control.
    """

    def __init__(self, config_file: Optional[str] = None):
        self.config_path = Path(config_file) if config_file else _resolve_data_dir() / "shared" / "users_config.json"
        self.users: Dict[str, ClientConfig] = {}
        self.api_key_to_user: Dict[str, str] = {}
        self.username_to_user: Dict[str, str] = {}  # NEW

        print(f"[ClientManager] Loading users from: {self.config_path}")
        self._load_config()

    def _load_config(self) -> None:
        """Load user configuration from JSON file"""
        if not self.config_path.exists():
            print(f"[ClientManager] Config not found, creating default: {self.config_path}")
            self._create_default_config()
            return

        try:
            data = json.loads(self.config_path.read_text())
            users_data = data.get("users", {})

            for user_id, config_data in users_data.items():
                user_config = ClientConfig(user_id, config_data)
                self.users[user_id] = user_config

                # Add to API key lookup (skip empty keys)
                if user_config.api_key:
                    self.api_key_to_user[user_config.api_key] = user_id

                # Add to username lookup
                if user_config.username:
                    self.username_to_user[user_config.username] = user_id

            print(f"[ClientManager] Loaded {len(self.users)} users")

        except Exception as e:
            print(f"[ClientManager] Error loading config: {e}")
            import traceback
            traceback.print_exc()
            self._create_default_config()

    def _create_default_config(self) -> None:
        """Create a default configuration file for local development"""
        default_config = {
            "version": "1.0",
            "users": {
                "dev_local": {
                    "api_key": "",
                    "username": "",
                    "password_hash": "",
                    "name": "Local Development",
                    "email": "",
                    "tier": "superadmin",
                    "client_scope": "",
                    "active": True,
                    "created": "2025-01-01",
                    "notes": "Default account for local development. No API key required."
                }
            }
        }

        self.config_path.write_text(json.dumps(default_config, indent=2))
        self._load_config()
        print("[ClientManager] Created default user configuration")

    def save_config(self) -> None:
        """Save current configuration to file"""
        data = {
            "version": "1.0",
            "users": {
                user_id: config.to_dict()
                for user_id, config in self.users.items()
            }
        }
        self.config_path.write_text(json.dumps(data, indent=2))

    def authenticate(self, api_key: Optional[str]) -> Optional[ClientConfig]:
        """
        Authenticate a request using an API key.
        Returns ClientConfig if valid, None if invalid.

        If no API key provided, returns dev_local user for local development.
        """
        # No API key - use dev_local for local development
        if not api_key:
            dev_user = self.users.get("dev_local")
            if dev_user:
                return dev_user
            return None

        # Look up user by API key
        user_id = self.api_key_to_user.get(api_key)
        if not user_id:
            print(f"[ClientManager] Authentication failed: API key not found")
            return None

        user = self.users.get(user_id)

        # Check if user is active
        if user and not user.active:
            print(f"[ClientManager] Authentication failed: User {user_id} is inactive")
            return None

        if user:
            print(f"[ClientManager] Authenticated: {user.name} ({user.tier})")

        return user

    def authenticate_with_password(self, username: str, password: str) -> Optional[ClientConfig]:
        """
        Authenticate using username and password.
        Returns ClientConfig if valid, None if invalid.
        """
        # Look up user by username
        user_id = self.username_to_user.get(username)
        if not user_id:
            print(f"[ClientManager] Login failed: Username not found")
            return None

        user = self.users.get(user_id)
        if not user:
            return None

        # Check if user is active
        if not user.active:
            print(f"[ClientManager] Login failed: User {user_id} is inactive")
            return None

        # Verify password
        if not user.verify_password(password):
            print(f"[ClientManager] Login failed: Invalid password for {username}")
            return None

        print(f"[ClientManager] Login successful: {user.name} ({user.tier})")
        return user

    def authorize_utility(self, client: ClientConfig, utility: str) -> bool:
        """Check if a user is authorized to access a specific utility"""
        return client.is_utility_allowed(utility)

    def generate_api_key(self, prefix: str = "sk_test") -> str:
        """Generate a secure random API key"""
        random_part = secrets.token_urlsafe(32)
        return f"{prefix}_{random_part}"

    def create_user(
        self,
        user_id: str,
        name: str,
        username: str,
        password: str,
        tier: str = "user",
        client_scope: str = "",
        email: str = "",
        notes: str = "",
        access_scope: str = "residential",
        partner_id: str = "sustaine",
    ) -> ClientConfig:
        """Create a new user with generated API key"""
        if user_id in self.users:
            raise ValueError(f"User {user_id} already exists")

        if username in self.username_to_user:
            raise ValueError(f"Username {username} already exists")

        api_key = self.generate_api_key()

        config_data = {
            "api_key": api_key,
            "username": username,
            "password_hash": ClientConfig._hash_password(password),
            "name": name,
            "email": email,
            "tier": tier,
            "client_scope": client_scope,
            "partner_id": partner_id or "sustaine",
            "access_scope": access_scope,
            "active": True,
            "created": datetime.utcnow().strftime("%Y-%m-%d"),
            "notes": notes
        }

        user = ClientConfig(user_id, config_data)
        self.users[user_id] = user
        self.api_key_to_user[api_key] = user_id
        self.username_to_user[username] = user_id

        self.save_config()
        print(f"[ClientManager] Created user: {user_id}")
        return user

    def update_user(
        self,
        user_id: str,
        name: str,
        tier: str,
        client_scope: str,
        access_scope: str,
        notes: str,
        password: Optional[str] = None,
        partner_id: Optional[str] = None,
        active: Optional[bool] = None,
    ) -> ClientConfig:
        """Update an existing user in place. Password is left unchanged if None/blank.
        partner_id and active are left unchanged if None (callers that don't
        manage those, i.e. nothing yet outside create_user_admin/
        update_user_admin, can omit them safely)."""
        if user_id not in self.users:
            raise ValueError(f"User {user_id} not found")

        user = self.users[user_id]
        user.name = name
        user.tier = tier
        user.client_scope = client_scope
        if partner_id is not None:
            user.partner_id = partner_id or "sustaine"
        user.access_scope = access_scope
        user.notes = notes
        user.allowed_utilities = user._load_client_utilities()
        if active is not None:
            user.active = active

        if password:
            user.password_hash = ClientConfig._hash_password(password)

        self.save_config()
        print(f"[ClientManager] Updated user: {user_id}")
        return user

    def deactivate_user(self, user_id: str) -> None:
        """
        Deactivate a user rather than deleting their record. authenticate()
        already checks .active on every request, so this blocks both fresh
        logins and any API key already issued to them, immediately.
        """
        if user_id not in self.users:
            raise ValueError(f"User {user_id} not found")

        self.users[user_id].active = False
        self.save_config()
        print(f"[ClientManager] Deactivated user: {user_id}")

    def list_users(self) -> List[Dict[str, Any]]:
        """List all users with their configurations (excluding API keys and passwords)"""
        return [
            {
                "user_id": user_id,
                "username": config.username,
                "name": config.name,
                "email": config.email,
                "tier": config.tier,
                "client_scope": config.client_scope,
                "active": config.active,
                "created": config.created
            }
            for user_id, config in self.users.items()
        ]

    def get_user_by_id(self, user_id: str) -> Optional[ClientConfig]:
        """Get a user by their ID"""
        return self.users.get(user_id)

    def register_free_user(self, user_id: str, config_data: dict) -> ClientConfig:
        """
        Register a newly-created free user into memory immediately,
        without requiring a full server restart.
        Called by verify_token after writing to users_config.json.
        """
        user = ClientConfig(user_id, config_data)
        self.users[user_id] = user

        if user.api_key:
            self.api_key_to_user[user.api_key] = user_id

        if user.username:
            self.username_to_user[user.username] = user_id

        print(f"[ClientManager] Registered free user in memory: {user_id}")
        return user