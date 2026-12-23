import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ocibill  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")
P = ocibill.Prices(dict(ocibill.SNAPSHOT_USD), "test")
H = ocibill.HOURS_PER_MONTH


def rc(address, type_, actions, before=None, after=None, mode="managed"):
    return {"address": address, "type": type_, "mode": mode,
            "change": {"actions": actions, "before": before, "after": after}}


def plan(*changes):
    return {"format_version": "1.2", "resource_changes": list(changes)}


def vm(shape, ocpus, mem=None, boot=None, vpus=None):
    attrs = {"shape": shape, "shape_config": [{"ocpus": ocpus, "memory_in_gbs": mem}],
             "source_details": [{"boot_volume_size_in_gbs": boot, "boot_volume_vpus_per_gb": vpus}]}
    return attrs


def delta(p):
    rows, _ = ocibill.analyse(p, P)
    return round(ocibill.totals(rows), 2)


class ShapeTests(unittest.TestCase):
    def test_shape_family(self):
        self.assertEqual(ocibill.shape_family("VM.Standard.E4.Flex"), "E4")
        self.assertEqual(ocibill.shape_family("VM.Standard.A1.Flex"), "A1")
        self.assertEqual(ocibill.shape_family("VM.DenseIO.E5.Flex"), "DenseIO.E5")
        self.assertEqual(ocibill.shape_family("BM.Standard.E4.128"), "E4")
        self.assertIsNone(ocibill.shape_family("VM.GPU.A10.1"))
        self.assertIsNone(ocibill.shape_family(None))

    def test_e4_instance_math(self):
        est = ocibill.estimate("oci_core_instance", vm("VM.Standard.E4.Flex", 2, 16), P)
        compute = 2 * 0.025 * H + 16 * 0.0015 * H
        boot = 50 * 0.0255 + 50 * 10 * 0.0017
        self.assertAlmostEqual(est.monthly, compute + boot, places=6)

    def test_default_memory_and_bare_metal(self):
        flex = ocibill.estimate("oci_core_instance", vm("VM.Standard.E5.Flex", 1), P)
        self.assertIn("16 GB RAM", " ".join(d for d, _ in flex.lines))
        a1 = ocibill.estimate("oci_core_instance", vm("VM.Standard.A1.Flex", 2), P)
        self.assertIn("12 GB RAM", " ".join(d for d, _ in a1.lines))
        bm = ocibill.estimate("oci_core_instance", {"shape": "BM.Standard.E4.128"}, P)
        self.assertTrue(bm.priced)
        self.assertIn("128 OCPU", bm.lines[0][0])

    def test_unknown_shape_not_priced(self):
        est = ocibill.estimate("oci_core_instance", vm("VM.GPU.A10.1", 15), P)
        self.assertFalse(est.priced)
        self.assertIn("not in ocibill's price map", est.note)


