#!/usr/bin/env python3
"""Backward-compatible database migration for GPS-based service areas.

Ensures the canonical operational service area (Bengaluru / Karnataka) is
configured with valid geographic coordinates, active status, and serviceable
radius, without indiscriminately activating unrelated or test city records.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Add backend directory to sys.path
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from db import CITIES, col, doc, now_iso, to_dict


CANONICAL_CITY = {
    "name": "Bengaluru",
    "state": "Karnataka",
    "country": "India",
    "latitude": 12.9716,
    "longitude": 77.5946,
    "radius_km": 50.0,
    "is_active": True,
}


def migrate_service_areas(dry_run: bool = False) -> dict:
    """Migrate cities to support GPS service area matching."""
    cities_ref = col(CITIES)
    existing_cities = [to_dict(s) for s in cities_ref.stream()]
    
    print(f"Total existing city records in database: {len(existing_cities)}")
    canonical_found = None

    # Check if a city matches canonical name or coordinates
    for city in existing_cities:
        name = (city.get("name") or "").strip().lower()
        lat = city.get("latitude")
        lng = city.get("longitude")
        
        # Match by name or approximate Bengaluru coordinates (within 0.05 deg ~5.5km)
        is_name_match = name in ("bengaluru", "bangalore")
        is_coord_match = (
            lat is not None and lng is not None and
            abs(float(lat) - CANONICAL_CITY["latitude"]) < 0.05 and
            abs(float(lng) - CANONICAL_CITY["longitude"]) < 0.05
        )
        
        if is_name_match or is_coord_match:
            canonical_found = city
            break

    timestamp = now_iso()
    result = {"status": "unchanged", "dry_run": dry_run}

    if canonical_found:
        city_id = canonical_found.get("uid") or canonical_found.get("id")
        needs_update = (
            canonical_found.get("is_active") is not True or
            canonical_found.get("radius_km") != CANONICAL_CITY["radius_km"] or
            canonical_found.get("name") != CANONICAL_CITY["name"]
        )
        if needs_update:
            updates = {
                "name": CANONICAL_CITY["name"],
                "state": CANONICAL_CITY["state"],
                "country": CANONICAL_CITY["country"],
                "latitude": CANONICAL_CITY["latitude"],
                "longitude": CANONICAL_CITY["longitude"],
                "radius_km": CANONICAL_CITY["radius_km"],
                "is_active": True,
                "updated_at": timestamp,
            }
            print(f"Updating existing city '{city_id}' to active canonical service area: {updates}")
            if not dry_run:
                doc(CITIES, city_id).set(updates, merge=True)
            result["status"] = "updated"
            result["city_id"] = city_id
            result["updates"] = updates
        else:
            print(f"Canonical service area '{city_id}' already active and properly configured.")
            result["status"] = "already_configured"
            result["city_id"] = city_id
    else:
        print("Canonical city not found. Creating new active canonical service area...")
        new_city = {
            **CANONICAL_CITY,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        if not dry_run:
            new_ref = cities_ref.document()
            new_ref.set(new_city)
            result["city_id"] = new_ref.id
            print(f"Created canonical city record with id: {new_ref.id}")
        result["status"] = "created"
        result["city"] = new_city

    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate service areas for GPS shop creation")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without applying changes")
    args = parser.parse_args()

    print("--- Starting Service Area Migration ---")
    migration_result = migrate_service_areas(dry_run=args.dry_run)
    print(f"Migration completed with result: {migration_result}")
