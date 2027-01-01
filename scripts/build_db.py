#!/usr/bin/env python3
"""
USDA + Open Food Facts → SQLite pipeline for Nomva.

Builds `Nomva/Resources/foods.sqlite` from:
  - USDA Foundation, Survey/FNDDS, and SR Legacy JSON exports
  - USDA Branded Foods JSON exports
  - Optional Open Food Facts JSONL/NDJSON dump (plain or gzip-compressed)

USDA remains the source of truth. Open Food Facts only:
  - backfills missing barcode / brand / serving metadata on matched USDA branded rows
  - inserts OFF-only foods as new searchable rows when no USDA match exists
It never edits USDA's generic reference foods (SR Legacy, Foundation, FNDDS).

This is the single builder: CI runs it directly, and rebuild_full_db.py
downloads the sources on a Mac and then calls build().

Environment overrides:
  NOMVA_FOOD_DB_PATH
  USDA_SR_LEGACY_DIR
  USDA_FOUNDATION_DIR
  USDA_FNDDS_DIR
  USDA_BRANDED_DIR
  OPEN_FOOD_FACTS_PATH
  NOMVA_USDA_DATASETS   (recorded as metadata.reference_data_version)
  NOMVA_PREVIOUS_FOOD_DB  catalog being replaced; its row ids are kept
"""

from collections import Counter
from contextlib import closing
import glob
import gzip
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from usda_reference_data import discover_single_json, insert_reference_foods, iter_usda_foods, rebuild_search_index

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
DB_PATH = os.environ.get(
    "NOMVA_FOOD_DB_PATH",
    os.path.join(PROJECT_ROOT, "Nomva", "Resources", "foods.sqlite"),
)
SR_LEGACY_DIR = os.environ.get("USDA_SR_LEGACY_DIR", os.path.join(PROJECT_ROOT, "sr_legacy"))
BRANDED_DIR = os.environ.get("USDA_BRANDED_DIR", os.path.join(PROJECT_ROOT, "branded"))
FOUNDATION_DIR = os.environ.get(
    "USDA_FOUNDATION_DIR", os.path.join(PROJECT_ROOT, "_build_data", "foundation")
)
FNDDS_DIR = os.environ.get(
    "USDA_FNDDS_DIR", os.path.join(PROJECT_ROOT, "_build_data", "fndds")
)

OFF_GLOB_PATTERNS = [
    os.path.join(PROJECT_ROOT, "open_food_facts", "**", "*.jsonl.gz"),
    os.path.join(PROJECT_ROOT, "open_food_facts", "**", "*.jsonl"),
    os.path.join(PROJECT_ROOT, "open_food_facts", "**", "*.ndjson.gz"),
    os.path.join(PROJECT_ROOT, "open_food_facts", "**", "*.ndjson"),
    os.path.join(PROJECT_ROOT, "openfoodfacts", "**", "*.jsonl.gz"),
    os.path.join(PROJECT_ROOT, "openfoodfacts", "**", "*.jsonl"),
    os.path.join(PROJECT_ROOT, "off", "**", "*.jsonl.gz"),
    os.path.join(PROJECT_ROOT, "off", "**", "*.jsonl"),
    os.path.join(PROJECT_ROOT, "*openfoodfacts*.jsonl.gz"),
    os.path.join(PROJECT_ROOT, "*openfoodfacts*.jsonl"),
]

WEAK_SERVING_DESCRIPTIONS = {
    "g", "gram", "grams", "gr", "ml", "serving", "100g", "100ml", "oz", "fl oz"
}

MICRONUTRIENT_COLUMNS = (
    "saturated_fat_g",
    "trans_fat_g",
    "cholesterol_mg",
    "added_sugar_g",
    "vitamin_d_mcg",
    "calcium_mg",
    "iron_mg",
    "potassium_mg",
    "vitamin_a_mcg_rae",
    "vitamin_c_mg",
    "vitamin_b12_mcg",
    "folate_mcg_dfe",
    "magnesium_mg",
    "zinc_mg",
)

# Countries we accept from Open Food Facts (US-focused)
OFF_ACCEPTED_COUNTRIES = {
    "en:united-states",
    "en:us",
    "en:united-states-of-america",
}
# Most of the ~75 GB OFF dump is non-US. A product can only pass the exact
# countries_tags check if one of these quoted tags appears in its raw line, so
# checking the bytes first skips decoding and parsing everything else.
OFF_COUNTRY_MARKERS = tuple(f'"{tag}"'.encode() for tag in OFF_ACCEPTED_COUNTRIES)


def configure_connection(conn):
    """Speed up one-shot local DB builds."""
    pragmas = [
        "PRAGMA journal_mode=OFF",
        "PRAGMA synchronous=OFF",
        "PRAGMA temp_store=MEMORY",
        "PRAGMA foreign_keys=OFF",
    ]
    for pragma in pragmas:
        conn.execute(pragma)


