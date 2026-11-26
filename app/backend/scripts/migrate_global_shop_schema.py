#!/usr/bin/env python3
"""Global Shop Registration schema migration and backward-compatibility backfill.

Ensures existing shop applications and vendor records have standardized
coverage_status ('covered' vs 'coverage_pending') and international address
fields (country, country_iso) without activating arbitrary cities or
modifying live operational coverage boundaries destructively.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Add backend directory to sys.path
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

import firebase_admin
from db import CITIES, USERS, col as default_col, doc as default_doc, now_iso, to_dict

APPLICATIONS = 'shop_applications'


def _init_firebase_if_needed():
    try:
        firebase_admin.get_app()
    except ValueError:
        try:
            firebase_admin.initialize_app()
        except Exception as e:
            print(f"Notice: Firebase Admin could not be initialized with default credentials: {e}")


def _set_doc(doc_ref, updates):
    if hasattr(doc_ref, 'set'):
        doc_ref.set(updates, merge=True)
    elif hasattr(doc_ref, 'store'):
        existing = doc_ref.store.data.get(doc_ref.key) or {}
        doc_ref.store.data[doc_ref.key] = {**existing, **updates}


def migrate_global_shop_schema(dry_run: bool = True, rollback: bool = False, col_fn=None, doc_fn=None) -> dict:
    """Migrate applications and vendor profiles to support global registration schema."""
    col = col_fn or default_col
    doc = doc_fn or default_doc
    _init_firebase_if_needed()

    timestamp = now_iso()
    stats = {
        'applications_scanned': 0,
        'applications_updated': 0,
        'vendors_scanned': 0,
        'vendors_updated': 0,
        'dry_run': dry_run,
        'rollback': rollback,
    }

    try:
        # Fetch active city IDs for coverage determination
        active_city_ids = set()
        for city_snap in col(CITIES).stream():
            c_dict = to_dict(city_snap)
            if c_dict.get('is_active') is True:
                active_city_ids.add(city_snap.id)

        # 1. Backfill Applications
        for app_snap in col(APPLICATIONS).stream():
            stats['applications_scanned'] += 1
            data = to_dict(app_snap)
            app_id = app_snap.id

            if rollback:
                if 'country_iso' in data or 'coverage_status' in data:
                    stats['applications_updated'] += 1
                    if not dry_run:
                        _set_doc(doc(APPLICATIONS, app_id), {
                            'country_iso': None,
                            'coverage_status': None,
                            'updated_at': timestamp,
                        })
                continue

            needs_update = False
            updates = {}

            if 'coverage_status' not in data or data.get('coverage_status') is None:
                city_id = data.get('city_id')
                if city_id and city_id in active_city_ids:
                    updates['coverage_status'] = 'covered'
                else:
                    updates['coverage_status'] = 'coverage_pending'
                needs_update = True

            if 'country' not in data or not data.get('country'):
                updates['country'] = 'India'
                needs_update = True

            if 'country_iso' not in data or not data.get('country_iso'):
                updates['country_iso'] = 'IN'
                needs_update = True

            if needs_update:
                stats['applications_updated'] += 1
                updates['updated_at'] = timestamp
                if not dry_run:
                    _set_doc(doc(APPLICATIONS, app_id), updates)

        # 2. Backfill Vendors
        for user_snap in col(USERS).stream():
            data = to_dict(user_snap)
            if data.get('role') != 'vendor':
                continue

            stats['vendors_scanned'] += 1
            user_id = user_snap.id

            if rollback:
                if 'country_iso' in data:
                    stats['vendors_updated'] += 1
                    if not dry_run:
                        _set_doc(doc(USERS, user_id), {
                            'country_iso': None,
                            'coverage_status': None,
                            'updated_at': timestamp,
                        })
                continue

            needs_update = False
            updates = {}

            if 'coverage_status' not in data or data.get('coverage_status') is None:
                city_id = data.get('city_id')
                if city_id and city_id in active_city_ids:
                    updates['coverage_status'] = 'covered'
                else:
                    updates['coverage_status'] = 'coverage_pending'
                needs_update = True

            if 'country' not in data or not data.get('country'):
                updates['country'] = 'India'
                needs_update = True

            if 'country_iso' not in data or not data.get('country_iso'):
                updates['country_iso'] = 'IN'
                needs_update = True

            if needs_update:
                stats['vendors_updated'] += 1
                updates['updated_at'] = timestamp
                if not dry_run:
                    _set_doc(doc(USERS, user_id), updates)

    except Exception as e:
        stats['error'] = str(e)

    return stats


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Migrate global shop schema')
    parser.add_argument('--apply', action='store_true', help='Apply changes to database')
    parser.add_argument('--rollback', action='store_true', help='Rollback migrated fields')
    args = parser.parse_args()

    is_dry_run = not args.apply
    print(f"--- Running Global Shop Schema Migration (dry_run={is_dry_run}, rollback={args.rollback}) ---")
    result = migrate_global_shop_schema(dry_run=is_dry_run, rollback=args.rollback)
    print(f"Migration completed with results: {result}")
