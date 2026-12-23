#!/usr/bin/env python3
"""ocibill: know your cloud bill before you deploy.

Reads a Terraform plan (`terraform show -json`) and estimates how much each
change adds to or removes from your monthly bill. First provider: Oracle Cloud
Infrastructure (OCI), the cloud the popular estimators don't cover yet.

Nothing leaves your machine: ocibill only reads the plan file and a price list.
The bundled price list is a snapshot of Oracle's public price API; refresh it
with `ocibill --refresh-prices` (needs internet access to apexapps.oracle.com).

Usage:
    terraform show -json tfplan > plan.json
    ocibill plan.json                          # table, exit 0
    ocibill plan.json --format markdown        # for a PR comment
    ocibill plan.json --fail-over 100          # exit 1 if the bill grows > 100/month
    ocibill plan.json --confirm-over 100       # ask before going on if it grows > 100/month
"""
import argparse
import json
import os
import re
import sys
import urllib.request

__version__ = "0.4.0"

HOURS_PER_MONTH = 744          # Oracle's own cost estimator uses 744 hours/month
PRICE_API = "https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?currencyCode={cc}"
CACHE_PATH = os.path.join(os.path.expanduser("~"), ".cache", "ocibill", "oci-prices-{cc}.json")

# Snapshot of Oracle's public price list (pay-as-you-go list price, USD, above
# any free tier). Source: Oracle price API, retrieved 2026-12-18.
# part number -> price per unit
SNAPSHOT_DATE = "2026-12-18"
SNAPSHOT_USD = {
    # Compute (OCPU per hour / GB memory per hour)
    "B92306": 0.025, "B92307": 0.0015,      # Standard E3
    "B93113": 0.025, "B93114": 0.0015,      # Standard E4
    "B97384": 0.03, "B97385": 0.002,        # Standard E5
    "B111129": 0.03, "B111130": 0.002,      # Standard E6
    "B93297": 0.01, "B93298": 0.0015,       # Standard A1 (Ampere)
    "B109529": 0.014, "B109530": 0.002,     # Standard A2 (Ampere)
    "B93121": 0.025, "B93122": 0.0015,      # Dense I/O E4
    "B98202": 0.03, "B98203": 0.002,        # Dense I/O E5
    # Block storage (per GB per month)
    "B91961": 0.0255,                       # Block Volume storage
    "B91962": 0.0017,                       # Block Volume performance unit (per VPU per GB)
    "B89057": 0.3,                          # File Storage
    # Load balancer
    "B93030": 0.0113,                       # Flexible LB base, per hour
    "B93031": 0.0001,                       # Flexible LB bandwidth, per Mbps per hour
    # Kubernetes
    "B96545": 0.1,                          # OKE enhanced cluster, per cluster per hour
    "B96109": 0.015,                        # OKE virtual node, per node per hour
    # Autonomous Database (ECPU per hour, storage per GB per month)
    "B95702": 0.336, "B95704": 0.0807,      # Transaction Processing ECPU / BYOL
    "B95701": 0.336, "B95703": 0.0807,      # Lakehouse (DW) ECPU / BYOL
    "B95754": 0.0299,                       # Autonomous AI Database storage (ECPU model)
    "B113049": 0.0807,                      # Autonomous AI Vector Database ECPU
    # Base Database Service (ECPU per hour, storage per GB per month)
    "B112724": 0.0251,                      # compute infrastructure
    "B112725": 0.0538, "B112726": 0.1075, "B112727": 0.2218, "B112728": 0.0484,
    "B111584": 0.12,                        # database storage
    # Network
    "B95403": 2.75,                         # Network Firewall instance, per hour
    "B88327": 0.0085,                       # Outbound data transfer NA/EU/UK, per GB above 10 TB free
    # Object Storage
    "B91628": 0.0255,                       # Standard storage, per GB per month
    "B91627": 0.0034,                       # Requests, per 10,000 requests
}
FREE_EGRESS_GB = 10240                      # first 10 TB/month outbound is free (NA/EU/UK)