def safe_float(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None

    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def normalize_whitespace(value):
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def prettify_label(value):
    text = normalize_whitespace(value)
    if not text:
        return None
    if text.isupper() or text.islower():
        return text.title()
    return text


def normalize_lookup_key(value):
    text = normalize_whitespace(value)
    if not text:
        return None
    text = re.sub(r"[^a-z0-9]+", " ", text.lower())
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def normalize_compact_key(value):
    key = normalize_lookup_key(value)
    return key.replace(" ", "") if key else None


def normalize_barcode(value):
    if value in (None, ""):
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return None
    # All-zero codes are placeholders, not barcodes; as "0" they matched unrelated products.
    return digits.lstrip("0") or None


def is_missing_text(value):
    return normalize_whitespace(value) is None


def is_weak_serving_desc(value):
    token = normalize_compact_key(value)
    return token in {item.replace(" ", "") for item in WEAK_SERVING_DESCRIPTIONS}


def should_replace_serving_desc(existing, incoming):
    if is_missing_text(incoming):
        return False
    if is_missing_text(existing):
        return True
    return is_weak_serving_desc(existing) and not is_weak_serving_desc(incoming)


def serving_bucket(serving_g):
    grams = safe_float(serving_g)
    if grams is None or grams <= 0:
        return None
    return int(round(grams))


def format_serving_description(serving_g):
    grams = safe_float(serving_g)
    if grams is None or grams <= 0:
        return None
    if abs(grams - round(grams)) < 0.01:
        return f"{int(round(grams))} g"
    return f"{grams:.1f} g"


def nutrient_value(nutrients, nutrient_id):
    """Extract a USDA nutrient if present, preserving NULL vs explicit 0."""
    for nutrient in nutrients:
        if nutrient.get("nutrient", {}).get("id") == nutrient_id:
            return safe_float(nutrient.get("amount"))
    return None


def per_serving(amount_per_100g, serving_g):
    """Convert 100g nutrient values to serving-sized values when possible."""
    amount = safe_float(amount_per_100g)
    if amount is None:
        return None

    grams = safe_float(serving_g)
    if grams is None or grams <= 0:
        return amount
    return amount * (grams / 100.0)


def label_nutrient_value(label_nutrients, key, fallback):
    """Prefer label nutrients (per serving) when USDA provides them."""
    payload = label_nutrients.get(key, {})
    value = safe_float(payload.get("value")) if isinstance(payload, dict) else None
    return value if value is not None else fallback


def convert_unit(value, source_unit, target_unit):
    amount = safe_float(value)
    if amount is None or not target_unit:
        return amount

    unit = (source_unit or target_unit or "").strip().lower()
    target = target_unit.lower()

    if target == "kcal":
        if unit in ("", "kcal"):
            return amount
        if unit == "kj":
            return amount / 4.184
        return amount

    if target == "g":
        if unit in ("", "g"):
            return amount
        if unit == "mg":
            return amount / 1000.0
        if unit in ("mcg", "µg", "μg", "ug"):
            return amount / 1_000_000.0
        if unit == "kg":
            return amount * 1000.0
        return amount

    if target == "mg":
        if unit in ("", "mg"):
            return amount
        if unit == "g":
            return amount * 1000.0
        if unit in ("mcg", "µg", "μg", "ug"):
            return amount / 1000.0
        if unit == "kg":
            return amount * 1_000_000.0
        return amount

    if target == "mcg":
        if unit in ("", "mcg", "µg", "μg", "ug"):
            return amount
        if unit == "mg":
            return amount * 1000.0
        if unit == "g":
            return amount * 1_000_000.0
        if unit == "kg":
            return amount * 1_000_000_000.0
        return amount

    return amount


def off_nutrient_per_serving(nutriments, keys, serving_g, target_unit):
    info = off_nutrient_value_info(nutriments, keys, serving_g, target_unit)
    return info["value"]


def off_nutrient_value_info(nutriments, keys, serving_g, target_unit):
    for key in keys:
        value = safe_float(nutriments.get(f"{key}_serving"))
        if value is not None:
            return {
                "value": convert_unit(value, nutriments.get(f"{key}_unit"), target_unit),
                "source": "serving",
            }

    for key in keys:
        value = safe_float(nutriments.get(f"{key}_100g"))
        if value is not None:
            grams = safe_float(serving_g)
            if grams and grams > 0:
                scaled = value * (grams / 100.0)
                return {
                    "value": convert_unit(scaled, nutriments.get(f"{key}_unit"), target_unit),
                    "source": "100g_scaled",
                }
            return {
                "value": convert_unit(value, nutriments.get(f"{key}_unit"), target_unit),
                "source": "100g_raw",
            }

    for key in keys:
        value = safe_float(nutriments.get(key))
        if value is not None:
            return {
                "value": convert_unit(value, nutriments.get(f"{key}_unit"), target_unit),
                "source": "raw",
            }

    return {"value": None, "source": None}


# Bases an aggregated_set can use. Liquids are per 100 ml; as with the legacy
# *_100g fields, 100 ml scales against serving_quantity exactly like 100 g.
OFF_AGGREGATED_BASES = ("100g", "100ml")
OFF_MASS_UNITS = {"g", "mg", "mcg", "µg", "μg", "ug", "kg"}
OFF_ENERGY_UNITS = {"kcal", "kj"}
OFF_ENERGY_KEYS = ("energy-kcal", "energy-kj", "energy")


def off_has_energy(nutriments):
    return any(
        safe_float(nutriments.get(f"{key}{suffix}")) is not None
        for key in ("energy-kcal", "energy")
        for suffix in ("_serving", "_100g", "")
    )


def off_aggregated_nutriments(aggregated_set):
    """Return (nutriments, problem) for a product's nutrition.aggregated_set.

    Since product schema 1003, Open Food Facts stores nutrition only there. The
    result uses the legacy *_100g / *_unit keys, so both formats share one reader.

      - Amounts are per 100 g or 100 ml, whatever the label used ("source_per").
        Any other basis is rejected rather than guessed.
      - Each amount is read with its own unit; an unknown unit drops the nutrient.
      - An explicit 0 is a real value and stays 0. A missing one stays missing.
      - "source": "estimate" is Open Food Facts' guess from the ingredient list,
        not a label, and is ignored. Legacy exports kept most of those apart, in
        nutriments_estimated, which this builder has never read.
      - value_computed is never read: it is a cross-check that stays on the
        label's own basis (often per serving) when value is scaled to 100 g.
        When a label omits a nutrient that follows from others on it (energy from
        macros, sodium from salt), Open Food Facts puts the result in "value" with
        modifier "~". That is accepted, but energy stated in either unit wins.
      - Prepared-food amounts are ignored, as the legacy *_prepared fields are.
    """
    nutrients = aggregated_set.get("nutrients") if isinstance(aggregated_set, dict) else None
    if not isinstance(nutrients, dict) or not nutrients:
        return {}, "no nutrition"
    if aggregated_set.get("preparation") not in (None, "as_sold"):
        return {}, "prepared nutrition only"
    basis = aggregated_set.get("per")
    if basis not in OFF_AGGREGATED_BASES:
        return {}, "unsupported nutrition basis"

    nutriments, energies, estimated_energy = {}, [], False
    for key, nutrient in nutrients.items():
        if not isinstance(nutrient, dict):
            continue
        value = safe_float(nutrient.get("value"))
        unit = str(nutrient.get("unit") or "").strip().lower()
        is_energy = key in OFF_ENERGY_KEYS
        if value is None or value < 0 or unit not in (OFF_ENERGY_UNITS if is_energy else OFF_MASS_UNITS):
            continue
        if nutrient.get("source") == "estimate":
            estimated_energy = estimated_energy or is_energy
            continue
        if is_energy:
            energies.append((nutrient.get("modifier") == "~", OFF_ENERGY_KEYS.index(key), value, unit))
        else:
            nutriments[f"{key}_100g"] = value
            nutriments[f"{key}_unit"] = unit
    if energies:
        _, _, nutriments["energy-kcal_100g"], nutriments["energy-kcal_unit"] = min(energies)
        return nutriments, None
    return nutriments, "estimated energy only" if estimated_energy else "no energy"


def off_product_nutriments(product):
    """Return (nutriments, basis, problem), choosing one format per product.

    Legacy nutriments win whenever they state energy (even 0), so products that
    already had them keep their values. Otherwise the aggregated set is used if
    it has energy. The formats are never mixed within a product.
    """
    legacy = product.get("nutriments")
    if not isinstance(legacy, dict):
        legacy = {}
    if off_has_energy(legacy):
        return legacy, "100g", None
    nutrition = product.get("nutrition")
    aggregated_set = nutrition.get("aggregated_set") if isinstance(nutrition, dict) else None
    aggregated, problem = off_aggregated_nutriments(aggregated_set)
    if legacy and problem:
        return legacy, "100g", "no energy"
    return aggregated, aggregated_set.get("per") if aggregated else "100g", problem


def normalize_off_source(source):
    if source is None:
        return None
    if source.startswith("100g"):
        return "100g"
    return source


def vitamin_d_mcg_from_usda(nutrients):
    """Prefer USDA's mcg Vitamin D field; fall back from IU when needed."""
    vitamin_d_mcg = nutrient_value(nutrients, 1114)
    if vitamin_d_mcg is not None:
        return vitamin_d_mcg

    vitamin_d_iu = nutrient_value(nutrients, 1110)
    if vitamin_d_iu is not None:
        return vitamin_d_iu / 40.0

    return None


def nutrient_tuple(values):
    return tuple(values.get(column) for column in MICRONUTRIENT_COLUMNS)


def usda_micronutrients(nutrients, serving_g, label_nutrients=None):
    label_nutrients = label_nutrients or {}
    return {
        "saturated_fat_g": label_nutrient_value(label_nutrients, "saturatedFat", per_serving(nutrient_value(nutrients, 1258), serving_g)),
        "trans_fat_g": label_nutrient_value(label_nutrients, "transFat", per_serving(nutrient_value(nutrients, 1257), serving_g)),
        "cholesterol_mg": label_nutrient_value(label_nutrients, "cholesterol", per_serving(nutrient_value(nutrients, 1253), serving_g)),
        "added_sugar_g": label_nutrient_value(label_nutrients, "addedSugar", per_serving(nutrient_value(nutrients, 1235), serving_g)),
        "vitamin_d_mcg": label_nutrient_value(label_nutrients, "vitaminD", per_serving(vitamin_d_mcg_from_usda(nutrients), serving_g)),
        "calcium_mg": label_nutrient_value(label_nutrients, "calcium", per_serving(nutrient_value(nutrients, 1087), serving_g)),
        "iron_mg": label_nutrient_value(label_nutrients, "iron", per_serving(nutrient_value(nutrients, 1089), serving_g)),
        "potassium_mg": label_nutrient_value(label_nutrients, "potassium", per_serving(nutrient_value(nutrients, 1092), serving_g)),
        "vitamin_a_mcg_rae": per_serving(nutrient_value(nutrients, 1106), serving_g),
        "vitamin_c_mg": label_nutrient_value(label_nutrients, "vitaminC", per_serving(nutrient_value(nutrients, 1162), serving_g)),
        "vitamin_b12_mcg": per_serving(nutrient_value(nutrients, 1178), serving_g),
        "folate_mcg_dfe": per_serving(nutrient_value(nutrients, 1190), serving_g),
        "magnesium_mg": per_serving(nutrient_value(nutrients, 1090), serving_g),
        "zinc_mg": per_serving(nutrient_value(nutrients, 1095), serving_g),
    }


def off_micronutrients(nutriments, serving_g):
    return {
        "saturated_fat_g": off_nutrient_per_serving(nutriments, ["saturated-fat"], serving_g, "g"),
        "trans_fat_g": off_nutrient_per_serving(nutriments, ["trans-fat"], serving_g, "g"),
        "cholesterol_mg": off_nutrient_per_serving(nutriments, ["cholesterol"], serving_g, "mg"),
        "added_sugar_g": off_nutrient_per_serving(nutriments, ["added-sugars", "added-sugar"], serving_g, "g"),
        "vitamin_d_mcg": off_nutrient_per_serving(nutriments, ["vitamin-d"], serving_g, "mcg"),
        "calcium_mg": off_nutrient_per_serving(nutriments, ["calcium"], serving_g, "mg"),
        "iron_mg": off_nutrient_per_serving(nutriments, ["iron"], serving_g, "mg"),
        "potassium_mg": off_nutrient_per_serving(nutriments, ["potassium"], serving_g, "mg"),
        "vitamin_a_mcg_rae": off_nutrient_per_serving(nutriments, ["vitamin-a"], serving_g, "mcg"),
        "vitamin_c_mg": off_nutrient_per_serving(nutriments, ["vitamin-c"], serving_g, "mg"),
        "vitamin_b12_mcg": off_nutrient_per_serving(nutriments, ["vitamin-b12"], serving_g, "mcg"),
        "folate_mcg_dfe": off_nutrient_per_serving(nutriments, ["vitamin-b9", "folates"], serving_g, "mcg"),
        "magnesium_mg": off_nutrient_per_serving(nutriments, ["magnesium"], serving_g, "mg"),
        "zinc_mg": off_nutrient_per_serving(nutriments, ["zinc"], serving_g, "mg"),
    }


def parse_serving_quantity_from_text(serving_size):
    text = normalize_whitespace(serving_size)
    if not text:
        return None

    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(g|gr|gram|grams|ml|milliliter|milliliters)\b", text, re.IGNORECASE)
    if not match:
        return None
    return safe_float(match.group(1))


def discover_open_food_facts_path():
    override = normalize_whitespace(os.environ.get("OPEN_FOOD_FACTS_PATH"))
    if override:
        if not os.path.exists(override):
            raise RuntimeError(f"OPEN_FOOD_FACTS_PATH does not exist: {override}")
        return override

    matches = []
    for pattern in OFF_GLOB_PATTERNS:
        matches.extend(glob.glob(pattern, recursive=True))

    if not matches:
        return None

    matches = sorted(set(matches), key=lambda path: (os.path.getsize(path), path), reverse=True)
    return matches[0]


def open_json_lines(path):
    """Open a JSONL dump for binary line reads (json.loads accepts bytes)."""
    if path.endswith(".gz"):
        return gzip.open(path, "rb")
    return open(path, "rb")


FOODS_TABLE_COLUMNS = """
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fdc_id          INTEGER UNIQUE,
    name            TEXT NOT NULL,
    brand           TEXT,
    source          TEXT NOT NULL,
    search_terms    TEXT,
    serving_g       REAL,
    serving_desc    TEXT,
    portion_basis   TEXT NOT NULL DEFAULT 'grams',
    serving_source  TEXT,
    default_serving_g REAL,
    default_serving_desc TEXT,
    default_serving_source TEXT,
    calories        REAL,
    protein_g       REAL,
    carbs_g         REAL,
    fat_g           REAL,
    fiber_g         REAL,
    sugar_g         REAL,
    sodium_mg       REAL,
    saturated_fat_g REAL,
    trans_fat_g     REAL,
    cholesterol_mg  REAL,
    added_sugar_g   REAL,
    vitamin_d_mcg   REAL,
    calcium_mg      REAL,
    iron_mg         REAL,
    potassium_mg    REAL,
    vitamin_a_mcg_rae REAL,
    vitamin_c_mg    REAL,
    vitamin_b12_mcg REAL,
    folate_mcg_dfe  REAL,
    magnesium_mg    REAL,
    zinc_mg         REAL,
    barcode         TEXT
"""


def create_schema(conn):
    cursor = conn.cursor()

    cursor.execute(f"CREATE TABLE IF NOT EXISTS foods ({FOODS_TABLE_COLUMNS})")

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_barcode ON foods(barcode)")
    cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS foods_fts USING fts5(
            name,
            brand,
            search_terms,
            content='foods',
            content_rowid='id'
        )
    """)
    cursor.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")

    conn.commit()


def insert_branded(conn, branded_json):
    """Stream Branded Foods into the catalog one food at a time."""
    cursor = conn.cursor()
    count = 0
    skipped = 0

    for food in iter_usda_foods(branded_json, "BrandedFoods"):
        if not isinstance(food, dict):
            skipped += 1
            continue
        nutrients = food.get("foodNutrients", [])
        label_nutrients = food.get("labelNutrients", {})
        explicit_serving_g = safe_float(food.get("servingSize"))
        label_calories = safe_float((label_nutrients.get("calories") or {}).get("value"))
        if explicit_serving_g and explicit_serving_g > 0:
            serving_g = explicit_serving_g
            portion_basis = "grams"
            serving_source = "explicit_serving"
        elif label_calories is not None:
            serving_g = None
            portion_basis = "fixed_serving"
            serving_source = "fallback_raw"
        else:
            serving_g = 100.0
            portion_basis = "grams"
            serving_source = "fallback_raw"

        calories = label_nutrient_value(
            label_nutrients,
            "calories",
            per_serving(nutrient_value(nutrients, 1008), serving_g)
        )

        if calories is None or calories <= 0:
            skipped += 1
            continue

        protein = label_nutrient_value(
            label_nutrients,
            "protein",
            per_serving(nutrient_value(nutrients, 1003), serving_g)
        )
        carbs = label_nutrient_value(
            label_nutrients,
            "carbohydrates",
            per_serving(nutrient_value(nutrients, 1005), serving_g)
        )
        fat = label_nutrient_value(
            label_nutrients,
            "fat",
            per_serving(nutrient_value(nutrients, 1004), serving_g)
        )
        fiber = label_nutrient_value(
            label_nutrients,
            "fiber",
            per_serving(nutrient_value(nutrients, 1079), serving_g)
        )
        sugar = label_nutrient_value(
            label_nutrients,
            "sugars",
            per_serving(nutrient_value(nutrients, 2000), serving_g)
        )
        sodium = label_nutrient_value(
            label_nutrients,
            "sodium",
            per_serving(nutrient_value(nutrients, 1093), serving_g)
        )
        micros = usda_micronutrients(nutrients, serving_g, label_nutrients)

        cursor.execute("""
            INSERT OR IGNORE INTO foods
                (fdc_id, name, brand, source, serving_g, serving_desc, portion_basis, serving_source,
                 calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
                 saturated_fat_g, trans_fat_g, cholesterol_mg, added_sugar_g,
                 vitamin_d_mcg, calcium_mg, iron_mg, potassium_mg,
                 vitamin_a_mcg_rae, vitamin_c_mg, vitamin_b12_mcg,
                 folate_mcg_dfe, magnesium_mg, zinc_mg, barcode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            food.get("fdcId"),
            prettify_label(food.get("description")) or "Unknown Food",
            prettify_label(food.get("brandOwner")),
            "branded",
            serving_g,
            normalize_whitespace(food.get("householdServingFullText"))
                or normalize_whitespace(food.get("servingSizeUnit"))
                or (format_serving_description(serving_g) if portion_basis == "grams" else "1 serving"),
            portion_basis,
            serving_source,
            calories,
            protein,
            carbs,
            fat,
            fiber,
            sugar,
            sodium,
            *nutrient_tuple(micros),
            normalize_barcode(food.get("gtinUpc") or food.get("gtin")),
        ))
        count += 1
        if count % 100000 == 0:
            print(f"  Branded progress: inserted={count:,} skipped={skipped:,}")

    conn.commit()
    print(f"Branded Foods: inserted {count:,} foods, skipped {skipped:,} (no calorie data)")
    return count


