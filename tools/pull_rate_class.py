"""
Print a rate class entry from the tariff library as JSON.
Used to supply AI with rate class config for testing.

Usage:
    python3 tools/pull_rate_class.py "Utility Name" "Rate Class"
"""
import json, sys, os

def find_library():
    # Resolve relative to this script's location (works wherever it's called from)
    here = os.path.dirname(os.path.abspath(__file__))
    local = os.path.normpath(os.path.join(here, '..', 'data', 'shared', 'tariff_library.json'))
    if os.path.exists(local):
        return local
    # Render persistent disk
    render = '/data/shared/tariff_library.json'
    if os.path.exists(render):
        return render
    # DATA_DIR env var fallback
    data_dir = os.environ.get('DATA_DIR')
    if data_dir:
        env_path = os.path.join(data_dir, 'shared', 'tariff_library.json')
        if os.path.exists(env_path):
            return env_path
    return None

def main():
    if len(sys.argv) < 3:
        print('Usage: python3 tools/pull_rate_class.py "Utility Name" "Rate Class"')
        sys.exit(1)

    utility   = sys.argv[1]
    rate_class = sys.argv[2]

    path = find_library()
    if not path:
        print('Error: could not locate tariff_library.json')
        sys.exit(1)

    with open(path) as f:
        library = json.load(f)

    matches = [
        r for r in library.get('rate_classes', [])
        if r.get('utility') == utility and r.get('rate_class') == rate_class
    ]

    if not matches:
        print(f"No entry found for utility='{utility}' rate_class='{rate_class}'")
        sys.exit(1)

    print(json.dumps(matches[0], indent=2))

if __name__ == '__main__':
    main()
