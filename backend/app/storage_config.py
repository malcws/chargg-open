"""
Storage Configuration and Factory
Provides easy switching between storage backends (SQLite, JSON)
"""
import os
from typing import Optional
from pathlib import Path
from dotenv import load_dotenv
from storage_adapter import StorageAdapter
from sqlite_storage import SQLiteStorageAdapter
from json_storage import JSONStorageAdapter

# Load environment variables from .env file (same as api_server.py)
env_path = Path(__file__).parent.parent.parent / '.env'
load_dotenv(dotenv_path=env_path)


# ============================================================================
# CONFIGURATION - Change this to switch storage backends
# ============================================================================

# Storage type: 'sqlite' or 'json'
# Can be overridden by environment variable: STORAGE_TYPE=json
STORAGE_TYPE = os.getenv('STORAGE_TYPE', 'sqlite').lower()

# Get DATA_DIR from environment (same logic as api_server.py)
DATA_DIR = os.getenv("DATA_DIR")

# If DATA_DIR is relative, make it absolute (matching api_server.py pattern)
if DATA_DIR and not os.path.isabs(DATA_DIR):
    BACKEND_DIR = Path(__file__).parent.absolute()  # backend/app/
    DATA_DIR = str((BACKEND_DIR / DATA_DIR).resolve())

# SQLite database path - uses DATA_DIR if available
if DATA_DIR:
    SQLITE_DB_PATH = os.getenv('SQLITE_DB_PATH', os.path.join(DATA_DIR, 'energy_analysis.db'))
    JSON_FILE_PATH = os.getenv('JSON_FILE_PATH', os.path.join(DATA_DIR, 'energy-matching-data.json'))
else:
    # Fallback if DATA_DIR not set
    SQLITE_DB_PATH = os.getenv('SQLITE_DB_PATH', 'data/energy_analysis.db')
    JSON_FILE_PATH = os.getenv('JSON_FILE_PATH', 'data/energy-matching-data.json')


# ============================================================================
# FACTORY FUNCTION - Returns the configured storage adapter
# ============================================================================

_storage_instance: Optional[StorageAdapter] = None


def get_storage() -> StorageAdapter:
    """
    Get the configured storage adapter instance (singleton pattern).
    
    Returns:
        StorageAdapter instance (SQLite or JSON based on configuration)
    
    Example:
        storage = get_storage()
        storage.save_analysis_records(records, client_id='acme-corp')
    """
    global _storage_instance
    
    if _storage_instance is None:
        if STORAGE_TYPE == 'sqlite':
            print(f"🗄️  Initializing SQLite storage: {SQLITE_DB_PATH}")
            _storage_instance = SQLiteStorageAdapter(db_path=SQLITE_DB_PATH)
        elif STORAGE_TYPE == 'json':
            print(f"📄 Initializing JSON storage: {JSON_FILE_PATH}")
            _storage_instance = JSONStorageAdapter(json_path=JSON_FILE_PATH)
        else:
            raise ValueError(f"Invalid STORAGE_TYPE: {STORAGE_TYPE}. Must be 'sqlite' or 'json'")
        
        # Health check
        if not _storage_instance.health_check():
            raise RuntimeError(f"Storage health check failed for {STORAGE_TYPE}")
        
        print(f"✅ Storage ready: {STORAGE_TYPE.upper()}")
    
    return _storage_instance


def reset_storage():
    """
    Reset storage instance (useful for testing or switching backends at runtime).
    """
    global _storage_instance
    _storage_instance = None


# ============================================================================
# MIGRATION HELPER - Copy data from JSON to SQLite
# ============================================================================

def migrate_json_to_sqlite(
    json_path: str = JSON_FILE_PATH,
    sqlite_path: str = SQLITE_DB_PATH
) -> int:
    """
    One-time migration: Copy all data from JSON file to SQLite database.
    
    Args:
        json_path: Path to source JSON file
        sqlite_path: Path to target SQLite database
        
    Returns:
        Number of records migrated
        
    Example:
        # Run once to migrate existing data
        count = migrate_json_to_sqlite()
        print(f"Migrated {count} records from JSON to SQLite")
    """
    print(f"🔄 Migrating data from JSON to SQLite...")
    print(f"   Source: {json_path}")
    print(f"   Target: {sqlite_path}")
    
    # Create adapters
    json_adapter = JSONStorageAdapter(json_path=json_path)
    sqlite_adapter = SQLiteStorageAdapter(db_path=sqlite_path)
    
    # Get all records from JSON
    records = json_adapter.get_all_records()
    
    if not records:
        print("⚠️  No records found in JSON file")
        return 0
    
    print(f"   Found {len(records)} records in JSON")
    
    # Group by client_id and save
    from collections import defaultdict
    by_client = defaultdict(list)
    
    for record in records:
        client_id = record.get('client_id', 'default')
        by_client[client_id].append(record)
    
    total_migrated = 0
    for client_id, client_records in by_client.items():
        sqlite_adapter.save_analysis_records(client_records, client_id=client_id)
        total_migrated += len(client_records)
        print(f"   ✓ Migrated {len(client_records)} records for client: {client_id}")
    
    print(f"✅ Migration complete: {total_migrated} records")
    return total_migrated


# ============================================================================
# USAGE EXAMPLES
# ============================================================================

if __name__ == '__main__':
    """
    Test storage adapters and run migration if needed
    """
    print("\n" + "="*60)
    print("STORAGE ADAPTER TEST")
    print("="*60 + "\n")
    
    # Get configured storage
    storage = get_storage()
    
    # Test health check
    if storage.health_check():
        print("✅ Storage is healthy")
    else:
        print("❌ Storage health check failed")
    
    # Show record count
    count = storage.get_record_count()
    print(f"📊 Total records in storage: {count}")
    
    # If SQLite is selected and JSON file exists, offer migration
    if STORAGE_TYPE == 'sqlite' and os.path.exists(JSON_FILE_PATH):
        json_adapter = JSONStorageAdapter(json_path=JSON_FILE_PATH)
        json_count = json_adapter.get_record_count()
        
        if json_count > 0 and count == 0:
            print(f"\n⚠️  Found {json_count} records in JSON but SQLite is empty")
            response = input("Would you like to migrate JSON data to SQLite? (y/n): ")
            if response.lower() == 'y':
                migrated = migrate_json_to_sqlite()
                print(f"\n✅ Migrated {migrated} records successfully!")
    
    print("\n" + "="*60)