def build_match_indexes(conn):
    records = {}
    barcode_index = {}
    brand_name_index = {}
    brand_name_serving_index = {}
    unbranded_name_index = {}

    # USDA's generic reference foods are never matched: a packaged product that
    # merely shares a name would stamp its barcode, brand, or serving onto them.
    cursor = conn.execute(f"""
        SELECT id, name, brand, source, serving_g, serving_desc, portion_basis, serving_source,
               {", ".join(MICRONUTRIENT_COLUMNS)}, barcode
        FROM foods
        WHERE source NOT IN ('sr_legacy', 'foundation', 'survey_fndds')
    """)

    for row in cursor:
        row_id, name, brand, source, serving_g, serving_desc, portion_basis, serving_source = row[:8]
        micronutrient_values = row[8:8 + len(MICRONUTRIENT_COLUMNS)]
        barcode = row[-1]
        name_key = normalize_lookup_key(name)
        brand_key = normalize_lookup_key(brand)
        barcode_key = normalize_barcode(barcode)
        serving_key = serving_bucket(serving_g)

        records[row_id] = {
            "name": name,
            "name_key": name_key,
            "brand": brand,
            "brand_key": brand_key,
            "source": source,
            "serving_g": safe_float(serving_g),
            "serving_desc": serving_desc,
            "portion_basis": portion_basis,
            "serving_source": serving_source,
            "barcode": barcode_key,
        }
        record_nutrients = dict(zip(MICRONUTRIENT_COLUMNS, micronutrient_values))
        records[row_id].update(record_nutrients)

        if barcode_key:
            barcode_index.setdefault(barcode_key, row_id)
        if source != "open_food_facts":
            if brand_key and name_key:
                brand_name_index.setdefault((brand_key, name_key), row_id)
                if serving_key is not None:
                    brand_name_serving_index.setdefault((brand_key, name_key, serving_key), row_id)
            elif name_key:
                unbranded_name_index.setdefault(name_key, row_id)

    return {
        "records": records,
        "barcode": barcode_index,
        "brand_name": brand_name_index,
        "brand_name_serving": brand_name_serving_index,
        "unbranded_name": unbranded_name_index,
    }


