#!/usr/bin/env python3
import argparse
import os
import sys
import database

def main():
    parser = argparse.ArgumentParser(description="Secure Admin Management for Delta Chat Publish Bot")
    parser.add_argument("--email", help="Set the administrator's email address")
    parser.add_argument("--fingerprint", help="Set the administrator's cryptographic fingerprint")
    parser.add_argument("--reset", action="store_true",
                        help="Revoke the admin: nobody is authorized until a new fingerprint is set")

    args = parser.parse_args()

    if not any([args.email, args.fingerprint, args.reset]):
        parser.print_help()
        return

    database.init_db()

    if args.reset:
        database.set_config("admin_dc_email", "")
        database.revoke_admin_fingerprint()
        print("✅ Admin revoked: nobody is authorized until a new fingerprint is set.")
        print("⚠️ Restart the container now (docker compose up -d --force-recreate): the running bot "
              "may accept the old key for up to about 2 minutes from its caches.")
        if os.getenv("ADMIN_DC_FINGERPRINT", "").strip():
            print("⚠️ ADMIN_DC_FINGERPRINT is still set. It is now ignored; remove it from .env.")
        if os.getenv("ADMIN_CLAIM_CODE", "").strip():
            print("⚠️ ADMIN_CLAIM_CODE is still set: anyone who knows it can claim the bot with /initadmin. "
                  "Remove or replace it in .env and restart.")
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
