#!/usr/bin/env python3
import argparse
import sys
import database

def main():
    parser = argparse.ArgumentParser(description="Secure Admin Management for Delta Chat Publish Bot")
    parser.add_argument("--email", help="Set the administrator's email address")
    parser.add_argument("--fingerprint", help="Set the administrator's cryptographic fingerprint")
    parser.add_argument("--reset", action="store_true", help="Completely clear admin credentials")

    args = parser.parse_args()

    if not any([args.email, args.fingerprint, args.reset]):
        parser.print_help()
        return

    database.init_db()

    if args.reset:
        database.set_config("admin_dc_email", "")
        database.set_admin_fingerprint("")
        print("✅ Admin credentials have been completely cleared.")
        return

    if args.email:
        database.set_config("admin_dc_email", args.email.strip().lower())
        print(f"✅ Admin email set to: {args.email.strip().lower()} (informational: only the key fingerprint authorizes)")

    if args.fingerprint:
        fp = database.normalize_fingerprint(args.fingerprint)
        if not fp:
            print("❌ That is not a key fingerprint (32 to 64 hex characters). Nothing changed.")
            sys.exit(1)
        database.set_admin_fingerprint(fp)
        print(f"✅ Admin fingerprint set to: {fp}")

if __name__ == "__main__":
    main()
