"""GCP Spot & On-Demand Compute Engine pricing and machine spec helpers.

Zero external dependencies (Python 3.11+ stdlib only).

Default rates are populated from the live GCP Cloud Billing Catalog API
(`cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus`) for all
regions and machine families used by Polyweb CI workers, and can be refreshed
live via `fetch_live_gcp_pricing()`.

Billing rules modeled:
- Compute Engine VMs: 60-second minimum charge, per-second billing thereafter.
- Spot external ephemeral IPv4: $0.0025/hr (Standard VM external IPv4: $0.0050/hr).
- Persistent disk (pd-balanced / pd-standard / pd-ssd): monthly GiB rate prorated per second.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

HOURS_PER_MONTH = 730.0
MIN_BILLABLE_SECONDS = 60.0
SPOT_EXTERNAL_IP_USD_PER_HOUR = 0.0025
STANDARD_EXTERNAL_IP_USD_PER_HOUR = 0.0050

COMPUTE_ENGINE_SERVICE_ID = "6F81-5844-456A"
TRACKED_REGIONS = (
    "northamerica-northeast2",
    "us-west4",
    "asia-south2",
    "europe-west8",
    "us-central1",
    "us-south1",
)


@dataclass(frozen=True)
class MachineSpec:
    machine_type: str
    machine_family: str
    vcpus: int
    memory_gb: float


@dataclass(frozen=True)
class PricingRate:
    region: str
    machine_family: str
    provisioning_model: str
    effective_from: str
    vcpu_usd_per_hour: float
    ram_gib_usd_per_hour: float
    pd_balanced_gib_usd_per_month: float
    pd_standard_gib_usd_per_month: float
    pd_ssd_gib_usd_per_month: float
    external_ip_usd_per_hour: float = SPOT_EXTERNAL_IP_USD_PER_HOUR
    notes: str = "GCP Cloud Billing Catalog API"


_MEM_PER_VCPU_GB: dict[str, float] = {
    "highcpu": 1.0,
    "standard": 4.0,
    "highmem": 8.0,
}

# Verified live GCP Cloud Billing Catalog API rates (2026-12-13, USD).
DEFAULT_PRICING_RATES: tuple[PricingRate, ...] = (
    # Toronto (northamerica-northeast2)
    PricingRate(
        region="northamerica-northeast2",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.003130,
        ram_gib_usd_per_hour=0.000420,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Toronto N2 Spot (Catalog API)",
    ),
    PricingRate(
        region="northamerica-northeast2",
        machine_family="n2",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.034802,
        ram_gib_usd_per_hour=0.004664,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Toronto N2 On-Demand (Catalog API)",
    ),
    PricingRate(
        region="northamerica-northeast2",
        machine_family="e2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.005490,
        ram_gib_usd_per_hour=0.000732,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Toronto E2 Spot (Catalog API)",
    ),
    PricingRate(
        region="northamerica-northeast2",
        machine_family="e2",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.024013,
        ram_gib_usd_per_hour=0.003218,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Toronto E2 On-Demand (Catalog API)",
    ),
    PricingRate(
        region="northamerica-northeast2",
        machine_family="c3d",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.002930,
        ram_gib_usd_per_hour=0.000392,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Toronto C3D Spot (Catalog API)",
    ),
    # Las Vegas (us-west4)
    PricingRate(
        region="us-west4",
        machine_family="e2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.003380,
        ram_gib_usd_per_hour=0.000455,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Las Vegas E2 Spot (Catalog API)",
    ),
    PricingRate(
        region="us-west4",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.020630,
        ram_gib_usd_per_hour=0.002765,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Las Vegas N2 Spot (Catalog API)",
    ),
    # Delhi (asia-south2)
    PricingRate(
        region="asia-south2",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.003760,
        ram_gib_usd_per_hour=0.000504,
        pd_balanced_gib_usd_per_month=0.120,
        pd_standard_gib_usd_per_month=0.048,
        pd_ssd_gib_usd_per_month=0.204,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Delhi N2 Spot (Catalog API)",
    ),
    PricingRate(
        region="asia-south2",
        machine_family="e2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.014120,
        ram_gib_usd_per_hour=0.001893,
        pd_balanced_gib_usd_per_month=0.120,
        pd_standard_gib_usd_per_month=0.048,
        pd_ssd_gib_usd_per_month=0.204,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Delhi E2 Spot (Catalog API)",
    ),
    # Milan (europe-west8)
    PricingRate(
        region="europe-west8",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.005020,
        ram_gib_usd_per_hour=0.000671,
        pd_balanced_gib_usd_per_month=0.116,
        pd_standard_gib_usd_per_month=0.0464,
        pd_ssd_gib_usd_per_month=0.1972,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Milan N2 Spot (Catalog API)",
    ),
    # Iowa (us-central1)
    PricingRate(
        region="us-central1",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.018960,
        ram_gib_usd_per_hour=0.002542,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa N2 Spot (Catalog API)",
    ),
    PricingRate(
        region="us-central1",
        machine_family="n2",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.031611,
        ram_gib_usd_per_hour=0.004237,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa N2 On-Demand (Catalog API)",
    ),
    PricingRate(
        region="us-central1",
        machine_family="e2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.013090,
        ram_gib_usd_per_hour=0.001754,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa E2 Spot (Catalog API)",
    ),
    PricingRate(
        region="us-central1",
        machine_family="e2",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.021812,
        ram_gib_usd_per_hour=0.002924,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa E2 On-Demand (Catalog API)",
    ),
    PricingRate(
        region="us-central1",
        machine_family="c3d",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.007090,
        ram_gib_usd_per_hour=0.000953,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa C3D Spot (Catalog API)",
    ),
    PricingRate(
        region="us-central1",
        machine_family="c3d",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.029563,
        ram_gib_usd_per_hour=0.003959,
        pd_balanced_gib_usd_per_month=0.100,
        pd_standard_gib_usd_per_month=0.040,
        pd_ssd_gib_usd_per_month=0.170,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Iowa C3D On-Demand (Catalog API)",
    ),
    # Dallas (us-south1)
    PricingRate(
        region="us-south1",
        machine_family="n2",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.006950,
        ram_gib_usd_per_hour=0.000930,
        pd_balanced_gib_usd_per_month=0.120,
        pd_standard_gib_usd_per_month=0.0472,
        pd_ssd_gib_usd_per_month=0.2006,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Dallas N2 Spot (Catalog API)",
    ),
    # Generic fallback for any unanticipated region/family
    PricingRate(
        region="*",
        machine_family="*",
        provisioning_model="SPOT",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.003130,
        ram_gib_usd_per_hour=0.000420,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=SPOT_EXTERNAL_IP_USD_PER_HOUR,
        notes="Fallback Spot rate (Toronto N2 baseline)",
    ),
    PricingRate(
        region="*",
        machine_family="*",
        provisioning_model="STANDARD",
        effective_from="2026-11-01",
        vcpu_usd_per_hour=0.034802,
        ram_gib_usd_per_hour=0.004664,
        pd_balanced_gib_usd_per_month=0.110,
        pd_standard_gib_usd_per_month=0.044,
        pd_ssd_gib_usd_per_month=0.187,
        external_ip_usd_per_hour=STANDARD_EXTERNAL_IP_USD_PER_HOUR,
        notes="Fallback On-Demand rate (Toronto N2 baseline)",
    ),
)


def _unit_price_usd(tiered_rates: list[dict]) -> float | None:
    for tier in reversed(tiered_rates):
        up = tier.get("unitPrice") or {}
        val = int(up.get("units") or 0) + int(up.get("nanos") or 0) / 1e9
        if val > 0:
            return val
    return None


def fetch_live_gcp_pricing(
    project_id: str,
    regions: tuple[str, ...] = TRACKED_REGIONS,
) -> tuple[PricingRate, ...]:
    """Fetch live Compute Engine SKU rates from GCP Cloud Billing Catalog API (free)."""
    token = subprocess.check_output(
        ["gcloud", "auth", "print-access-token"], text=True, timeout=30
    ).strip()
    region_set = set(regions)
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")

    compute_rates: dict[tuple[str, str, str], dict[str, float]] = {}
    disk_rates: dict[str, dict[str, float]] = {}
    ip_spot = SPOT_EXTERNAL_IP_USD_PER_HOUR
    ip_std = STANDARD_EXTERNAL_IP_USD_PER_HOUR

    page_token = ""
    for _ in range(30):
        url = f"https://cloudbilling.googleapis.com/v1/services/{COMPUTE_ENGINE_SERVICE_ID}/skus?pageSize=5000"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Goog-User-Project": project_id,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())

        for sku in data.get("skus", []):
            desc = str(sku.get("description") or "")
            if any(
                bad in desc
                for bad in ("Regional", "Custom", "Commitment", "Sole Tenancy", "Confidential")
            ):
                continue
            sku_regions = set(sku.get("serviceRegions") or [])
            pi = (sku.get("pricingInfo") or [{}])[0]
            pe = pi.get("pricingExpression") or {}
            price = _unit_price_usd(pe.get("tieredRates") or [])
            if price is None:
                continue

            if desc == "External IP Charge on a Spot Preemptible VM":
                ip_spot = price
                continue
            if desc == "External IP Charge on a Standard VM":
                ip_std = price
                continue

            matched = sku_regions & region_set
            if not matched:
                continue

            for reg in matched:
                if desc.startswith("Balanced PD Capacity"):
                    disk_rates.setdefault(reg, {})["pd-balanced"] = price
                elif desc.startswith("Storage PD Capacity"):
                    disk_rates.setdefault(reg, {})["pd-standard"] = price
                elif desc.startswith("SSD backed PD Capacity"):
                    disk_rates.setdefault(reg, {})["pd-ssd"] = price
                else:
                    m = re.match(
                        r"^(Spot Preemptible )?(N2|E2|C3D) Instance (Core|Ram) running in ",
                        desc,
                    )
                    if m:
                        model = "SPOT" if m.group(1) else "STANDARD"
                        family = m.group(2).lower()
                        metric = "vcpu" if m.group(3) == "Core" else "ram"
                        compute_rates.setdefault((reg, family, model), {})[metric] = price

        page_token = data.get("nextPageToken", "")
        if not page_token:
            break

    rates: list[PricingRate] = []
    for (reg, family, model), vals in sorted(compute_rates.items()):
        if "vcpu" not in vals or "ram" not in vals:
            continue
        d = disk_rates.get(reg, {})
        rates.append(
            PricingRate(
                region=reg,
                machine_family=family,
                provisioning_model=model,
                effective_from=today,
                vcpu_usd_per_hour=round(vals["vcpu"], 6),
                ram_gib_usd_per_hour=round(vals["ram"], 6),
                pd_balanced_gib_usd_per_month=round(d.get("pd-balanced", 0.110), 6),
                pd_standard_gib_usd_per_month=round(d.get("pd-standard", 0.044), 6),
                pd_ssd_gib_usd_per_month=round(d.get("pd-ssd", 0.187), 6),
                external_ip_usd_per_hour=ip_spot if model == "SPOT" else ip_std,
                notes="Live GCP Cloud Billing Catalog API",
            )
        )
    if not rates:
        return DEFAULT_PRICING_RATES
    # Keep wildcards at the end as graceful fallback
    rates.extend(r for r in DEFAULT_PRICING_RATES if r.region == "*")
    return tuple(rates)


def parse_machine_spec(machine_type: str) -> MachineSpec:
    """Derive family, vCPUs, and GiB RAM from a GCP machineType string."""
    mt = machine_type.strip().rsplit("/", 1)[-1].lower()
    if not mt:
        return MachineSpec("", "", 0, 0.0)

    custom = re.fullmatch(r"([a-z0-9]+)-custom-(\d+)-(\d+)(?:-ext)?", mt)
    if custom:
        return MachineSpec(
            machine_type=mt,
            machine_family=custom.group(1),
            vcpus=int(custom.group(2)),
            memory_gb=round(int(custom.group(3)) / 1024.0, 2),
        )

    standard = re.fullmatch(r"([a-z0-9]+)-(highcpu|standard|highmem)-(\d+)(?:-lssd)?", mt)
    if standard:
        family = standard.group(1)
        shape = standard.group(2)
        vcpus = int(standard.group(3))
        ratio = _MEM_PER_VCPU_GB[shape]
        if family in {"c3", "c3d", "c4"} and shape == "highcpu":
            ratio = 2.0
        return MachineSpec(
            machine_type=mt,
            machine_family=family,
            vcpus=vcpus,
            memory_gb=round(vcpus * ratio, 2),
        )

    shared = {"e2-micro": (2, 1.0), "e2-small": (2, 2.0), "e2-medium": (2, 4.0)}
    if mt in shared:
        vcpus, mem = shared[mt]
        return MachineSpec(mt, "e2", vcpus, mem)

    family = mt.split("-", 1)[0]
    m = re.search(r"-(\d+)$", mt)
    vcpus = int(m.group(1)) if m else 0
    return MachineSpec(mt, family, vcpus, float(vcpus))


def lookup_rate(
    region: str,
    machine_family: str,
    provisioning_model: str = "SPOT",
    rates: tuple[PricingRate, ...] = DEFAULT_PRICING_RATES,
) -> PricingRate:
    """Find best matching pricing rate with graceful fallback."""
    model = (provisioning_model or "SPOT").upper()
    if model not in {"SPOT", "STANDARD"}:
        model = "SPOT"
    by_key = {(r.region, r.machine_family, r.provisioning_model): r for r in rates}
    for key in (
        (region, machine_family, model),
        (region, "n2", model),
        ("*", "*", model),
        ("*", "*", "SPOT"),
    ):
        if key in by_key:
            return by_key[key]
    return rates[-1]


@dataclass(frozen=True)
class CostBreakdown:
    billed_seconds: float
    compute_usd: float
    disk_usd: float
    ip_usd: float

    @property
    def total_usd(self) -> float:
        return self.compute_usd + self.disk_usd + self.ip_usd


def estimate_vm_cost(
    *,
    duration_seconds: float,
    vcpus: int,
    memory_gb: float,
    boot_disk_gb: int,
    boot_disk_type: str,
    region: str,
    machine_family: str,
    provisioning_model: str = "SPOT",
    has_external_ip: bool = True,
    rates: tuple[PricingRate, ...] = DEFAULT_PRICING_RATES,
) -> CostBreakdown:
    """Compute GCP VM cost breakdown with 60s minimum billable duration."""
    if duration_seconds <= 0:
        return CostBreakdown(0.0, 0.0, 0.0, 0.0)

    billed_seconds = max(MIN_BILLABLE_SECONDS, float(duration_seconds))
    hours = billed_seconds / 3600.0
    rate = lookup_rate(region, machine_family, provisioning_model, rates=rates)

    compute_usd = hours * (vcpus * rate.vcpu_usd_per_hour + memory_gb * rate.ram_gib_usd_per_hour)

    disk_type = (boot_disk_type or "pd-balanced").rsplit("/", 1)[-1].lower()
    if disk_type == "pd-ssd":
        disk_monthly = rate.pd_ssd_gib_usd_per_month
    elif disk_type == "pd-standard":
        disk_monthly = rate.pd_standard_gib_usd_per_month
    else:
        disk_monthly = rate.pd_balanced_gib_usd_per_month
    disk_usd = (boot_disk_gb * disk_monthly / HOURS_PER_MONTH) * hours

    ip_usd = (rate.external_ip_usd_per_hour * hours) if has_external_ip else 0.0

    return CostBreakdown(
        billed_seconds=round(billed_seconds, 3),
        compute_usd=round(compute_usd, 6),
        disk_usd=round(disk_usd, 6),
        ip_usd=round(ip_usd, 6),
    )