class ResourceTests(unittest.TestCase):
    def test_volume_vpus(self):
        est = ocibill.estimate("oci_core_volume", {"size_in_gbs": 100, "vpus_per_gb": 0}, P)
        self.assertAlmostEqual(est.monthly, 100 * 0.0255)
        est = ocibill.estimate("oci_core_volume", {"size_in_gbs": 100}, P)   # default 10 VPU
        self.assertAlmostEqual(est.monthly, 100 * 0.0255 + 100 * 10 * 0.0017)

    def test_load_balancer(self):
        est = ocibill.estimate("oci_load_balancer_load_balancer",
                              {"shape": "flexible", "shape_details": [{"minimum_bandwidth_in_mbps": 50}]}, P)
        self.assertAlmostEqual(est.monthly, 0.0113 * H + 50 * 0.0001 * H)
        legacy = ocibill.estimate("oci_load_balancer_load_balancer", {"shape": "100Mbps"}, P)
        self.assertFalse(legacy.priced)

    def test_autonomous_db(self):
        base = {"compute_model": "ECPU", "compute_count": 2, "data_storage_size_in_gb": 0}
        self.assertAlmostEqual(ocibill.estimate("oci_database_autonomous_database", base, P).monthly,
                               2 * 0.336 * H)
        byol = dict(base, license_model="BRING_YOUR_OWN_LICENSE")
        self.assertAlmostEqual(ocibill.estimate("oci_database_autonomous_database", byol, P).monthly,
                               2 * 0.0807 * H)
        lh = dict(base, db_workload="LH")
        self.assertAlmostEqual(ocibill.estimate("oci_database_autonomous_database", lh, P).monthly,
                               2 * 0.336 * H)
        vec = dict(base, db_workload="VEC")
        self.assertAlmostEqual(ocibill.estimate("oci_database_autonomous_database", vec, P).monthly,
                               2 * 0.0807 * H)
        ajd = ocibill.estimate("oci_database_autonomous_database", dict(base, db_workload="AJD"), P)
        self.assertFalse(ajd.priced)
        free = ocibill.estimate("oci_database_autonomous_database", {"is_free_tier": True}, P)
        self.assertEqual((free.monthly, free.priced), (0, True))

    def test_oke(self):
        self.assertAlmostEqual(
            ocibill.estimate("oci_containerengine_cluster", {"type": "ENHANCED_CLUSTER"}, P).monthly, 0.1 * H)
        self.assertEqual(
            ocibill.estimate("oci_containerengine_cluster", {"type": "BASIC_CLUSTER"}, P).monthly, 0)
        pool = {"node_shape": "VM.Standard.E4.Flex", "node_shape_config": [{"ocpus": 1, "memory_in_gbs": 8}],
                "node_config_details": [{"size": 3}]}
        est = ocibill.estimate("oci_containerengine_node_pool", pool, P)
        one_node = 0.025 * H + 8 * 0.0015 * H + 50 * 0.0255 + 50 * 10 * 0.0017
        self.assertAlmostEqual(est.monthly, 3 * one_node)

    def test_free_usage_and_unknown(self):
        self.assertEqual(ocibill.estimate("oci_core_vcn", {"x": 1}, P).monthly, 0)
        self.assertFalse(ocibill.estimate("oci_objectstorage_bucket", {"x": 1}, P).priced)
        self.assertIsNone(ocibill.estimate("oci_something_new", {"x": 1}, P))


class PlanTests(unittest.TestCase):
    def test_create_update_delete_replace(self):
        small, big = vm("VM.Standard.E4.Flex", 1, 8), vm("VM.Standard.E4.Flex", 4, 32)
        s = ocibill.estimate("oci_core_instance", small, P).monthly
        b = ocibill.estimate("oci_core_instance", big, P).monthly
        self.assertEqual(delta(plan(rc("oci_core_instance.a", "oci_core_instance", ["create"], None, small))),
                         round(s, 2))
        self.assertEqual(delta(plan(rc("oci_core_instance.a", "oci_core_instance", ["update"], small, big))),
                         round(b - s, 2))
        self.assertEqual(delta(plan(rc("oci_core_instance.a", "oci_core_instance", ["delete"], small, None))),
                         round(-s, 2))
        self.assertEqual(delta(plan(rc("oci_core_instance.a", "oci_core_instance", ["delete", "create"],
                                       small, small))), 0)

    def test_skips_noop_data_and_non_oci(self):
        p = plan(rc("oci_core_volume.v", "oci_core_volume", ["no-op"], {}, {}),
                 rc("data.oci_core_images.i", "oci_core_images", ["read"], mode="data"),
                 rc("aws_instance.x", "aws_instance", ["create"], None, {"instance_type": "t3.micro"}),
                 rc("oci_new_thing.y", "oci_new_thing", ["create"], None, {"a": 1}))
        rows, skipped = ocibill.analyse(p, P)
        self.assertEqual(rows, [])
        self.assertEqual(skipped, ["oci_new_thing.y"])

    def test_unpriced_rows_excluded_from_total(self):
        p = plan(rc("oci_objectstorage_bucket.b", "oci_objectstorage_bucket", ["create"], None, {"n": 1}))
        rows, _ = ocibill.analyse(p, P)
        self.assertFalse(rows[0].priced)
        self.assertEqual(ocibill.totals(rows), 0)

    def test_not_a_plan(self):
        with self.assertRaises(ValueError):
            ocibill.analyse({"foo": 1}, P)