# OCI Always Free allowances per tenancy per month, by part number.
# (Always Free Autonomous Databases are handled through is_free_tier.)
ALWAYS_FREE = {
    "B93297": (3000, "Ampere A1 OCPU-hours"),          # = 4 OCPUs all month
    "B93298": (18000, "Ampere A1 memory GB-hours"),    # = 24 GB all month
    "B91961": (200, "GB of block + boot volume storage"),
    "B91962": (2000, "VPU-GB (200 GB at balanced 10 VPU)"),
    "B93030": (744, "flexible load balancer hours (1 LB)"),
    "B93031": (7440, "load balancer Mbps-hours (10 Mbps)"),
    "B91628": (10, "GB of Object Storage"),
}

# shape family -> (OCPU part, memory part)
SHAPE_PARTS = {
    "E3": ("B92306", "B92307"),
    "E4": ("B93113", "B93114"),
    "E5": ("B97384", "B97385"),
    "E6": ("B111129", "B111130"),
    "A1": ("B93297", "B93298"),
    "A2": ("B109529", "B109530"),
    "DenseIO.E4": ("B93121", "B93122"),
    "DenseIO.E5": ("B98202", "B98203"),
}

BASEDB_EDITION_PARTS = {
    "STANDARD_EDITION": "B112725",
    "ENTERPRISE_EDITION": "B112726",
    "ENTERPRISE_EDITION_HIGH_PERFORMANCE": "B112727",
    "ENTERPRISE_EDITION_EXTREME_PERFORMANCE": "B112727",
}

FREE_TYPES = {
    "oci_core_vcn", "oci_core_subnet", "oci_core_internet_gateway", "oci_core_nat_gateway",
    "oci_core_service_gateway", "oci_core_route_table", "oci_core_security_list",
    "oci_core_network_security_group", "oci_core_network_security_group_security_rule",
    "oci_core_drg", "oci_core_drg_attachment", "oci_core_volume_attachment",
    "oci_identity_compartment", "oci_identity_policy", "oci_identity_group",
    "oci_identity_dynamic_group", "oci_network_load_balancer_network_load_balancer",
    "oci_network_load_balancer_backend_set", "oci_network_load_balancer_listener",
    "oci_network_load_balancer_backend", "oci_load_balancer_backend_set",
    "oci_load_balancer_listener", "oci_load_balancer_backend", "oci_load_balancer_certificate",
    "oci_core_public_ip", "oci_kms_vault", "oci_kms_key", "oci_dns_record", "oci_dns_rrset",
    "oci_objectstorage_namespace_metadata", "oci_core_volume_backup_policy_assignment",
}

USAGE_BASED_TYPES = {
    "oci_functions_function": "charged per invocation and GB-second",
    "oci_apigateway_gateway": "charged per million API calls",
    "oci_streaming_stream": "charged per GB put/get and storage",
    "oci_logging_log": "charged per GB ingested above the free tier",
}


class Prices:
    def __init__(self, table, source):
        self.table = table
        self.source = source

    def get(self, part):
        if part not in self.table:
            raise KeyError(f"no price for part {part} in {self.source}")
        return self.table[part]


def load_prices(currency="USD"):
    cache = CACHE_PATH.format(cc=currency)
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            data = json.load(fh)
        return Prices(data["prices"], f"Oracle price API ({currency}), fetched {data['fetched']}")
    if currency != "USD":
        raise ValueError(f"no {currency} prices cached; run `ocibill --refresh-prices --currency {currency}`")
    return Prices(dict(SNAPSHOT_USD), f"bundled snapshot of Oracle's price list (USD, {SNAPSHOT_DATE})")


def parse_price_api(doc, currency="USD"):
    """Oracle price API JSON -> {part: list price above any free tier}."""
    out = {}
    for item in doc.get("items") or []:
        for loc in item.get("currencyCodeLocalizations") or []:
            if loc.get("currencyCode") != currency:
                continue
            values = [p.get("value") for p in loc.get("prices") or []
                      if p.get("model") == "PAY_AS_YOU_GO" and isinstance(p.get("value"), (int, float))]
            if values:
                out[item["partNumber"]] = max(values)
    return out


def refresh_prices(currency="USD"):
    import datetime
    with urllib.request.urlopen(PRICE_API.format(cc=currency), timeout=60) as resp:
        doc = json.load(resp)
    prices = parse_price_api(doc, currency)
    cache = CACHE_PATH.format(cc=currency)
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump({"fetched": datetime.date.today().isoformat(), "currency": currency,
                   "prices": prices}, fh)
    return cache, len(prices)


