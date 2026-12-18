from pathlib import Path
import shutil
from data_store import DataStore


def migrate_existing_data():
    """Migrate existing JSON files to new multi-tenant structure"""

    ds = DataStore()
    default_client = "default"

    # Create default client directory
    ds.create_client(default_client)

    # Files to migrate (old path -> method to use)
    migrations = {
        "tariff_library.json": ("shared", "tariff_library.json"),
        "incentives_config.json": ("shared", "incentives_config.json"),
        "solutions_config.json": ("client", "solutions_config.json"),
        "solution-questions.json": ("client", "solution-questions.json"),
        "quote-requests.json": ("client", "quote-requests.json"),
        "energy-matching-data.json": ("client", "energy-matching-data.json")
    }

    for old_file, (location, new_name) in migrations.items():
        old_path = Path(old_file)
        if old_path.exists():
            if location == "shared":
                new_path = ds.shared_path / new_name
            else:  # client-specific
                new_path = ds.clients_path / default_client / new_name

            print(f"Migrating {old_file} -> {new_path}")
            shutil.copy2(old_path, new_path)

            # Rename old file as backup
            old_path.rename(f"{old_file}.backup")

    print("\n✅ Migration complete!")
    print(f"Shared data: {ds.shared_path}")
    print(f"Default client data: {ds.clients_path / default_client}")
    print("\nOld files renamed with .backup extension")


if __name__ == "__main__":
    migrate_existing_data()