def index_food_record(indexes, row_id):
    record = indexes["records"][row_id]
    barcode_key = record["barcode"]
    brand_key = record["brand_key"]
    name_key = record["name_key"]
    serving_key = serving_bucket(record["serving_g"])
    source = record["source"]

    if barcode_key:
        indexes["barcode"].setdefault(barcode_key, row_id)
    if source != "open_food_facts":
        if brand_key and name_key:
            indexes["brand_name"].setdefault((brand_key, name_key), row_id)
            if serving_key is not None:
                indexes["brand_name_serving"].setdefault((brand_key, name_key, serving_key), row_id)
        elif name_key:
            indexes["unbranded_name"].setdefault(name_key, row_id)


def find_match(indexes, candidate):
    barcode_key = candidate["barcode"]
    if barcode_key and barcode_key in indexes["barcode"]:
        return indexes["barcode"][barcode_key]

    brand_key = candidate["brand_key"]
    name_key = candidate["name_key"]
    serving_key = serving_bucket(candidate["serving_g"])

    if brand_key and name_key and serving_key is not None:
        key = (brand_key, name_key, serving_key)
        if key in indexes["brand_name_serving"]:
            return indexes["brand_name_serving"][key]

    if brand_key and name_key:
        key = (brand_key, name_key)
        if key in indexes["brand_name"]:
            return indexes["brand_name"][key]

    if not brand_key and name_key and name_key in indexes["unbranded_name"]:
        return indexes["unbranded_name"][name_key]

    return None