# --- per-resource pricing ----------------------------------------------------

class Estimate:
    """Monthly cost of one resource state, with the lines that make it up."""

    def __init__(self, monthly=0.0, lines=None, note=None, priced=True):
        self.monthly = monthly
        self.lines = lines or []      # (description, monthly)
        self.note = note
        self.priced = priced          # False = usage-based or unsupported
        self.meters = {}              # part number -> monthly quantity (for free tier)

    def add(self, desc, monthly, part=None, qty=None):
        self.lines.append((desc, monthly))
        self.monthly += monthly
        if part and qty:
            self.meters[part] = self.meters.get(part, 0.0) + qty


def num(value):
    """Numbers in OCI plans are often strings ("50"); return a float or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _first(block):
    """Terraform JSON renders nested blocks as lists of one dict."""
    if isinstance(block, list):
        return block[0] if block and isinstance(block[0], dict) else {}
    return block if isinstance(block, dict) else {}


def shape_family(shape):
    """`VM.Standard.E4.Flex` -> `E4`; `VM.DenseIO.E5.Flex` -> `DenseIO.E5`."""
    if not isinstance(shape, str):
        return None
    m = re.match(r"^(?:VM|BM)\.(Standard|DenseIO|Optimized)\d*\.([A-Z]\d+)", shape)
    if not m:
        return None
    family = m.group(2)
    return f"DenseIO.{family}" if m.group(1) == "DenseIO" else family


def _bm_fixed_size(shape):
    """`BM.Standard.E4.128` -> 128 OCPUs (bare metal has fixed size)."""
    m = re.match(r"^BM\.\w+\.[A-Z]\d+\.(\d+)$", shape or "")
    return int(m.group(1)) if m else None


def price_shape(est, prices, shape, ocpus, memory, label, count=1):
    fam = shape_family(shape)
    if fam not in SHAPE_PARTS:
        est.priced = False
        est.note = f"shape {shape!r} is not in ocibill's price map yet"
        return
    if ocpus is None:
        ocpus = _bm_fixed_size(shape)
    if ocpus is None:
        est.priced = False
        est.note = f"{shape}: set shape_config.ocpus so ocibill can price it"
        return
    if memory is None:
        # OCI default for flex shapes is 16 GB per OCPU (A1: 6 GB per OCPU)
        memory = ocpus * (6 if fam == "A1" else 16)
    cpu_part, mem_part = SHAPE_PARTS[fam]
    n = f"{count:g} x " if count != 1 else ""
    est.add(f"{label}{n}{shape} {ocpus:g} OCPU",
            count * ocpus * prices.get(cpu_part) * HOURS_PER_MONTH,
            cpu_part, count * ocpus * HOURS_PER_MONTH)
    est.add(f"{label}{n}{shape} {memory:g} GB RAM",
            count * memory * prices.get(mem_part) * HOURS_PER_MONTH,
            mem_part, count * memory * HOURS_PER_MONTH)


def price_block_volume(est, prices, size_gb, vpus, label):
    vpus = 10 if vpus is None else vpus
    est.add(f"{label}{size_gb:g} GB block storage", size_gb * prices.get("B91961"),
            "B91961", size_gb)
    if vpus:
        est.add(f"{label}{size_gb:g} GB x {vpus:g} VPU performance",
                size_gb * vpus * prices.get("B91962"), "B91962", size_gb * vpus)


def estimate_instance(attrs, prices):
    est = Estimate()
    cfg = _first(attrs.get("shape_config"))
    price_shape(est, prices, attrs.get("shape"), num(cfg.get("ocpus")), num(cfg.get("memory_in_gbs")), "")
    src = _first(attrs.get("source_details"))
    if est.priced:
        size = num(src.get("boot_volume_size_in_gbs")) or 50   # OCI default boot volume
        price_block_volume(est, prices, size, num(src.get("boot_volume_vpus_per_gb")), "boot: ")
    return est


def estimate_volume(attrs, prices):
    est = Estimate()
    size = num(attrs.get("size_in_gbs"))
    if size is None:
        return Estimate(note="size_in_gbs unknown until apply", priced=False)
    price_block_volume(est, prices, size, num(attrs.get("vpus_per_gb")), "")
    return est


def estimate_boot_volume(attrs, prices):
    return estimate_volume(attrs, prices)


def estimate_load_balancer(attrs, prices):
    est = Estimate()
    shape = attrs.get("shape")
    if shape != "flexible":
        return Estimate(note=f"legacy fixed LB shape {shape!r}: switch to 'flexible'", priced=False)
    details = _first(attrs.get("shape_details"))
    mbps = num(details.get("minimum_bandwidth_in_mbps")) or 10
    est.add("flexible load balancer (base)", prices.get("B93030") * HOURS_PER_MONTH,
            "B93030", HOURS_PER_MONTH)
    est.add(f"{mbps:g} Mbps minimum bandwidth", mbps * prices.get("B93031") * HOURS_PER_MONTH,
            "B93031", mbps * HOURS_PER_MONTH)
    return est


def estimate_autonomous_db(attrs, prices):
    if attrs.get("is_free_tier"):
        return Estimate(note="Always Free autonomous database")
    if attrs.get("compute_model") not in (None, "ECPU"):
        return Estimate(note=f"compute_model {attrs.get('compute_model')} not priced yet", priced=False)
    count = num(attrs.get("compute_count"))
    if count is None:
        return Estimate(note="set compute_count so ocibill can price it", priced=False)
    byol = attrs.get("license_model") == "BRING_YOUR_OWN_LICENSE"
    workload = attrs.get("db_workload") or "OLTP"
    parts = {"OLTP": ("B95702", "B95704"), "DW": ("B95701", "B95703"),
             "LH": ("B95701", "B95703"), "VEC": ("B113049", "B113049")}
    if workload not in parts:
        return Estimate(note=f"db_workload {workload} has its own price; not priced yet", priced=False)
    part = parts[workload][1 if byol else 0]
    est = Estimate()
    est.add(f"{count:g} ECPU{' (BYOL)' if byol else ''}", count * prices.get(part) * HOURS_PER_MONTH)
    gb = num(attrs.get("data_storage_size_in_gb"))
    if gb is None and num(attrs.get("data_storage_size_in_tbs")) is not None:
        gb = num(attrs["data_storage_size_in_tbs"]) * 1024
    if gb:
        # Oracle's ECPU billing docs map Autonomous DB storage to part B95754
        est.add(f"{gb:g} GB database storage", gb * prices.get("B95754"))
    return est


def estimate_db_system(attrs, prices):
    """Base Database Service VM DB system (ECPU-based flex shapes)."""
    est = Estimate()
    ecpus = num(attrs.get("compute_count")) or num(attrs.get("cpu_core_count"))
    if not ecpus:
        return Estimate(note="set compute_count so ocibill can price it", priced=False)
    edition = attrs.get("database_edition")
    part = ("B112728" if attrs.get("license_model") == "BRING_YOUR_OWN_LICENSE"
            else BASEDB_EDITION_PARTS.get(edition))
    if not part:
        return Estimate(note=f"database_edition {edition!r} not priced yet", priced=False)
    est.add(f"{ecpus:g} ECPU compute infrastructure", ecpus * prices.get("B112724") * HOURS_PER_MONTH)
    est.add(f"{ecpus:g} ECPU {edition or 'BYOL'}", ecpus * prices.get(part) * HOURS_PER_MONTH)
    gb = num(attrs.get("data_storage_size_in_gb"))
    if gb:
        est.add(f"{gb:g} GB database storage", gb * prices.get("B111584"))
    return est


def estimate_oke_cluster(attrs, prices):
    if attrs.get("type") == "ENHANCED_CLUSTER":
        est = Estimate()
        est.add("OKE enhanced cluster", prices.get("B96545") * HOURS_PER_MONTH)
        return est
    return Estimate(note="basic OKE cluster: control plane is free")


def estimate_node_pool(attrs, prices):
    est = Estimate()
    details = _first(attrs.get("node_config_details"))
    size = num(details.get("size"))
    if size is None:
        return Estimate(note="node_config_details.size unknown (autoscaled?)", priced=False)
    cfg = _first(attrs.get("node_shape_config"))
    price_shape(est, prices, attrs.get("node_shape"), num(cfg.get("ocpus")),
                num(cfg.get("memory_in_gbs")), "nodes: ", count=size)
    if est.priced:
        src = _first(attrs.get("node_source_details"))
        boot = num(src.get("boot_volume_size_in_gbs")) or 50
        price_block_volume(est, prices, boot * size, None, f"{size:g} boot volumes: ")
    return est


def estimate_network_firewall(attrs, prices):
    est = Estimate()
    est.add("network firewall instance", prices.get("B95403") * HOURS_PER_MONTH)
    return est


def estimate_file_system(attrs, prices, usage=None):
    gb = num((usage or {}).get("storage_gb"))
    if gb is None:
        return Estimate(note="usage-based: add storage_gb in a --usage file", priced=False)
    est = Estimate()
    est.add(f"{gb:g} GB file storage (from usage file)", gb * prices.get("B89057"))
    return est


def estimate_bucket(attrs, prices, usage=None):
    usage = usage or {}
    gb, req = num(usage.get("storage_gb")), num(usage.get("requests_10k"))
    if gb is None and req is None:
        return Estimate(note="usage-based: add storage_gb / requests_10k in a --usage file",
                        priced=False)
    est = Estimate()
    if gb:
        est.add(f"{gb:g} GB standard storage (from usage file)", gb * prices.get("B91628"),
                "B91628", gb)
    if req:
        est.add(f"{req:g} x 10k requests (from usage file)", req * prices.get("B91627"))
    return est


USAGE_ESTIMATORS = {
    "oci_objectstorage_bucket": estimate_bucket,
    "oci_file_storage_file_system": estimate_file_system,
}


ESTIMATORS = {
    "oci_core_instance": estimate_instance,
    "oci_core_volume": estimate_volume,
    "oci_core_boot_volume": estimate_boot_volume,
    "oci_load_balancer_load_balancer": estimate_load_balancer,
    "oci_load_balancer": estimate_load_balancer,
    "oci_database_autonomous_database": estimate_autonomous_db,
    "oci_database_db_system": estimate_db_system,
    "oci_containerengine_cluster": estimate_oke_cluster,
    "oci_containerengine_node_pool": estimate_node_pool,
    "oci_network_firewall_network_firewall": estimate_network_firewall,
}


def estimate(rtype, attrs, prices, usage=None):
    if not attrs:
        return Estimate()
    if rtype in USAGE_ESTIMATORS:
        return USAGE_ESTIMATORS[rtype](attrs, prices, usage)
    if rtype in ESTIMATORS:
        try:
            return ESTIMATORS[rtype](attrs, prices)
        except KeyError as exc:
            return Estimate(note=str(exc), priced=False)
    if rtype in FREE_TYPES:
        return Estimate(note="no charge")
    if rtype in USAGE_BASED_TYPES:
        return Estimate(note=f"usage-based: {USAGE_BASED_TYPES[rtype]}", priced=False)
    return None   # not an OCI resource ocibill knows about


# --- plan driver -------------------------------------------------------------

class Row:
    def __init__(self, address, rtype, action, before, after):
        self.address = address
        self.type = rtype
        self.action = action
        self.before = before
        self.after = after

    @property
    def delta(self):
        b = self.before.monthly if self.before else 0.0
        a = self.after.monthly if self.after else 0.0
        return a - b

    @property
    def priced(self):
        return all(e.priced for e in (self.before, self.after) if e is not None)

    @property
    def note(self):
        for e in (self.after, self.before):
            if e is not None and e.note:
                return e.note
        return ""


def _action(actions):
    if "delete" in actions and "create" in actions:
        return "replace"
    for a in ("create", "delete", "update"):
        if a in actions:
            return a
    return None


def load_usage(path):
    """Usage file: {"resources": {address: {...}}, "outbound_data_transfer_gb": N}."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("usage file must be a JSON object")
    return data


