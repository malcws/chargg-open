#!/usr/bin/env python3
"""
Setup script for creating a new client in the system.
Creates directory structure, copies default configs, and registers client. Here is the terminal command:
Note that the utility names MUST MATCH tariff_library.json utilities!
    python setup_new_client.py acme_energy "ACME Energy Corp" \
      --utilities "PSE&G (NJ)" "Eversource (MA) – Western MA" "ComEd" \
      --contact "gillian.doe@acme.com" \
      --admin-username "gillian.doe" \
      --admin-password "passwordG" \
      --admin-name "Gillian Doe"
"""

import json
import shutil
from pathlib import Path
from datetime import datetime
import argparse
import sys


def load_json(filepath):
    """Load JSON file"""
    with open(filepath, 'r') as f:
        return json.load(f)


def save_json(filepath, data):
    """Save JSON file with pretty formatting"""
    with open(filepath, 'w') as f:
        json.dump(data, f, indent=2)


def setup_new_client(
        client_id: str,
        client_name: str,
        allowed_utilities: list,
        contact_email: str = "",
        admin_username: str = "",
        admin_password: str = "",
        admin_name: str = "",
        baseline_client: str = "default"
):
    """
    Set up a new client in the system

    Args:
        client_id: Unique identifier (e.g., 'acme_energy')
        client_name: Display name (e.g., 'ACME Energy Corp')
        allowed_utilities: List of utility names - MUST MATCH tariff_library.json utilities
        contact_email: Client contact email
        admin_username: Username for client admin account
        admin_password: Password for client admin
        admin_name: Full name for client admin
        baseline_client: Source client to copy configs from (default: 'default')
    """

    print(f"\n🚀 Setting up new client: {client_name} ({client_id})")
    print("=" * 60)

    # Paths
    baseline_path = Path(f"data/clients/{baseline_client}")
    new_client_path = Path(f"data/clients/{client_id}")
    clients_config_path = Path("clients_config.json")
    users_config_path = Path("users_config.json")

    # Step 1: Validate baseline exists
    if not baseline_path.exists():
        print(f"❌ Error: Baseline client '{baseline_client}' not found at {baseline_path}")
        return False

    # Step 2: Check if client already exists
    if new_client_path.exists():
        print(f"❌ Error: Client '{client_id}' already exists at {new_client_path}")
        return False

    # Step 3: Create client directory
    print(f"\n📁 Creating directory: {new_client_path}")
    new_client_path.mkdir(parents=True, exist_ok=True)

    # Step 4: Copy baseline configuration files ONLY
    # DO NOT copy runtime data files (quote-requests.json, energy-matching-data.json)
    config_files_to_copy = [
        "solution-questions.json",
        "solutions_config.json"
    ]

    print(f"📋 Copying configuration files from '{baseline_client}'...")
    files_copied = []
    for filename in config_files_to_copy:
        source_file = baseline_path / filename
        dest_file = new_client_path / filename

        if source_file.exists():
            shutil.copy2(source_file, dest_file)
            files_copied.append(filename)
            print(f"   ✓ {filename}")
        else:
            print(f"   ⚠️  Warning: {filename} not found in baseline")

    if not files_copied:
        print("   ❌ Error: No configuration files were copied")

    # Step 5: Register client in clients_config.json
    print(f"\n🔧 Registering client in {clients_config_path}...")
    if clients_config_path.exists():
        clients_config = load_json(clients_config_path)
    else:
        clients_config = {"version": "1.0", "clients": {}}

    if client_id in clients_config.get("clients", {}):
        print(f"   ⚠️  Client '{client_id}' already registered, skipping")
    else:
        clients_config["clients"][client_id] = {
            "name": client_name,
            "description": f"Client configuration for {client_name}",
            "allowed_utilities": allowed_utilities,
            "created": datetime.now().strftime("%Y-%m-%d"),
            "contact": contact_email
        }
        save_json(clients_config_path, clients_config)
        print(f"   ✓ Registered in clients_config.json")

    # Step 6: Create admin user if credentials provided
    if admin_username and admin_password:
        print(f"\n👤 Creating admin user: {admin_username}...")

        if not users_config_path.exists():
            users_config = {"version": "1.0", "users": {}}
        else:
            users_config = load_json(users_config_path)

        # Generate API key
        import secrets
        api_key = f"sk_test_{secrets.token_urlsafe(32)}"

        # Hash password
        import hashlib
        password_hash = hashlib.sha256(admin_password.encode()).hexdigest()

        # Create user entry
        user_id = contact_email or f"{admin_username}@{client_id}.com"

        if user_id in users_config.get("users", {}):
            print(f"   ⚠️  User '{user_id}' already exists, skipping")
        else:
            users_config["users"][user_id] = {
                "api_key": api_key,
                "username": admin_username,
                "password_hash": password_hash,
                "name": admin_name or admin_username,
                "email": user_id,
                "tier": "client_admin",
                "client_scope": client_id,
                "active": True,
                "created": datetime.now().strftime("%Y-%m-%d"),
                "notes": f"Client admin for {client_name}"
            }
            save_json(users_config_path, users_config)
            print(f"   ✓ Created admin user")
            print(f"   📧 Email: {user_id}")
            print(f"   🔑 API Key: {api_key}")

    # Step 7: Summary
    print("\n" + "=" * 60)
    print("✅ Client setup complete!")
    print("=" * 60)
    print(f"Client ID: {client_id}")
    print(f"Client Name: {client_name}")
    print(f"Directory: {new_client_path}")
    print(f"Files copied: {len(files_copied)}")
    if admin_username:
        print(f"Admin user: {admin_username}")
    print("\n🔄 Restart your server to load the new client configuration.\n")

    return True


def main():
    parser = argparse.ArgumentParser(
        description="Set up a new client in the Energy Solutions Platform"
    )
    parser.add_argument("client_id", help="Unique client identifier (e.g., 'acme_energy')")
    parser.add_argument("client_name", help="Display name (e.g., 'ACME Energy Corp')")
    parser.add_argument("--utilities", nargs="+", default=[],
                        help="Allowed utilities (space-separated)")
    parser.add_argument("--contact", default="", help="Contact email")
    parser.add_argument("--admin-username", default="", help="Admin username for login")
    parser.add_argument("--admin-password", default="", help="Admin password")
    parser.add_argument("--admin-name", default="", help="Admin full name")
    parser.add_argument("--baseline", default="default",
                        help="Baseline client to copy from (default: 'default')")

    args = parser.parse_args()

    # Validation
    if not args.client_id or not args.client_name:
        print("❌ Error: client_id and client_name are required")
        parser.print_help()
        sys.exit(1)

    # Warning if no admin user
    if not args.admin_username:
        print("⚠️  Warning: No admin user will be created. Add --admin-username to create one.")
        response = input("Continue anyway? (y/n): ")
        if response.lower() != 'y':
            print("Cancelled.")
            sys.exit(0)

    # Run setup
    success = setup_new_client(
        client_id=args.client_id,
        client_name=args.client_name,
        allowed_utilities=args.utilities,
        contact_email=args.contact,
        admin_username=args.admin_username,
        admin_password=args.admin_password,
        admin_name=args.admin_name,
        baseline_client=args.baseline
    )

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()