def off_brand_name(product):
    brands = normalize_whitespace(product.get("brands"))
    if brands:
        first = normalize_whitespace(brands.split(",")[0])
        if first:
            return prettify_label(first)
    return prettify_label(product.get("brand_owner"))


def looks_like_menu_item_name(name):
    lower = (name or "").lower()
    size_words = ("small", "medium", "large", "kids")
    piece_words = ("piece", "pieces", "nugget", "nuggets", "strip", "strips", "fries")
    if any(word in lower for word in size_words) and "," in lower:
        return True
    if re.search(r"\b\d+\s*(piece|pieces|pc|pcs|count|ct|nugget|nuggets|strip|strips)\b", lower):
        return True
    if any(word in lower for word in ("combo", "meal", "value meal", "kids meal")):
        return True
    return any(word in lower for word in piece_words) and lower.count(",") >= 1


def off_food_from_product(product):
    nutriments, nutrition_basis, nutrition_problem = off_product_nutriments(product)
    serving_desc = normalize_whitespace(product.get("serving_size"))
    explicit_serving_g = safe_float(product.get("serving_quantity"))
    parsed_serving_g = parse_serving_quantity_from_text(serving_desc) if explicit_serving_g is None else None
    serving_g = explicit_serving_g or parsed_serving_g
    if serving_g is not None and serving_g <= 0:
        serving_g = None

    calorie_info = off_nutrient_value_info(nutriments, ["energy-kcal", "energy"], serving_g, "kcal")
    protein_info = off_nutrient_value_info(nutriments, ["proteins"], serving_g, "g")
    carbs_info = off_nutrient_value_info(nutriments, ["carbohydrates"], serving_g, "g")
    fat_info = off_nutrient_value_info(nutriments, ["fat"], serving_g, "g")
    fiber_info = off_nutrient_value_info(nutriments, ["fiber"], serving_g, "g")
    sugar_info = off_nutrient_value_info(nutriments, ["sugars"], serving_g, "g")
    sodium_info = off_nutrient_value_info(nutriments, ["sodium"], serving_g, "mg")

    calories = calorie_info["value"]
    protein = protein_info["value"]
    carbs = carbs_info["value"]
    fat = fat_info["value"]
    fiber = fiber_info["value"]
    sugar = sugar_info["value"]
    sodium = sodium_info["value"]
    if sodium is None:
        salt_g = off_nutrient_per_serving(nutriments, ["salt"], serving_g, "g")
        sodium = salt_g * 393.4 if salt_g is not None else None
    micros = off_micronutrients(nutriments, serving_g)

    nutrient_sources = {
        normalize_off_source(info["source"])
        for info in (calorie_info, protein_info, carbs_info, fat_info)
        if info["source"] is not None
    }
    if explicit_serving_g and explicit_serving_g > 0:
        portion_basis = "grams"
        serving_source = "explicit_serving"
    elif parsed_serving_g and parsed_serving_g > 0:
        portion_basis = "grams"
        serving_source = "parsed_serving"
    elif nutrient_sources and nutrient_sources.issubset({"100g"}):
        portion_basis = "grams"
        serving_source = "fallback_raw"
        serving_g = 100.0
        if not serving_desc:
            serving_desc = nutrition_basis
    else:
        portion_basis = "fixed_serving"
        serving_source = "fallback_raw"
        serving_g = None
        if not serving_desc:
            serving_desc = "1 serving"

    if portion_basis == "grams" and serving_g and not serving_desc:
        serving_desc = format_serving_description(serving_g)

    name = (
        prettify_label(product.get("product_name"))
        or prettify_label(product.get("product_name_en"))
        or prettify_label(product.get("abbreviated_product_name"))
        or prettify_label(product.get("generic_name"))
        or prettify_label(product.get("generic_name_en"))
    )

    brand = off_brand_name(product)
    barcode = normalize_barcode(product.get("code"))
    weak_explicit_hundred_grams = (
        explicit_serving_g is not None
        and abs(explicit_serving_g - 100.0) < 0.01
        and is_weak_serving_desc(serving_desc)
        and looks_like_menu_item_name(name)
        and ("raw" in nutrient_sources or "serving" in nutrient_sources)
    )

    if weak_explicit_hundred_grams:
        portion_basis = "fixed_serving"
        serving_source = "fallback_raw"
        serving_g = None
        serving_desc = "1 serving"

    return {
        "name": name,
        "name_key": normalize_lookup_key(name),
        "brand": brand,
        "brand_key": normalize_lookup_key(brand),
        "barcode": barcode,
        "serving_g": serving_g,
        "serving_desc": serving_desc,
        "portion_basis": portion_basis,
        "serving_source": serving_source,
        "calories": calories,
        "protein_g": protein,
        "carbs_g": carbs,
        "fat_g": fat,
        "fiber_g": fiber,
        "sugar_g": sugar,
        "sodium_mg": sodium,
        **micros,
        "nutrition_problem": nutrition_problem,
    }


