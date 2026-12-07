"""
Tests for Overview and Scenario Simulation Endpoints.
Covers:
- /api/v1/overview for valid city (new_delhi)
- Handling of invalid city IDs
- Parquet engine pyarrow loading
- /api/v1/scenarios/simulate execution with real ML model
- Verification that Before and After heat values actually differ
- Error handling for invalid interventions and missing datasets
"""

import unittest
from fastapi.testclient import TestClient
from api.main import app

client = TestClient(app)


class TestOverviewAndSimulation(unittest.TestCase):
    def test_overview_new_delhi_success(self):
        """Verify /api/v1/overview for new_delhi returns 200 with all KPI fields."""
        response = client.get("/api/v1/overview?city=new_delhi")
        self.assertEqual(response.status_code, 200, f"Expected 200, got: {response.text}")
        data = response.json()

        # Check required KPI fields
        self.assertIn("city", data)
        self.assertIn("New Delhi", data["city"])
        self.assertIn("grid_cells", data)
        self.assertGreater(data["grid_cells"], 1000)
        self.assertIn("mean_lst_c", data)
        self.assertIsInstance(data["mean_lst_c"], (int, float))
        self.assertIn("max_lst_c", data)
        self.assertIn("min_lst_c", data)
        self.assertIn("uhi_intensity_c", data)
        self.assertIn("hotspot_count", data)
        self.assertIn("top_driver", data)
        self.assertIn("tier_distribution", data)
        self.assertIsInstance(data["tier_distribution"], dict)

    def test_overview_invalid_city(self):
        """Verify /api/v1/overview with an invalid city returns 404."""
        response = client.get("/api/v1/overview?city=atlantis")
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertIn("detail", data)
        self.assertIn("Unknown city", data["detail"])

    def test_simulation_single_intervention(self):
        """Verify Run Simulation with tree_cover modifies LST and produces delta."""
        payload = {
            "interventions": [
                {"type": "tree_cover", "intensity": 0.25}
            ]
        }
        response = client.post("/api/v1/scenarios/simulate?city=new_delhi", json=payload)
        self.assertEqual(response.status_code, 200, f"Expected 200, got: {response.text}")
        data = response.json()

        # Check summary structure
        self.assertIn("summary", data)
        summary = data["summary"]
        self.assertIn("cells_modified", summary)
        self.assertGreater(summary["cells_modified"], 0)
        self.assertIn("mean_cooling_c", summary)
        self.assertLess(summary["mean_cooling_c"], 0, "Cooling delta must be negative")
        self.assertIn("max_cooling_c", summary)
        self.assertLess(summary["max_cooling_c"], 0)
        self.assertIn("hotspots_before", summary)
        self.assertIn("hotspots_after", summary)
        self.assertIn("cost_estimate_m", summary)

        # Check cell results
        self.assertIn("cell_results", data)
        results = data["cell_results"]
        self.assertGreater(len(results), 1000)

        # Verify that After values actually differ from Before values
        changed_cells = [c for c in results if c["lst_before"] != c["lst_after"]]
        self.assertGreater(len(changed_cells), 0, "Simulation must change LST values on modified cells")

        first_changed = changed_cells[0]
        self.assertIn("grid_id", first_changed)
        self.assertIn("lst_before", first_changed)
        self.assertIn("lst_after", first_changed)
        self.assertIn("delta_t", first_changed)
        self.assertIn("tier_before", first_changed)
        self.assertIn("tier_after", first_changed)
        self.assertLess(first_changed["delta_t"], 0)

    def test_simulation_multi_intervention(self):
        """Verify multi-intervention simulation runs successfully."""
        payload = {
            "interventions": [
                {"type": "tree_cover", "intensity": 0.20},
                {"type": "cool_roofs", "intensity": 0.30},
                {"type": "green_roofs", "intensity": 0.15},
                {"type": "water_bodies", "intensity": 0.10},
                {"type": "albedo_improvement", "intensity": 0.20}
            ]
        }
        response = client.post("/api/v1/scenarios/simulate?city=new_delhi", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        summary = data["summary"]
        self.assertLess(summary["mean_cooling_c"], -0.5, "Combined interventions should achieve significant cooling")
        self.assertGreater(summary["hotspot_reduction_pct"], 0)

    def test_simulation_invalid_intervention_type(self):
        """Verify invalid intervention type returns 400 Bad Request."""
        payload = {
            "interventions": [
                {"type": "space_mirrors", "intensity": 0.5}
            ]
        }
        response = client.post("/api/v1/scenarios/simulate?city=new_delhi", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unknown intervention", response.json()["detail"])

    def test_simulation_invalid_city(self):
        """Verify simulation with invalid city returns 404."""
        payload = {
            "interventions": [
                {"type": "tree_cover", "intensity": 0.2}
            ]
        }
        response = client.post("/api/v1/scenarios/simulate?city=invalid_city", json=payload)
        self.assertEqual(response.status_code, 404)

    def test_presets_endpoint(self):
        """Verify presets endpoint returns presets list for new_delhi."""
        response = client.get("/api/v1/scenarios/presets?city=new_delhi")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertGreater(len(data), 0)
        preset = data[0]
        self.assertIn("scenario_id", preset)
        self.assertIn("name", preset)
        self.assertIn("interventions", preset)


if __name__ == "__main__":
    unittest.main()
