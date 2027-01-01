from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_db  # noqa: E402


def nutrient(value, unit="g", source="packaging", **extra):
    return {"value": value, "unit": unit, "source": source, "source_per": "serving", **extra}


def product(nutrients=None, per="100g", preparation="as_sold", **fields):
    """A product as the export stores it since schema 1003: no legacy nutriments."""
    result = {"code": "0099", "countries_tags": ["en:united-states"], "product_name": "Trail mix",
              "serving_quantity": 40, "serving_size": "40 g", "schema_version": 1004}
    if nutrients is not None:
        result["nutrition"] = {"aggregated_set": {"per": per, "preparation": preparation, "nutrients": nutrients}}
    result.update(fields)
    return result


def read(*args, **fields):
    return build_db.off_food_from_product(product(*args, **fields))


KCAL = {"energy-kcal": nutrient(500, "kcal")}


class AggregatedSetTests(unittest.TestCase):
    def test_every_stored_nutrient_is_scaled_to_the_serving_in_its_column_unit(self):
        food = read({
            "energy-kcal": nutrient(500, "kcal"), "proteins": nutrient(10), "carbohydrates": nutrient(50),
            "fat": nutrient(30), "fiber": nutrient(5), "sugars": nutrient(20), "sodium": nutrient(0.5),
            "saturated-fat": nutrient(4), "trans-fat": nutrient(0.5), "cholesterol": nutrient(0.01),
            "added-sugars": nutrient(15), "vitamin-d": nutrient(0.000005), "calcium": nutrient(0.1),
            "iron": nutrient(0.002), "potassium": nutrient(0.4), "vitamin-a": nutrient(0.0003),
            "vitamin-c": nutrient(0.03), "vitamin-b12": nutrient(0.000002), "vitamin-b9": nutrient(0.0001),
            "magnesium": nutrient(0.05), "zinc": nutrient(0.003),
        })
        expected = {
            "calories": 200, "protein_g": 4, "carbs_g": 20, "fat_g": 12, "fiber_g": 2, "sugar_g": 8,
            "sodium_mg": 200, "saturated_fat_g": 1.6, "trans_fat_g": 0.2, "cholesterol_mg": 4,
            "added_sugar_g": 6, "vitamin_d_mcg": 2, "calcium_mg": 40, "iron_mg": 0.8, "potassium_mg": 160,
            "vitamin_a_mcg_rae": 120, "vitamin_c_mg": 12, "vitamin_b12_mcg": 0.8, "folate_mcg_dfe": 40,
            "magnesium_mg": 20, "zinc_mg": 1.2,
        }
        for column, amount in expected.items():
            with self.subTest(column=column):
                self.assertAlmostEqual(food[column], amount)
        self.assertEqual((food["serving_g"], food["serving_desc"]), (40, "40 g"))

    def test_both_formats_give_the_same_food(self):
        legacy = read(nutriments={"energy-kcal_100g": 500, "energy-kcal_unit": "kcal", "proteins_100g": 10,
                                  "proteins_unit": "g", "sodium_100g": 0.5, "sodium_unit": "g"})
        current = read({**KCAL, "proteins": nutrient(10), "sodium": nutrient(0.5)})
        self.assertEqual(legacy, current)

    def test_mass_units(self):
        for value, unit in ((0.5, "g"), (500, "mg"), (500_000, "mcg"), (500_000, "µg"), (500_000, "μg"),
                            (500_000, "ug")):
            with self.subTest(unit=unit):
                self.assertAlmostEqual(read({**KCAL, "sodium": nutrient(value, unit)})["sodium_mg"], 200)

    def test_unknown_units_drop_the_nutrient_instead_of_guessing(self):
        for unit in ("% DV", "IU", "", None, "kcal"):
            with self.subTest(unit=unit):
                self.assertIsNone(read({**KCAL, "calcium": nutrient(20, unit)})["calcium_mg"])

    def test_energy_units_and_preference(self):
        kcal, kilojoules = nutrient(500, "kcal"), nutrient(418.4, "kJ")
        computed = nutrient(480, "kcal", modifier="~")
        for name, nutrients, calories in (
            ("stated kcal wins over kJ", {"energy-kcal": kcal, "energy-kj": kilojoules}, 200),
            ("kJ is converted", {"energy-kj": kilojoules}, 40),
            ("generic energy is kJ", {"energy": kilojoules}, 40),
            ("stated kJ wins over computed kcal", {"energy-kcal": computed, "energy-kj": kilojoules}, 40),
            ("energy computed from label macros is used", {"energy-kcal": computed}, 192),
        ):
            with self.subTest(name):
                self.assertAlmostEqual(read(nutrients)["calories"], calories)

    def test_per_100ml_scales_with_the_serving_and_labels_the_fallback(self):
        drink = read({"energy-kcal": nutrient(40, "kcal")}, per="100ml", serving_quantity=355, serving_size="355 ml")
        self.assertAlmostEqual(drink["calories"], 142)
        for per in ("100g", "100ml"):
            with self.subTest(per=per):
                food = read(KCAL, per=per, serving_quantity=None, serving_size=None)
                self.assertEqual((food["calories"], food["serving_g"], food["serving_desc"], food["portion_basis"]),
                                 (500, 100.0, per, "grams"))

    def test_other_bases_and_prepared_amounts_are_not_read(self):
        for per in ("serving", "1kg", None):
            with self.subTest(per=per):
                food = read(KCAL, per=per)
                self.assertIsNone(food["calories"])
                self.assertEqual(build_db.off_insert_problem(food), "unsupported nutrition basis")
        food = read(KCAL, preparation="prepared")
        self.assertEqual(build_db.off_insert_problem(food), "prepared nutrition only")

    def test_explicit_zero_is_kept_and_missing_stays_missing(self):
        food = read({**KCAL, "sugars": nutrient(0), "sodium": nutrient(0)})
        self.assertEqual((food["sugar_g"], food["sodium_mg"]), (0, 0))
        self.assertIsNone(food["fiber_g"])

    def test_value_computed_is_never_read(self):
        # Real case: 39.4 kcal per 100 ml beside value_computed 156, which is per 355 ml can.
        cola = read({"energy-kcal": nutrient(39.4, "kcal", value_computed=156)}, per="100ml", serving_quantity=100)
        self.assertAlmostEqual(cola["calories"], 39.4)
        zero = read({"energy-kcal": nutrient(0, "kcal", value_computed=280)})
        self.assertEqual(zero["calories"], 0)
        self.assertEqual(build_db.off_insert_problem(zero), "zero calories")
        only_computed = {"unit": "kcal", "source": "packaging", "value_computed": 280}
        self.assertIsNone(read({"energy-kcal": only_computed})["calories"])

    def test_ingredient_estimates_are_not_label_data(self):
        food = read({**KCAL, "added-sugars": nutrient(15.9, source="estimate", modifier="~")})
        self.assertIsNone(food["added_sugar_g"])
        food = read({"energy-kcal": nutrient(51, "kcal", source="estimate", modifier="~")})
        self.assertIsNone(food["calories"])
        self.assertEqual(build_db.off_insert_problem(food), "estimated energy only")

    def test_malformed_nutrition_is_skipped_without_crashing(self):
        for fields in ({"nutrition": None}, {"nutrition": []}, {"nutrition": {"aggregated_set": None}},
                       {"nutrition": {"aggregated_set": {"per": "100g", "nutrients": []}}}, {"nutriments": None}):
            with self.subTest(fields=fields):
                self.assertEqual(build_db.off_insert_problem(read(**fields)), "no nutrition")
        for bad in (None, 5, nutrient("abc", "kcal"), nutrient(-5, "kcal")):
            with self.subTest(bad=bad):
                self.assertEqual(build_db.off_insert_problem(read({"energy-kcal": bad})), "no energy")


