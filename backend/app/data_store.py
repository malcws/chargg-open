"""
Multi-tenant data abstraction layer for energy analysis application.
Handles client-specific and shared data file operations.
"""

from pathlib import Path
from typing import Dict, Any, Optional
import json
from datetime import datetime

from github_backup import schedule_backup, describe_tariff_changes


class DataStore:
    """
    Manages file operations with client-specific and shared data separation.
    
    File structure:
    data/
      shared/
        tariff_library.json
        incentives_config.json
      clients/
        client1/
          energy-matching-data.json NO--changed to SQLite database FEB 2026
          quote-requests.json
          solution-questions.json
          solutions_config.json
        client2/
          ...
        default/  (for local development)
          ...
    """
    
    # Internal users (and anything else that doesn't name a partner
    # explicitly) resolve under this partner — chargg.org's own product and
    # its resold/white-label clients. Mirrors client_manager.py's default.
    DEFAULT_PARTNER_ID = "sustaine"

    def __init__(self, base_path: str = "data"):
        self.base_path = Path(base_path)
        self.shared_path = self.base_path / "shared"
        self.clients_path = self.base_path / "clients"

        # Ensure directory structure exists
        self._ensure_directories()

    def _ensure_directories(self):
        """Create necessary directory structure if it doesn't exist"""
        self.shared_path.mkdir(parents=True, exist_ok=True)
        self.clients_path.mkdir(parents=True, exist_ok=True)

        # Create default client directory for local development
        default_client = self.clients_path / self.DEFAULT_PARTNER_ID / "default"
        default_client.mkdir(parents=True, exist_ok=True)

    def _get_client_path(self, client_id: str, partner_id: str = DEFAULT_PARTNER_ID) -> Path:
        """Get the directory path for a specific client, nested under its owning partner."""
        client_path = self.clients_path / partner_id / client_id
        client_path.mkdir(parents=True, exist_ok=True)
        return client_path
    
    # ============ SHARED DATA METHODS ============
    
    def load_tariff_library(self) -> Dict[str, Any]:
        """Load shared tariff library"""
        file_path = self.shared_path / "tariff_library.json"
        if file_path.exists():
            return json.loads(file_path.read_text())
        return {"version": "2025-01-01", "rate_classes": []}
    
    def save_tariff_library(self, data: Dict[str, Any]) -> None:
        """Save shared tariff library, then back it up to GitHub in the background"""
        file_path = self.shared_path / "tariff_library.json"
        try:
            old = json.loads(file_path.read_text()) if file_path.exists() else {}
        except Exception:
            old = {}
        file_path.write_text(json.dumps(data, indent=2))
        schedule_backup(self.shared_path, describe_tariff_changes(old, data))
    
    def load_utilities_config(self) -> Dict[str, Any]:
        """Load shared utilities configuration (utilities.json)"""
        file_path = self.shared_path / "utilities.json"
        if file_path.exists():
            return json.loads(file_path.read_text())
        return {"utilities": {}, "metadata": {}}

    def save_utilities_config(self, data: Dict[str, Any]) -> None:
        """Save shared utilities configuration"""
        file_path = self.shared_path / "utilities.json"
        if file_path.exists():
            backup_path = file_path.with_suffix('.backup.json')
            backup_path.write_text(file_path.read_text())
        file_path.write_text(json.dumps(data, indent=2))
        schedule_backup(self.shared_path, "Utilities config: saved from admin UI")

    def load_incentives(self) -> Dict[str, Any]:
        """Load shared incentives configuration"""
        file_path = self.shared_path / "incentives_config.json"
        if file_path.exists():
            return json.loads(file_path.read_text())
        return {"version": "1.0", "incentives": {}}
    
    def save_incentives(self, data: Dict[str, Any]) -> None:
        """Save shared incentives configuration"""
        file_path = self.shared_path / "incentives_config.json"
        file_path.write_text(json.dumps(data, indent=2))
        schedule_backup(self.shared_path, "Incentives config: saved from admin UI")
    
    # ============ CLIENT-SPECIFIC DATA METHODS ============
    
    def load_solutions_config(self, client_id: str, partner_id: str = DEFAULT_PARTNER_ID) -> Dict[str, Any]:
        """Load client-specific solutions configuration.

        Three-level fallback, each step a plain file-existence check — no
        config field anywhere declares any of this, it's purely "does this
        file exist":
          1. This client's own solutions_config.json.
          2. This partner's "default" client's file.
          3. The shared sustaine/default catalog — the global floor every
             partner implicitly inherits until it sets up a "default" client
             of its own. Needed because PartnerManager.create_partner()
             starts a brand-new partner with an empty "clients" dict (see
             its own docstring) — without this, a credential pointing at
             that partner's unconfigured "default" client would silently
             evaluate against zero solutions rather than the shared catalog.

        Deliberately solutions-only — client_manager.resolve_utility_entitlement
        has no equivalent cross-partner fallback, and shouldn't: utility
        access is required to be an explicit per-partner/per-client choice
        now (PartnerManager.create_partner/update_partner/issue_credential),
        with no implicit "borrow from sustaine" rung. Solutions were never
        part of that ceiling requirement — this just closes the gap in the
        inheritance chain it already had.
        """
        file_path = self._get_client_path(client_id, partner_id) / "solutions_config.json"
        if file_path.exists():
            return json.loads(file_path.read_text())

        if client_id != "default":
            default_path = self._get_client_path("default", partner_id) / "solutions_config.json"
            if default_path.exists():
                return json.loads(default_path.read_text())

        if partner_id != self.DEFAULT_PARTNER_ID or client_id != "default":
            sustaine_default_path = self._get_client_path("default", self.DEFAULT_PARTNER_ID) / "solutions_config.json"
            if sustaine_default_path.exists():
                return json.loads(sustaine_default_path.read_text())

        # Return default structure
        return {
            "version": "1.0",
            "solutions": {}
        }

    def save_solutions_config(self, client_id: str, data: Dict[str, Any], partner_id: str = DEFAULT_PARTNER_ID) -> None:
        """Save client-specific solutions configuration"""
        file_path = self._get_client_path(client_id, partner_id) / "solutions_config.json"
        
        # Create backup before saving
        if file_path.exists():
            backup_path = file_path.with_suffix('.backup.json')
            backup_path.write_text(file_path.read_text())
        
        file_path.write_text(json.dumps(data, indent=2))

    def load_solution_questions(self, client_id: str, partner_id: str = DEFAULT_PARTNER_ID) -> Dict[str, Any]:
        """Load client-specific solution questions.

        Same three-level fallback as load_solutions_config(), and for the
        same reason — this used to hardcode "sustaine" regardless of
        partner_id (no such parameter existed at all), which was harmless
        only as long as nothing but a "sustaine"-nested client ever reached
        it. Now that partner_admin can target any client under their own
        partner (see _resolve_questions_client_id in api_server.py), that
        stopped being true: a partner_admin editing their own non-"sustaine"
        client's questions would otherwise have silently read/written
        "sustaine"'s file instead:
          1. This client's own solution-questions.json.
          2. This partner's "default" client's file.
          3. sustaine's "default" file — the global floor.
        """
        file_path = self._get_client_path(client_id, partner_id) / "solution-questions.json"
        if file_path.exists():
            return json.loads(file_path.read_text())

        if client_id != "default":
            default_path = self._get_client_path("default", partner_id) / "solution-questions.json"
            if default_path.exists():
                return json.loads(default_path.read_text())

        if partner_id != self.DEFAULT_PARTNER_ID or client_id != "default":
            sustaine_default_path = self._get_client_path("default", self.DEFAULT_PARTNER_ID) / "solution-questions.json"
            if sustaine_default_path.exists():
                return json.loads(sustaine_default_path.read_text())

        return {}

    def save_solution_questions(self, client_id: str, data: Dict[str, Any], partner_id: str = DEFAULT_PARTNER_ID) -> None:
        """Save client-specific solution questions"""
        file_path = self._get_client_path(client_id, partner_id) / "solution-questions.json"

        # Create backup before saving
        if file_path.exists():
            backup_path = file_path.with_suffix('.backup.json')
            backup_path.write_text(file_path.read_text())

        file_path.write_text(json.dumps(data, indent=2))

    LOGO_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")

    def find_client_logo(self, client_id: str, partner_id: str = DEFAULT_PARTNER_ID) -> Optional[Path]:
        """The uploaded logo file for this exact client, if one exists —
        no fallback to any other client, partner, or a default image.
        Lives alongside this client's own solutions_config.json/
        solution-questions.json in its own persistent directory —
        deliberately not in frontend/, which is the git-tracked static
        bundle and gets overwritten on every deploy, and not in a shared
        pool keyed by some invented partner+client naming scheme: this is
        client-specific data, and data/clients/<partner_id>/<client_id>/
        already exists as exactly that client's own directory."""
        client_dir = self._get_client_path(client_id, partner_id)
        for ext in self.LOGO_EXTENSIONS:
            candidate = client_dir / f"logo{ext}"
            if candidate.exists():
                return candidate
        return None

    def save_client_logo(self, client_id: str, partner_id: str, extension: str, content: bytes) -> Path:
        """Save an uploaded logo, replacing any existing one for this
        client — including a stale file under a different extension
        (e.g. a client re-uploading as .jpg after an earlier .png)."""
        client_dir = self._get_client_path(client_id, partner_id)
        for ext in self.LOGO_EXTENSIONS:
            stale = client_dir / f"logo{ext}"
            if stale.exists():
                stale.unlink()
        path = client_dir / f"logo{extension}"
        path.write_bytes(content)
        return path

    def load_quotes(self, client_id: str = "default") -> dict:
        """Load quotes for a specific client"""
        quotes_file = self._get_client_path(client_id) / "quotes.json"

        if not quotes_file.exists():
            return {"quote_requests": []}

        try:
            return json.loads(quotes_file.read_text())
        except Exception as e:
            print(f"Error loading quotes for {client_id}: {e}")
            return {"quote_requests": []}

    def save_quotes(self, client_id: str, quotes_data: dict) -> None:
        """Save quotes for a specific client"""
        quotes_file = self._get_client_path(client_id) / "quotes.json"
        quotes_file.write_text(json.dumps(quotes_data, indent=2))
    def load_quote_requests(self, client_id: str) -> Dict[str, Any]:
        """Load client-specific quote requests"""
        file_path = self._get_client_path(client_id) / "quote-requests.json"
        if file_path.exists():
            return json.loads(file_path.read_text())
        return {"quote_requests": []}
    
    def save_quote_requests(self, client_id: str, data: Dict[str, Any]) -> None:
        """Save client-specific quote requests"""
        file_path = self._get_client_path(client_id) / "quote-requests.json"
        file_path.write_text(json.dumps(data, indent=2))


    def load_analysis_data(self, client_id: str) -> Dict[str, Any]:
        """Load client-specific analysis data"""
        file_path = self._get_client_path(client_id) / "energy-matching-data.json"
        if file_path.exists():
            return json.loads(file_path.read_text())
        
        return {
            "created": datetime.now().isoformat(),
            "last_updated": datetime.now().isoformat(),
            "total_records": 0,
            "analysis_records": []
        }
    
    def save_analysis_data(self, client_id: str, data: Dict[str, Any]) -> None:
        """Save client-specific analysis data"""
        file_path = self._get_client_path(client_id) / "energy-matching-data.json"
        data["last_updated"] = datetime.now().isoformat()
        file_path.write_text(json.dumps(data, indent=2))
    
    # ============ UTILITY METHODS ============
    
    def client_exists(self, client_id: str) -> bool:
        """Check if client directory exists"""
        return (self.clients_path / client_id).exists()
    
    def create_client(self, client_id: str) -> None:
        """Create a new client directory with default files"""
        client_path = self._get_client_path(client_id)
        
        # Create default files
        default_files = {
            "solutions_config.json": {"version": "1.0", "solutions": {}},
            "solution-questions.json": {
                "Peak Management": [],
                "Solar": [],
                "Storage": [],
                "CHP (Cogen)": [],
                "Efficiency - HVAC": [],
                "Efficiency - LEDs": [],
                "Community Solar": []
            },
            "quote-requests.json": {"quote_requests": []},
            "energy-matching-data.json": {
                "created": datetime.now().isoformat(),
                "last_updated": datetime.now().isoformat(),
                "total_records": 0,
                "analysis_records": []
            }
        }
        
        for filename, content in default_files.items():
            file_path = client_path / filename
            if not file_path.exists():
                file_path.write_text(json.dumps(content, indent=2))
    
    def list_clients(self) -> list:
        """List all client IDs"""
        if not self.clients_path.exists():
            return []
        return [d.name for d in self.clients_path.iterdir() if d.is_dir()]
    
    def get_client_info(self, client_id: str) -> Dict[str, Any]:
        """Get information about a client's data"""
        if not self.client_exists(client_id):
            return {"exists": False}
        
        client_path = self._get_client_path(client_id)
        
        return {
            "exists": True,
            "client_id": client_id,
            "path": str(client_path),
            "files": [f.name for f in client_path.iterdir() if f.is_file()]
        }