def egress_row(usage, prices):
    gb = num((usage or {}).get("outbound_data_transfer_gb"))
    if gb is None:
        return None
    est = Estimate()
    billable = max(0.0, gb - FREE_EGRESS_GB)
    est.add(f"{gb:g} GB outbound ({FREE_EGRESS_GB:g} GB free, {billable:g} GB billable)",
            billable * prices.get("B88327"))
    return Row("outbound data transfer", "usage", "usage", None, est)


class FreeTier:
    """What the Always Free allowance covers before and after the plan."""

    def __init__(self, before_meters, after_meters, prices):
        self.before = before_meters
        self.after = after_meters
        self.prices = prices

    def covered(self, meters):
        total = 0.0
        for part, (allowance, _) in ALWAYS_FREE.items():
            total += min(meters.get(part, 0.0), allowance) * self.prices.get(part)
        return total

    def row(self):
        b, a = self.covered(self.before), self.covered(self.after)
        if not b and not a:
            return None
        before = Estimate(-b, [("covered by Always Free", -b)])
        after = Estimate(-a, [("covered by Always Free", -a)])
        return Row("Always Free allowance", "free-tier", "free", before, after)

    def warnings(self):
        out = []
        for part, (allowance, label) in ALWAYS_FREE.items():
            b, a = self.before.get(part, 0.0), self.after.get(part, 0.0)
            if b <= allowance < a:
                out.append(f"this change goes over the Always Free {label}: "
                           f"{a:,.0f} needed, {allowance:,.0f} free")
            elif a > allowance and a > b:
                out.append(f"already over the Always Free {label}; this adds {a - b:,.0f} more")
        return out


