#!/usr/bin/env python3
"""
Password hashing utility for Energy Solutions Platform
Generates SHA-256 hashes for use in users_config.json
To run, use terminal command: python hash_password.py
 # Enter password to hash: mynewpassword123
 # (shows hash and instructions)
"""

import hashlib
import sys


def hash_password(password: str) -> str:
    """Hash a password using SHA-256"""
    return hashlib.sha256(password.encode()).hexdigest()


def main():
    print("=" * 60)
    print("Password Hashing Tool")
    print("=" * 60)
    print()

    # Interactive mode
    if len(sys.argv) == 1:
        password = input("Enter password to hash: ")

        if not password:
            print("Error: Password cannot be empty")
            sys.exit(1)

        hashed = hash_password(password)

        print()
        print("=" * 60)
        print("Password Hash Generated:")
        print("=" * 60)
        print(hashed)
        print()
        print("Instructions:")
        print("1. Copy the hash above")
        print("2. Open users_config.json")
        print("3. Find the user's entry")
        print('4. Update "password_hash" with the copied hash')
        print("5. Save the file")
        print("6. Restart the server")
        print("=" * 60)

    # Command-line mode
    elif len(sys.argv) == 2:
        password = sys.argv[1]
        hashed = hash_password(password)
        print(hashed)

    else:
        print("Usage:")
        print("  Interactive: python hash_password.py")
        print("  Direct:      python hash_password.py <password>")
        sys.exit(1)


if __name__ == "__main__":
    main()