class PrecedenceTests(unittest.TestCase):
    def test_legacy_energy_keeps_the_whole_legacy_panel(self):
        new = {"energy-kcal": nutrient(900, "kcal"), "proteins": nutrient(90), "fiber": nutrient(9)}
        food = read(new, nutriments={"energy-kcal_serving": 210, "proteins_serving": 7})
        self.assertEqual((food["calories"], food["protein_g"], food["fiber_g"]), (210, 7, None))
        self.assertEqual(read(new, nutriments={"energy-kcal_100g": 0})["calories"], 0)

    def test_legacy_without_energy_gives_way_to_a_usable_aggregated_set(self):
        for legacy in ({}, {"nova-group_100g": 4}, {"energy-kcal_100g": ""}):
            with self.subTest(legacy=legacy):
                self.assertAlmostEqual(read(KCAL, nutriments=legacy)["calories"], 200)

    def test_legacy_micronutrients_survive_when_neither_format_has_energy(self):
        food = read({"proteins": nutrient(10)}, nutriments={"vitamin-c_serving": 6, "vitamin-c_unit": "mg"})
        self.assertEqual((food["vitamin_c_mg"], food["protein_g"]), (6, None))


class SkipReasonTests(unittest.TestCase):
    def test_skips_are_counted_and_logged_by_reason(self):
        products = [
            product(KCAL),
            product(KCAL, code="0100", countries_tags=["en:france"]),
            # The quoted tag appears in the line, but not as a country.
            product(KCAL, code="0101", countries_tags=["en:france"], labels_tags=["en:us"]),
            product(KCAL, code=""),
            product(KCAL, code="0102", product_name=""),
            product({"energy-kcal": nutrient(0, "kcal")}, code="0103"),
            product({"proteins": nutrient(3)}, code="0104"),
            product(code="0105"),
        ]
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as connection:
            path = Path(directory) / "off.jsonl"
            path.write_text("".join(json.dumps(item) + "\n" for item in products), encoding="utf-8")
            build_db.create_schema(connection)
            log = io.StringIO()
            with redirect_stdout(log):
                summary = build_db.merge_open_food_facts(connection, str(path))
            self.assertEqual(connection.execute("SELECT barcode, calories FROM foods").fetchall(), [("99", 200.0)])
        self.assertEqual(summary["skip_reasons"], {
            "not sold in the US": 2, "no barcode": 1, "no name": 1, "zero calories": 1, "no energy": 1,
            "no nutrition": 1,
        })
        self.assertEqual(summary["skipped"], sum(summary["skip_reasons"].values()))
        self.assertIn("  not sold in the US: 2\n", log.getvalue())


if __name__ == "__main__":
    unittest.main()