def _add_meters(total, est):
    if est is not None:
        for part, qty in est.meters.items():
            total[part] = total.get(part, 0.0) + qty


def analyse(plan, prices, usage=None, free_tier=False):
    """Return (rows, skipped) and, with free_tier, also a FreeTier summary."""
    if not isinstance(plan, dict) or ("resource_changes" not in plan and "format_version" not in plan):
        raise ValueError("not a Terraform plan JSON (use `terraform show -json <planfile>`)")
    per_resource = (usage or {}).get("resources") or {}
    rows, skipped = [], []
    world_before, world_after = {}, {}
    for rc in plan.get("resource_changes") or []:
        if rc.get("mode") == "data":
            continue
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        action = _action(actions)
        if free_tier and actions == ["no-op"]:
            # unchanged resources still use up the Always Free allowance
            est = estimate(rc.get("type", ""), change.get("after") or change.get("before"),
                           prices, per_resource.get(rc["address"]))
            _add_meters(world_before, est)
            _add_meters(world_after, est)
            continue
        if not action:
            continue
        rtype = rc.get("type", "")
        use = per_resource.get(rc["address"])
        before = estimate(rtype, change.get("before"), prices, use) if action != "create" else None
        after = estimate(rtype, change.get("after"), prices, use) if action != "delete" else None
        if (before is None and action != "create") or (after is None and action != "delete"):
            if rtype.startswith("oci_"):
                skipped.append(rc["address"])
            continue
        rows.append(Row(rc["address"], rtype, action, before, after))
        _add_meters(world_before, before)
        _add_meters(world_after, after)
    egress = egress_row(usage, prices)
    if egress:
        rows.append(egress)
    if not free_tier:
        return rows, skipped
    free = FreeTier(world_before, world_after, prices)
    free_row = free.row()
    if free_row:
        rows.append(free_row)
    return rows, skipped, free