class StringNumberTests(unittest.TestCase):
    """The OCI provider renders many numbers as strings in plan JSON."""

    def test_num(self):
        self.assertEqual(ocibill.num("50"), 50.0)
        self.assertEqual(ocibill.num(2), 2.0)
        self.assertIsNone(ocibill.num("abc"))
        self.assertIsNone(ocibill.num(True))
        self.assertIsNone(ocibill.num(None))

    def test_string_sizes_priced_same_as_numbers(self):
        as_str = ocibill.estimate("oci_core_volume", {"size_in_gbs": "100", "vpus_per_gb": "20"}, P)
        as_num = ocibill.estimate("oci_core_volume", {"size_in_gbs": 100, "vpus_per_gb": 20}, P)
        self.assertAlmostEqual(as_str.monthly, as_num.monthly)
        inst = ocibill.estimate("oci_core_instance", vm("VM.Standard.E4.Flex", "2", "16", "100", "20"), P)
        self.assertIn("2 OCPU", inst.lines[0][0])
        self.assertIn("100 GB x 20 VPU", inst.lines[3][0])


class UsageTests(unittest.TestCase):
    def test_bucket_with_and_without_usage(self):
        p = plan(rc("oci_objectstorage_bucket.b", "oci_objectstorage_bucket", ["create"], None, {"n": 1}))
        rows, _ = ocibill.analyse(p, P)
        self.assertFalse(rows[0].priced)
        usage = {"resources": {"oci_objectstorage_bucket.b": {"storage_gb": 1000, "requests_10k": 10}}}
        rows, _ = ocibill.analyse(p, P, usage)
        self.assertTrue(rows[0].priced)
        self.assertAlmostEqual(rows[0].delta, 1000 * 0.0255 + 10 * 0.0034)

    def test_file_storage_usage(self):
        est = ocibill.estimate("oci_file_storage_file_system", {"n": 1}, P, {"storage_gb": 100})
        self.assertAlmostEqual(est.monthly, 30.0)

    def test_egress_free_allowance(self):
        rows, _ = ocibill.analyse(plan(), P, {"outbound_data_transfer_gb": 5000})
        self.assertEqual(rows[0].delta, 0)
        rows, _ = ocibill.analyse(plan(), P, {"outbound_data_transfer_gb": 20240})
        self.assertAlmostEqual(rows[0].delta, 10000 * 0.0085)

    def test_cli_usage_flag(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = ocibill.main([os.path.join(SAMPLES, "oci-plan.json"),
                                "--usage", os.path.join(SAMPLES, "usage.json"), "--format", "json"])
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        addrs = {r["address"]: r for r in data["resources"]}
        self.assertTrue(addrs["oci_objectstorage_bucket.backups"]["priced"])
        self.assertGreater(addrs["outbound data transfer"]["monthly_delta"], 0)


class AlwaysFreeTests(unittest.TestCase):
    def arm(self, ocpus, mem):
        return vm("VM.Standard.A1.Flex", ocpus, mem, "50")

    def test_within_free_tier_costs_nothing(self):
        p = plan(rc("oci_core_instance.a", "oci_core_instance", ["create"], None, self.arm(4, 24)))
        rows, _, free = ocibill.analyse(p, P, free_tier=True)
        self.assertAlmostEqual(ocibill.totals(rows), 0, places=6)
        self.assertEqual(free.warnings(), [])

    def test_going_over_warns_and_charges_only_the_excess(self):
        p = plan(rc("oci_core_instance.web", "oci_core_instance", ["no-op"], self.arm(2, 12), self.arm(2, 12)),
                 rc("oci_core_instance.api", "oci_core_instance", ["create"], None, self.arm(4, 24)))
        rows, _, free = ocibill.analyse(p, P, free_tier=True)
        over_ocpu = (6 * H - 3000) * 0.01
        over_mem = (36 * H - 18000) * 0.0015
        self.assertAlmostEqual(ocibill.totals(rows), over_ocpu + over_mem, places=6)
        warnings = " ".join(free.warnings())
        self.assertIn("Ampere A1 OCPU-hours", warnings)
        self.assertIn("goes over", warnings)

    def test_storage_and_load_balancer_allowance(self):
        p = plan(rc("oci_core_volume.v", "oci_core_volume", ["create"], None, {"size_in_gbs": "150"}),
                 rc("oci_load_balancer_load_balancer.lb", "oci_load_balancer_load_balancer", ["create"], None,
                    {"shape": "flexible", "shape_details": [{"minimum_bandwidth_in_mbps": 10}]}))
        rows, _, _ = ocibill.analyse(p, P, free_tier=True)
        self.assertAlmostEqual(ocibill.totals(rows), 0, places=6)

    def test_paid_shapes_unaffected(self):
        p = plan(rc("oci_core_instance.e5", "oci_core_instance", ["create"], None,
                    vm("VM.Standard.E5.Flex", 2, 16, "200")))
        plain, _ = ocibill.analyse(p, P)
        rows, _, _ = ocibill.analyse(p, P, free_tier=True)
        # only the 200 GB boot volume is covered
        covered = 200 * 0.0255 + 2000 * 0.0017
        self.assertAlmostEqual(ocibill.totals(rows), ocibill.totals(plain) - covered, places=6)

    def test_cli_free_tier(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = ocibill.main([os.path.join(SAMPLES, "always-free.json"), "--free-tier", "--format", "json"])
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(len(data["always_free"]["warnings"]), 2)
        self.assertAlmostEqual(data["monthly_delta"], 27.82)


class PriceApiTests(unittest.TestCase):
    def test_parse_price_api_takes_list_price_above_free_tier(self):
        doc = {"items": [
            {"partNumber": "B93297", "currencyCodeLocalizations": [
                {"currencyCode": "USD", "prices": [
                    {"model": "PAY_AS_YOU_GO", "value": 0, "rangeMin": 0, "rangeMax": 3000},
                    {"model": "PAY_AS_YOU_GO", "value": 0.01, "rangeMin": 3000}]},
                {"currencyCode": "EUR", "prices": [{"model": "PAY_AS_YOU_GO", "value": 0.0093}]}]},
            {"partNumber": "B1", "currencyCodeLocalizations": [
                {"currencyCode": "USD", "prices": [{"model": "MONTHLY_COMMIT", "value": 5}]}]}]}
        self.assertEqual(ocibill.parse_price_api(doc), {"B93297": 0.01})
        self.assertEqual(ocibill.parse_price_api(doc, "EUR"), {"B93297": 0.0093})

    def test_every_mapped_part_has_a_snapshot_price(self):
        parts = {p for pair in ocibill.SHAPE_PARTS.values() for p in pair}
        parts |= set(ocibill.BASEDB_EDITION_PARTS.values())
        self.assertFalse(parts - set(ocibill.SNAPSHOT_USD))


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ocibill.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_sample_text_markdown_json(self):
        path = os.path.join(SAMPLES, "oci-plan.json")
        code, out, _ = self.run_cli(path)
        self.assertEqual(code, 0)
        self.assertIn("monthly cost change +", out)
        code, out, _ = self.run_cli(path, "--format", "markdown")
        self.assertIn("| Change | Resource |", out)
        code, out, _ = self.run_cli(path, "--format", "json")
        data = json.loads(out)
        self.assertGreater(data["monthly_delta"], 1000)
        self.assertIn("oci_streaming_stream_pool.x", data["not_priced"])

    def test_fail_over(self):
        path = os.path.join(SAMPLES, "oci-plan.json")
        self.assertEqual(self.run_cli(path, "--fail-over", "100")[0], 1)
        self.assertEqual(self.run_cli(path, "--fail-over", "100000")[0], 0)
        self.assertEqual(self.run_cli(os.path.join(SAMPLES, "free-only.json"), "--fail-over", "0")[0], 0)

    def test_real_terraform_plan(self):
        """samples/real-oci-plan.json comes from `terraform plan` with the oracle/oci
        provider (examples/oci-demo); it stores sizes as strings like "500"."""
        code, out, _ = self.run_cli(os.path.join(SAMPLES, "real-oci-plan.json"), "--format", "json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        by = {r["address"]: r for r in data["resources"]}
        self.assertAlmostEqual(by["oci_core_volume.data"]["monthly_delta"], 21.25)
        self.assertAlmostEqual(by["oci_core_instance.app"]["monthly_delta"], 74.40)
        self.assertAlmostEqual(by["oci_load_balancer_load_balancer.public"]["monthly_delta"], 12.13)
        self.assertEqual(data["not_priced"], [])

    def test_bad_input(self):
        code, _, err = self.run_cli("/nonexistent/plan.json")
        self.assertEqual(code, 2)
        self.assertIn("ERROR", err)




class FakeTTY(io.StringIO):
    def isatty(self):
        return True


class ReviewAndCompareTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan(
            rc("oci_core_instance.old", "oci_core_instance", ["no-op"],
               before=vm("VM.Standard.E4.Flex", 1, 8), after=vm("VM.Standard.E4.Flex", 1, 8)),
            rc("oci_core_instance.web", "oci_core_instance", ["update"],
               before=vm("VM.Standard.E4.Flex", 1, 8), after=vm("VM.Standard.E4.Flex", 2, 16)))

    def test_current_bill_counts_unchanged_resources(self):
        one = ocibill.current_bill(plan(self.plan["resource_changes"][1]), P)
        both = ocibill.current_bill(self.plan, P)
        self.assertAlmostEqual(both, 2 * one, places=2)

    def test_change_percent(self):
        self.assertAlmostEqual(ocibill.change_percent(50, 200), 25.0)
        self.assertIsNone(ocibill.change_percent(50, 0))
        self.assertIn("new monthly spend", ocibill.compare_text(50, 0))

    def test_confirm_answers(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertTrue(ocibill.confirm(150, 100, stream=FakeTTY("y\n")))
            self.assertFalse(ocibill.confirm(150, 100, stream=FakeTTY("\n")))
            self.assertFalse(ocibill.confirm(150, 100, stream=io.StringIO("y\n")))  # no person
        self.assertIn("--yes", err.getvalue())

    def _run(self, *args):
        path = os.path.join(SAMPLES, "oci-plan.json")
        out, err = io.StringIO(), io.StringIO()
        old = sys.stdin
        sys.stdin = io.StringIO("")
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = ocibill.main([path, *args])
        finally:
            sys.stdin = old
        return code, out.getvalue()

    def test_confirm_over_stops_without_a_person(self):
        code, out = self._run("--confirm-over", "100")
        self.assertEqual(code, 3)
        self.assertIn("REVIEW", out)

    def test_confirm_over_yes_and_under_limit(self):
        self.assertEqual(self._run("--confirm-over", "100", "--yes")[0], 0)
        code, out = self._run("--confirm-over", "100000")
        self.assertEqual(code, 0)
        self.assertNotIn("REVIEW", out)

    def test_markdown_and_json_show_comparison(self):
        _, md = self._run("--format", "markdown", "--confirm-over", "100", "--yes")
        self.assertIn("Please review", md)
        self.assertIn("% on today's", md)
        _, js = self._run("--format", "json")
        data = json.loads(js)
        self.assertGreater(data["monthly_before"], 0)
        self.assertIsNotNone(data["change_percent"])
        self.assertFalse(data["needs_review"])


if __name__ == "__main__":
    unittest.main()
