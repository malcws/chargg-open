"""
Pull a tariff entry from the tariff library for testing.
Usage: python3 tools/pull_tariff.py "AEP Ohio" "GS"
"""
import json, sys, os

def main():
    if len(sys.argv) < 3:
        print("Usage: python3 tools/pull_tariff.py \"<utility>\" \"<rate_class>\"")
        sys.exit(1)

    utility = sys.argv[1]
    rate_class = sys.argv[2]

    data_dir = os.environ.get("DATA_DIR", "../../data")
    path = os.path.join(os.path.dirname(__file__), "..", data_dir, "shared", "tariff_library.json")
    path = os.path.normpath(path)

    # On Render the disk is at /data
    if not os.path.exists(path):
        path = "/data/shared/tariff_library.json"

    with open(path) as f:
        library = json.load(f)

    matches = [
        r for r in library.get("rate_classes", [])
        if r.get("utility") == utility and r.get("rate_class") == rate_class
    ]

    if not matches:
        print(f"No entry found for utility='{utility}' rate_class='{rate_class}'")
        sys.exit(1)

    print(json.dumps(matches, indent=2))

if __name__ == "__main__":
    main()