def current_bill(plan, prices, usage=None):
    """Monthly cost of every priced resource the plan manages, before the change."""
    per_resource = (usage or {}).get("resources") or {}
    total = 0.0
    for rc in (plan or {}).get("resource_changes") or []:
        if rc.get("mode") == "data":
            continue
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if actions == ["create"] or not change.get("before"):
            continue
        est = estimate(rc.get("type", ""), change.get("before"), prices,
                       per_resource.get(rc.get("address")))
        if est is not None and est.priced:
            total += est.monthly
    return total


def change_percent(delta, base):
    """Change as a percent of today's bill, or None when there is no bill yet."""
    if base is None or base <= 0.005:
        return None
    return delta / base * 100


def compare_text(delta, base, cc="USD"):
    pct = change_percent(delta, base)
    if base is None:
        return ""
    if pct is None:
        return "new monthly spend (nothing priced in this plan today)"
    return f"{pct:+.0f}% on today's {base:,.2f} {cc}/month for these resources"


def money(x, cc="USD"):
    sign = "+" if x > 0.005 else ("-" if x < -0.005 else "")
    return f"{sign}{abs(x):,.2f} {cc}"


def totals(rows):
    return sum(r.delta for r in rows)


FREE_NOTE = ("Always Free applied, assuming this plan is the only user of your tenancy's "
             "free allowance.")


