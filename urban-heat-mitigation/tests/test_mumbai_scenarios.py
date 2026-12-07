"""
Test suite for the independent Mumbai Scenarios (Powai Tree Plantation
& Alternative Greenery) backend module.
"""

import unittest
from fastapi.testclient import TestClient

from api.main import app

client = TestClient(app)


class TestMumbaiScenariosApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from api.services.database_service import test_connection
        cls.db_available = test_connection()

    def test_overview_endpoint(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        res = client.get("/api/v1/mumbai-scenarios/overview")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["study_area"], "Powai, Mumbai, Maharashtra, India")
        self.assertEqual(data["total_study_zones"], 361)
        self.assertGreater(data["potential_plantation_candidates"], 0)
        self.assertGreater(data["alternative_greenery_opportunities"], 0)
        self.assertIn("disclaimer", data)
        self.assertIn("heat_statistics", data)
        self.assertIn("vegetation_statistics", data)

    def test_zones_and_single_zone_detail(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        res = client.get("/api/v1/mumbai-scenarios/zones")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["count"], 361)
        self.assertEqual(data["geojson"]["type"], "FeatureCollection")
        first_zone = data["zones"][0]
        self.assertTrue(first_zone["is_provisional"])

        # Verify single zone detail & weighted score formula
        zid = first_zone["zone_id"]
        detail_res = client.get(f"/api/v1/mumbai-scenarios/zones/{zid}")
        self.assertEqual(detail_res.status_code, 200)
        detail = detail_res.json()
        sc = detail["scores"]
        self.assertTrue(sc["exposure_is_proxy"])
        expected = round(
            sc["heat_priority_score"] * 0.35
            + sc["vegetation_deficit_score"] * 0.25
            + sc["human_exposure_score"] * 0.20
            + sc["planting_suitability_score"] * 0.20,
            1,
        )
        self.assertAlmostEqual(sc["recommendation_score"], expected, delta=0.2)

    def test_zone_not_found(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        res = client.get("/api/v1/mumbai-scenarios/zones/NONEXISTENT_Z999")
        self.assertEqual(res.status_code, 404)

    def test_candidates_and_filters(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        res = client.get("/api/v1/mumbai-scenarios/candidates")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertGreater(data["count"], 100)
        first_id = data["candidates"][0]["candidate_id"]

        dres = client.get(f"/api/v1/mumbai-scenarios/candidates/{first_id}")
        self.assertEqual(dres.status_code, 200)
        cand = dres.json()
        self.assertIn("verification_required", cand)
        self.assertIn("evidence_source", cand)

        for cat in ("direct_tree", "rooftop_green", "vertical_greenery", "roadside_planter"):
            fres = client.get(f"/api/v1/mumbai-scenarios/candidates?category={cat}")
            self.assertEqual(fres.status_code, 200)
            fdata = fres.json()
            self.assertGreater(fdata["count"], 0, f"Expected candidates for category '{cat}'")

    def test_recommendations_and_no_intervention_cases(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        res = client.get("/api/v1/mumbai-scenarios/recommendations?limit=400")
        self.assertEqual(res.status_code, 200)
        recs = res.json()["recommendations"]
        self.assertEqual(len(recs), 361)
        no_int = [r for r in recs if r["primary_intervention"] == "No Suitable Intervention Identified"]
        self.assertGreater(len(no_int), 0, "Expected water/lush zones to not force interventions")
        for r in no_int:
            self.assertIn("No suitable intervention identified from currently available data.", r["recommendation_summary"])

    def test_layers_endpoint(self):
        if not self.db_available:
            self.skipTest("Database not reachable")
        for layer in ("heat", "vegetation", "recommendation", "buildings", "roads", "open_spaces", "water"):
            res = client.get(f"/api/v1/mumbai-scenarios/layers?layer={layer}")
            self.assertEqual(res.status_code, 200, f"Layer {layer} failed")
            data = res.json()
            self.assertEqual(data["type"], "FeatureCollection")
            self.assertGreater(len(data["features"]), 0)

        bad = client.get("/api/v1/mumbai-scenarios/layers?layer=invalid_layer")
        self.assertEqual(bad.status_code, 400)

    def test_planner_fields_and_find_best_spot(self):
        if not self.db_available:
            self.skipTest("Database not reachable")

        # 1. Single-zone match for 50 trees
        res_50 = client.get("/api/v1/mumbai-scenarios/find-best-spot?trees=50")
        self.assertEqual(res_50.status_code, 200)
        d50 = res_50.json()
        self.assertEqual(d50["status"], "single_zone_match")
        self.assertEqual(d50["trees_requested"], 50)
        self.assertEqual(d50["total_allocated_trees"], 50)
        self.assertIn("zoom_target", d50)
        self.assertGreater(len(d50["selected_zones"]), 0)
        self.assertGreater(len(d50["alternative_zones"]), 0)

        # Verify zone detail includes surroundings & site-aware species
        zid = d50["primary_zone_id"]
        zres = client.get(f"/api/v1/mumbai-scenarios/zones/{zid}")
        self.assertEqual(zres.status_code, 200)
        zdata = zres.json()
        self.assertIn(zdata["planner"]["suitability_level"], ("High", "Moderate", "Low"))
        self.assertIn("nearest_road_m", zdata["surroundings"])
        self.assertGreater(len(zdata["planner"]["species_recommendations"]["species"]), 0)

        # 2. Multi-zone match for large count (e.g. 2500 trees)
        res_multi = client.get("/api/v1/mumbai-scenarios/find-best-spot?trees=2500")
        self.assertEqual(res_multi.status_code, 200)
        d_multi = res_multi.json()
        self.assertIn(d_multi["status"], ("multi_zone_match", "partial_capacity"))
        self.assertGreater(len(d_multi["selected_zones"]), 1)

        # 3. Excessive count does not fabricate capacity
        res_huge = client.get("/api/v1/mumbai-scenarios/find-best-spot?trees=500000")
        self.assertEqual(res_huge.status_code, 200)
        dhuge = res_huge.json()
        self.assertEqual(dhuge["status"], "partial_capacity")
        self.assertEqual(dhuge["total_allocated_trees"], dhuge["total_estimated_powai_capacity"])

        # 4. Reject non-positive whole numbers
        res_bad = client.get("/api/v1/mumbai-scenarios/find-best-spot?trees=0")
        self.assertEqual(res_bad.status_code, 422)

    def test_zone_workspace_and_plantation_simulator(self):
        if not self.db_available:
            self.skipTest("Database not reachable")

        # 1. Open-ground zone workspace
        ws_res = client.get("/api/v1/mumbai-scenarios/zones/POWAI_Z313/workspace")
        self.assertEqual(ws_res.status_code, 200)
        ws = ws_res.json()
        self.assertEqual(ws["zone"]["zone_id"], "POWAI_Z313")
        for lkey in ("boundary", "buildings", "roads", "footpaths", "open_spaces", "water", "existing_vegetation", "potential_areas"):
            self.assertIn(lkey, ws["layers"])
            self.assertEqual(ws["layers"][lkey]["type"], "FeatureCollection")
        self.assertGreater(len(ws["opportunities"]), 0)
        self.assertGreater(len(ws["data_limitations"]), 0)

        opp = ws["opportunities"][0]
        sp = opp["recommended_species"][0]
        self.assertTrue(sp["image_url"].startswith("/plants/"))

        # 2. Valid simulation
        qty = min(10, opp["max_tree_capacity"])
        sim_res = client.post(
            "/api/v1/mumbai-scenarios/zones/POWAI_Z313/simulate",
            json={
                "opportunity_id": opp["opportunity_id"],
                "species_id": sp["species_id"],
                "tree_count": qty,
            },
        )
        self.assertEqual(sim_res.status_code, 200)
        sim = sim_res.json()
        self.assertTrue(sim["is_simulation"])
        self.assertEqual(sim["trees_placed"], qty)
        self.assertGreater(len(sim["proposed_trees_geojson"]["features"]), 0)
        self.assertIn("cost_per_sapling_inr", sim["cost_estimation"])
        self.assertIn("total_estimated_3yr_budget_inr", sim["cost_estimation"])
        self.assertGreaterEqual(sim["before_after"]["after_green_pct"], sim["before_after"]["existing_green_pct"])

        # 3. Reject quantity exceeding capacity
        over_res = client.post(
            "/api/v1/mumbai-scenarios/zones/POWAI_Z313/simulate",
            json={
                "opportunity_id": opp["opportunity_id"],
                "species_id": sp["species_id"],
                "tree_count": 999999,
            },
        )
        self.assertEqual(over_res.status_code, 400)

        # 4. Nonexistent zone 404
        missing_res = client.get("/api/v1/mumbai-scenarios/zones/POWAI_NOPE/workspace")
        self.assertEqual(missing_res.status_code, 404)


if __name__ == "__main__":
    unittest.main()