def off_insert_problem(candidate):
    """Why an unmatched product can't become a new food, or None if it can."""
    if not candidate["name"]:
        return "no name"
    if candidate["calories"] is None:
        return candidate["nutrition_problem"] or "no energy"
    if candidate["calories"] == 0:
        return "zero calories"
    if candidate["calories"] < 0:
        return "negative calories"
    return None


def merge_open_food_facts(conn, off_path):
    if not off_path:
        print("Open Food Facts: no dump found, skipping")
        return {
            "path": None,
            "seen": 0,
            "parsed": 0,
            "merged": 0,
            "inserted": 0,
            "matched_without_change": 0,
            "skipped": 0,
            "invalid": 0,
            "skip_reasons": {},
        }

    print(f"Open Food Facts: importing {off_path}")
    indexes = build_match_indexes(conn)
    cursor = conn.cursor()

    summary = {
        "path": off_path,
        "seen": 0,
        "parsed": 0,
        "merged": 0,
        "inserted": 0,
        "matched_without_change": 0,
        "skipped": 0,
        "invalid": 0,
    }

    skip_reasons = Counter()

    def skip(reason):
        summary["skipped"] += 1
        skip_reasons[reason] += 1

    with open_json_lines(off_path) as file:
        for line in file:
            summary["seen"] += 1
            if summary["seen"] % 250000 == 0:
                print(
                    "  OFF progress:"
                    f" seen={summary['seen']:,}"
                    f" merged={summary['merged']:,}"
                    f" inserted={summary['inserted']:,}"
                    f" skipped={summary['skipped']:,}"
                )
            if not any(marker in line for marker in OFF_COUNTRY_MARKERS):
                skip("not sold in the US")
                continue

            try:
                product = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                summary["invalid"] += 1
                continue

            # Filter: US products with barcodes only
            countries = product.get("countries_tags", [])
            if not isinstance(countries, list):
                countries = []
            is_us = any(tag in OFF_ACCEPTED_COUNTRIES for tag in countries)
            if not is_us:
                skip("not sold in the US")
                continue

            raw_barcode = normalize_barcode(product.get("code"))
            if not raw_barcode:
                skip("no barcode")
                continue

            candidate = off_food_from_product(product)
            summary["parsed"] += 1
            match_row_id = find_match(indexes, candidate)

            if match_row_id is not None:
                record = indexes["records"][match_row_id]
                updates = {}

                if is_missing_text(record["brand"]) and candidate["brand"]:
                    updates["brand"] = candidate["brand"]
                if is_missing_text(record["barcode"]) and candidate["barcode"]:
                    updates["barcode"] = candidate["barcode"]
                if record["serving_g"] in (None, 0) and candidate["serving_g"]:
                    updates["serving_g"] = candidate["serving_g"]
                if should_replace_serving_desc(record["serving_desc"], candidate["serving_desc"]):
                    updates["serving_desc"] = candidate["serving_desc"]
                if ("serving_g" in updates or "serving_desc" in updates) and candidate["portion_basis"]:
                    updates["portion_basis"] = candidate["portion_basis"]
                    updates["serving_source"] = candidate["serving_source"]
                elif record.get("serving_source") is None and candidate["serving_source"]:
                    updates["serving_source"] = candidate["serving_source"]
                for column in MICRONUTRIENT_COLUMNS:
                    if record.get(column) is None and candidate.get(column) is not None:
                        updates[column] = candidate[column]

                if updates:
                    set_clause = ", ".join(f"{column} = ?" for column in updates.keys())
                    params = list(updates.values()) + [match_row_id]
                    cursor.execute(f"UPDATE foods SET {set_clause} WHERE id = ?", params)

                    if "brand" in updates:
                        record["brand"] = updates["brand"]
                        record["brand_key"] = normalize_lookup_key(updates["brand"])
                    if "barcode" in updates:
                        record["barcode"] = normalize_barcode(updates["barcode"])
                    if "serving_g" in updates:
                        record["serving_g"] = safe_float(updates["serving_g"])
                    if "serving_desc" in updates:
                        record["serving_desc"] = updates["serving_desc"]
                    if "portion_basis" in updates:
                        record["portion_basis"] = updates["portion_basis"]
                    if "serving_source" in updates:
                        record["serving_source"] = updates["serving_source"]
                    for column in MICRONUTRIENT_COLUMNS:
                        if column in updates:
                            record[column] = updates[column]

                    index_food_record(indexes, match_row_id)
                    summary["merged"] += 1
                else:
                    summary["matched_without_change"] += 1
                continue

            problem = off_insert_problem(candidate)
            if problem:
                skip(problem)
                continue

            cursor.execute("""
                INSERT INTO foods
                    (fdc_id, name, brand, source, serving_g, serving_desc, portion_basis, serving_source,
                     calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg,
                     saturated_fat_g, trans_fat_g, cholesterol_mg, added_sugar_g,
                     vitamin_d_mcg, calcium_mg, iron_mg, potassium_mg,
                     vitamin_a_mcg_rae, vitamin_c_mg, vitamin_b12_mcg,
                     folate_mcg_dfe, magnesium_mg, zinc_mg, barcode)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                None,
                candidate["name"],
                candidate["brand"],
                "open_food_facts",
                candidate["serving_g"],
                candidate["serving_desc"],
                candidate["portion_basis"],
                candidate["serving_source"],
                candidate["calories"],
                candidate["protein_g"],
                candidate["carbs_g"],
                candidate["fat_g"],
                candidate["fiber_g"],
                candidate["sugar_g"],
                candidate["sodium_mg"],
                *nutrient_tuple(candidate),
                candidate["barcode"],
            ))

            row_id = cursor.lastrowid
            indexes["records"][row_id] = {
                "name": candidate["name"],
                "name_key": candidate["name_key"],
                "brand": candidate["brand"],
                "brand_key": candidate["brand_key"],
                "source": "open_food_facts",
                "serving_g": candidate["serving_g"],
                "serving_desc": candidate["serving_desc"],
                "portion_basis": candidate["portion_basis"],
                "serving_source": candidate["serving_source"],
                "barcode": candidate["barcode"],
            }
            index_food_record(indexes, row_id)
            summary["inserted"] += 1

    conn.commit()
    print(
        "Open Food Facts:"
        f" merged {summary['merged']:,},"
        f" inserted {summary['inserted']:,},"
        f" matched-no-change {summary['matched_without_change']:,},"
        f" skipped {summary['skipped']:,},"
        f" invalid {summary['invalid']:,}"
    )
    print("Open Food Facts skipped, by reason:")
    for reason, count in skip_reasons.most_common():
        print(f"  {reason}: {count:,}")
    summary["skip_reasons"] = dict(skip_reasons)
    return summary


def open_readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def previous_reference_rows(previous_db):
    """Serving fields of the USDA reference foods in the catalog being replaced, by fdc_id."""
    with closing(open_readonly(previous_db)) as previous:
        previous.row_factory = sqlite3.Row
        return {
            row["fdc_id"]: dict(row)
            for row in previous.execute(
                "SELECT fdc_id, serving_g, serving_desc, serving_source, default_serving_g FROM foods"
                " WHERE source IN ('sr_legacy', 'foundation', 'survey_fndds') AND fdc_id IS NOT NULL"
            )
        }


def max_food_id(connection):
    """Largest food id this catalog lineage has ever assigned (ids are never reused)."""
    candidates = [connection.execute("SELECT MAX(id) FROM foods").fetchone()[0] or 0]
    for sql in (
        "SELECT seq FROM sqlite_sequence WHERE name = 'foods'",
        "SELECT value FROM metadata WHERE key = 'max_food_id'",
    ):
        try:
            row = connection.execute(sql).fetchone()
        except sqlite3.Error:
            row = None
        if row and row[0] is not None:
            candidates.append(int(row[0]))
    return max(candidates)


def assign_stable_ids(conn, previous_db):
    """Give every food the row id it had in the previously shipped catalog.

    The apps save catalog row ids on logged foods (foodDatabaseId) and look
    foods up by them later, so an id must keep naming the same food across
    rebuilds. USDA foods match on fdc_id and Open Food Facts foods on barcode;
    new foods get ids above every id used before, so retired ids stay unused.
    """
    by_fdc_id, by_off_barcode = {}, {}
    with closing(open_readonly(previous_db)) as previous:
        for row_id, fdc_id, source, barcode in previous.execute(
            "SELECT id, fdc_id, source, barcode FROM foods"
        ):
            if fdc_id is not None:
                by_fdc_id[fdc_id] = row_id
            elif source == "open_food_facts" and barcode:
                by_off_barcode[barcode] = row_id
        next_id = max_food_id(previous) + 1

    mapping, used, kept = [], set(), 0
    for build_id, fdc_id, source, barcode in conn.execute(
        "SELECT id, fdc_id, source, barcode FROM foods ORDER BY id"
    ).fetchall():
        if fdc_id is not None:
            stable_id = by_fdc_id.get(fdc_id)
        else:
            stable_id = by_off_barcode.get(barcode) if source == "open_food_facts" else None
        if stable_id is None or stable_id in used:
            stable_id, next_id = next_id, next_id + 1
        else:
            kept += 1
        used.add(stable_id)
        mapping.append((build_id, stable_id))

    columns = [row[1] for row in conn.execute("PRAGMA table_info(foods)") if row[1] != "id"]
    conn.execute("CREATE TEMP TABLE id_map (build_id INTEGER PRIMARY KEY, stable_id INTEGER NOT NULL UNIQUE)")
    conn.executemany("INSERT INTO id_map VALUES (?, ?)", mapping)
    conn.execute(f"CREATE TABLE foods_stable ({FOODS_TABLE_COLUMNS})")
    conn.execute(f"""
        INSERT INTO foods_stable (id, {", ".join(columns)})
        SELECT m.stable_id, {", ".join("f." + column for column in columns)}
        FROM foods f JOIN id_map m ON m.build_id = f.id
        ORDER BY m.stable_id
    """)
    conn.execute("DROP TABLE foods")
    conn.execute("ALTER TABLE foods_stable RENAME TO foods")
    conn.execute("CREATE INDEX idx_barcode ON foods(barcode)")
    conn.execute("DROP TABLE id_map")
    high_water = next_id - 1
    conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('foods', 'foods_stable')")
    conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('foods', ?)", (high_water,))
    conn.commit()
    return {
        "kept": kept,
        "new": len(mapping) - kept,
        "retired": len(by_fdc_id) + len(by_off_barcode) - kept,
        "max_food_id": high_water,
    }


def write_metadata(conn, sr_count, foundation_count, fndds_count, branded_count, off_summary,
                   reference_data_version):
    total_foods = conn.execute("SELECT COUNT(*) FROM foods").fetchone()[0]
    values = {
        "total_foods": str(total_foods),
        "build_date": conn.execute("SELECT date('now')").fetchone()[0],
        "sr_legacy_count": str(sr_count),
        "foundation_count": str(foundation_count),
        "survey_fndds_count": str(fndds_count),
        "reference_data_version": reference_data_version,
        "branded_count": str(branded_count),
        "open_food_facts_seen": str(off_summary["seen"]),
        "open_food_facts_merged": str(off_summary["merged"]),
        "open_food_facts_inserted": str(off_summary["inserted"]),
        "open_food_facts_skipped": str(off_summary["skipped"]),
        "open_food_facts_path": off_summary["path"] or "",
        "max_food_id": str(max_food_id(conn)),
    }

    for key, value in values.items():
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    return total_foods


def build(db_path=DB_PATH, sr_legacy_dir=SR_LEGACY_DIR, foundation_dir=FOUNDATION_DIR,
          fndds_dir=FNDDS_DIR, branded_dir=BRANDED_DIR, off_path=None,
          reference_data_version=None, previous_db=None):
    """Build the catalog beside db_path and move it into place only on success.

    A failed or interrupted build leaves the existing database untouched.
    previous_db is the catalog being replaced: its row ids are kept, and its
    USDA reference foods keep their default servings.
    """
    exports = {
        "SR Legacy": discover_single_json(sr_legacy_dir),
        "Foundation": discover_single_json(foundation_dir),
        "FNDDS": discover_single_json(fndds_dir),
        "Branded": discover_single_json(branded_dir),
    }
    missing = [name for name, export in exports.items() if not export]
    if missing:
        raise RuntimeError(
            f"USDA JSON missing for {', '.join(missing)}. Run rebuild_full_db.py to download it."
        )
    if reference_data_version is None:
        reference_data_version = ";".join(
            f"{name}={os.path.basename(export)}" for name, export in exports.items()
        )

    output_dir = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(output_dir, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".foods-build-", suffix=".sqlite", dir=output_dir)
    os.close(handle)
    try:
        conn = sqlite3.connect(temporary)
        try:
            configure_connection(conn)

            print("Creating schema...")
            create_schema(conn)

            print("Inserting USDA reference foods...")
            previous_rows = previous_reference_rows(previous_db) if previous_db else {}
            sr_count = insert_reference_foods(
                conn, exports["SR Legacy"], "SRLegacyFoods", "sr_legacy", previous_rows=previous_rows
            )["inserted"]
            foundation_count = insert_reference_foods(
                conn, exports["Foundation"], "FoundationFoods", "foundation", previous_rows=previous_rows
            )["inserted"]
            fndds_count = insert_reference_foods(
                conn, exports["FNDDS"], "SurveyFoods", "survey_fndds", previous_rows=previous_rows
            )["inserted"]
            print(f"SR Legacy {sr_count:,}, Foundation {foundation_count:,}, FNDDS {fndds_count:,}")

            print("Inserting Branded Foods...")
            branded_count = insert_branded(conn, exports["Branded"])

            print("Merging Open Food Facts...")
            off_summary = merge_open_food_facts(conn, off_path)

            if previous_db:
                print(f"Keeping row ids from {previous_db}...")
                ids = assign_stable_ids(conn, previous_db)
                print(
                    f"Row ids: kept {ids['kept']:,}, new {ids['new']:,}, retired {ids['retired']:,},"
                    f" highest {ids['max_food_id']:,}"
                )
            else:
                print("warning: no previous catalog, so row ids differ from shipped catalogs. Don't ship this build.")

            print("Building FTS5 index...")
            rebuild_search_index(conn)

            total_foods = write_metadata(
                conn, sr_count, foundation_count, fndds_count, branded_count, off_summary,
                reference_data_version,
            )
            # Reclaim the pages freed by the row-id rewrite (about 120 MB).
            conn.execute("VACUUM")
            sources = conn.execute(
                "SELECT source, COUNT(*) FROM foods GROUP BY source ORDER BY source"
            ).fetchall()
        finally:
            conn.close()
        os.chmod(temporary, 0o644)  # mkstemp creates 0600; the catalog is a shipped resource
        os.replace(temporary, db_path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)

    size_mb = os.path.getsize(db_path) / (1024 * 1024)
    print(f"\nDone. Database: {db_path} ({size_mb:.1f} MB)")
    print(f"Total foods: {total_foods:,}")
    for source, count in sources:
        print(f"  {source}: {count:,}")
    return total_foods


def main():
    build(
        off_path=discover_open_food_facts_path(),
        reference_data_version=normalize_whitespace(os.environ.get("NOMVA_USDA_DATASETS")),
        previous_db=normalize_whitespace(os.environ.get("NOMVA_PREVIOUS_FOOD_DB")),
    )


if __name__ == "__main__":
    main()