def _price_note(free):
    return "after Always Free" if free is not None else "before discounts and free tier"


def render_text(rows, skipped, prices, cc="USD", free=None, base=None, review=None):
    lines = [f"ocibill: monthly cost change {money(totals(rows), cc)} "
             f"({len(rows)} resource(s) analysed)"]
    if compare_text(totals(rows), base, cc):
        lines.append(f"  {compare_text(totals(rows), base, cc)}")
    if review is not None:
        lines.append(f"  REVIEW: the increase is over your review limit of {review:g} {cc}/month")
    lines.append("")
    if rows:
        w = max(len(r.address) for r in rows)
        for r in sorted(rows, key=lambda r: -abs(r.delta)):
            tag = r.action.upper().ljust(7)
            amount = money(r.delta, cc) if r.priced else "?"
            lines.append(f"  {tag} {r.address.ljust(w)}  {amount:>16}")
            for est in (r.after or r.before,):
                for desc, value in est.lines:
                    lines.append(f"  {' ' * 8}{'':{w}}    {desc}: {value:,.2f}")
            if r.note:
                lines.append(f"  {' ' * 8}{'':{w}}    note: {r.note}")
    if skipped:
        lines += ["", "Not priced yet (no estimator): " + ", ".join(skipped)]
    if free is not None:
        lines += [""] + [f"WARNING: {w}" for w in free.warnings()] + [FREE_NOTE]
    lines += ["", f"Prices: {prices.source}. List prices, {HOURS_PER_MONTH} h/month, "
              f"{_price_note(free)}."]
    return "\n".join(lines)


def render_markdown(rows, skipped, prices, cc="USD", free=None, base=None, review=None):
    total = totals(rows)
    icon = "📈" if total > 0.005 else ("📉" if total < -0.005 else "➖")
    lines = [f"### {icon} ocibill: {money(total, cc)} per month", ""]
    if compare_text(total, base, cc):
        lines += [compare_text(total, base, cc)[:1].upper() + compare_text(total, base, cc)[1:] + ".", ""]
    if review is not None:
        lines += [f"> ⚠️ **Please review:** this change adds more than {review:g} {cc} per month. "
                  "Is that expected?", ""]
    lines += [
             "| Change | Resource | Monthly before | Monthly after | Difference |",
             "|---|---|---:|---:|---:|"]
    for r in sorted(rows, key=lambda r: -abs(r.delta)):
        b = f"{r.before.monthly:,.2f}" if r.before else "-"
        a = f"{r.after.monthly:,.2f}" if r.after else "-"
        d = money(r.delta, cc) if r.priced else "? " + r.note
        lines.append(f"| {r.action} | `{r.address}` | {b} | {a} | {d} |")
    if skipped:
        lines += ["", "Not priced yet: " + ", ".join(f"`{s}`" for s in skipped)]
    if free is not None:
        lines += [""] + [f"> ⚠️ {w}" for w in free.warnings()] + ["", FREE_NOTE]
    lines += ["", f"<sub>Prices: {prices.source}. List prices, {HOURS_PER_MONTH} h/month, "
              f"{_price_note(free)}. Generated by "
              "[ocibill](https://github.com/moostoopha/ocibill).</sub>"]
    return "\n".join(lines)


def render_json(rows, skipped, prices, cc="USD", free=None, base=None, review=None):
    pct = change_percent(totals(rows), base)
    return json.dumps({
        "tool": "ocibill", "version": __version__, "currency": cc,
        "monthly_delta": round(totals(rows), 2), "price_source": prices.source,
        "monthly_before": None if base is None else round(base, 2),
        "change_percent": None if pct is None else round(pct, 1),
        "needs_review": review is not None,
        "resources": [{
            "address": r.address, "type": r.type, "action": r.action,
            "monthly_before": round(r.before.monthly, 2) if r.before else None,
            "monthly_after": round(r.after.monthly, 2) if r.after else None,
            "monthly_delta": round(r.delta, 2), "priced": r.priced, "note": r.note,
            "lines": [{"item": d, "monthly": round(v, 2)} for d, v in (r.after or r.before).lines],
        } for r in rows],
        "not_priced": skipped,
        "always_free": None if free is None else {"warnings": free.warnings()}}, indent=2)


RENDERERS = {"text": render_text, "markdown": render_markdown, "json": render_json}


def confirm(delta, limit, cc="USD", stream=None):
    """Ask a person to accept a cost increase. False when nobody can answer."""
    if stream is None:
        stream = sys.stdin
        if not stream.isatty():  # plan came in on stdin; ask on the terminal instead
            try:
                stream = open("/dev/tty", encoding="utf-8")
            except OSError:
                pass
    msg = (f"ocibill: this change adds {money(delta, cc)} per month, more than your review "
           f"limit of {limit:g} {cc}.")
    if not (hasattr(stream, "isatty") and stream.isatty()):
        print(msg + " Review it, then re-run with --yes to accept.", file=sys.stderr)
        return False
    print(msg + " Continue? [y/N] ", end="", file=sys.stderr, flush=True)
    answer = stream.readline().strip().lower()
    return answer in ("y", "yes")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="ocibill", description="Know your cloud bill before you deploy: monthly cost "
        "impact of a Terraform plan (terraform show -json). Starts with Oracle Cloud (OCI).")
    parser.add_argument("plan", nargs="?", help="path to plan JSON, or - for stdin")
    parser.add_argument("--format", choices=sorted(RENDERERS), default="text")
    parser.add_argument("--currency", default="USD",
                        help="price currency (non-USD needs --refresh-prices first)")
    parser.add_argument("--usage", metavar="FILE",
                        help="JSON usage file for usage-based costs (storage GB, requests, egress)")
    parser.add_argument("--free-tier", action="store_true",
                        help="apply OCI Always Free allowances and warn when a change goes over them")
    parser.add_argument("--fail-over", type=float, metavar="AMOUNT",
                        help="exit 1 if the monthly bill grows by more than AMOUNT")
    parser.add_argument("--confirm-over", type=float, metavar="AMOUNT",
                        help="if the monthly bill grows by more than AMOUNT, stop and ask before "
                        "going on (exit 3 when nobody can answer, e.g. in CI)")
    parser.add_argument("--yes", action="store_true",
                        help="answer yes to the --confirm-over question (for scripts)")
    parser.add_argument("--refresh-prices", action="store_true",
                        help="download Oracle's current public price list into the local cache")
    parser.add_argument("--version", action="version", version=f"ocibill {__version__}")
    args = parser.parse_args(argv)

    if args.refresh_prices:
        try:
            path, n = refresh_prices(args.currency)
        except OSError as exc:
            print(f"ocibill: ERROR - could not download prices: {exc}", file=sys.stderr)
            return 2
        print(f"ocibill: cached {n} {args.currency} prices in {path}")
        if not args.plan:
            return 0
    if not args.plan:
        parser.error("the plan argument is required")

    try:
        prices = load_prices(args.currency)
        if args.plan == "-":
            plan = json.load(sys.stdin)
        else:
            with open(args.plan, encoding="utf-8") as fh:
                plan = json.load(fh)
        usage = load_usage(args.usage) if args.usage else None
        result = analyse(plan, prices, usage, free_tier=args.free_tier)
        rows, skipped = result[0], result[1]
        free = result[2] if args.free_tier else None
        base = current_bill(plan, prices, usage)
    except (OSError, ValueError) as exc:
        print(f"ocibill: ERROR - {exc}", file=sys.stderr)
        return 2

    over_review = args.confirm_over is not None and totals(rows) > args.confirm_over
    review = args.confirm_over if over_review else None
    print(RENDERERS[args.format](rows, skipped, prices, args.currency, free, base, review))
    if over_review and not args.yes:
        if not confirm(totals(rows), args.confirm_over, args.currency):
            return 3
    if args.fail_over is not None and totals(rows) > args.fail_over:
        print(f"ocibill: monthly increase is over the limit of {args.fail_over:g} {args.currency}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
