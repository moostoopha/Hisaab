# ocibill

**Know your cloud bill before you deploy.**
Terraform cost estimates for pull requests, starting with **Oracle Cloud (OCI)**.

> *ocibill*: your OCI bill, read from the Terraform plan before you deploy.

Popular Terraform cost tools cover AWS, Azure and Google Cloud, but not OCI.
OCI teams find out what a change costs when the invoice arrives. `ocibill`
reads your Terraform plan and tells you, before you merge, how much each change
adds to or removes from the monthly bill.

```
ocibill: monthly cost change +1,677.50 USD (10 resource(s) analysed)

  CREATE  oci_database_autonomous_database.orders     +1,199.92 USD
                                                     4 ECPU: 999.94
                                                     1024 GB database storage: 199.99
  CREATE  oci_containerengine_node_pool.workers         +211.72 USD
                                                     nodes: 3 x VM.Standard.E5.Flex 2 OCPU: 133.92
                                                     nodes: 3 x VM.Standard.E5.Flex 16 GB RAM: 71.42
  UPDATE  oci_core_instance.app                          +81.84 USD
                                                     VM.Standard.E5.Flex 4 OCPU: 89.28
                                                     VM.Standard.E5.Flex 32 GB RAM: 47.62
  DELETE  oci_core_instance.legacy                       -29.65 USD
  ...
```

## Why ocibill

- **Private by design.** It runs in your own CI and reads only the plan file.
  No cloud credentials, no API key, no data sent anywhere. Prices come from
  Oracle's own public price list.
- **Zero dependencies.** One Python file, Python 3.10+.
- **Made for pull requests.** Markdown output for a PR comment, JSON for bots
  and AI agents, and `--fail-over` to block changes above a budget.

## Quick start

```bash
pip install "git+https://github.com/moostoopha/ocibill.git"

terraform plan -out=tfplan
terraform show -json tfplan > plan.json

ocibill plan.json                         # readable table
ocibill plan.json --format markdown       # PR comment
ocibill plan.json --format json           # machines
ocibill plan.json --fail-over 500         # exit 1 if the bill grows by > 500/month
ocibill plan.json --confirm-over 100      # stop and ask if the bill grows by > 100/month
```

### Review before you apply

`--confirm-over` does not block small changes. It only stops when a change adds
more than your limit, shows the cost, and asks if that is expected:

```bash
ocibill plan.json --confirm-over 100 && terraform apply tfplan
```

```
ocibill: monthly cost change +1,599.69 USD (11 resource(s) analysed)
  +1842% on today's 86.83 USD/month for these resources
  REVIEW: the increase is over your review limit of 100 USD/month
ocibill: this change adds +1,599.69 USD per month, more than your review limit of 100 USD. Continue? [y/N]
```

Answer `y` to go on. In CI, where nobody can answer, it exits with code 3 and
the Markdown comment asks the reviewer to check the cost. Add `--yes` once the
change is approved.

Every report also shows the change as a percent of what these resources cost
today, so +200 USD reads differently on a 100 USD bill than on a 10,000 USD one.

### Usage-based costs

Some costs depend on how much you use, not on the plan: Object Storage,
File Storage and outbound data transfer. Put your expected numbers in a small
JSON file and pass it with `--usage`:

```json
{
  "resources": {
    "oci_objectstorage_bucket.backups": {"storage_gb": 2000, "requests_10k": 30},
    "oci_file_storage_file_system.shared": {"storage_gb": 500}
  },
  "outbound_data_transfer_gb": 15000
}
```

```bash
ocibill plan.json --usage usage.json
```

Outbound data transfer applies OCI's free first 10 TB per month (North
America, Europe, UK). Without a usage file these resources are listed as
usage-based and left out of the total.

### Always Free

Many OCI users run on the Always Free tier. `--free-tier` subtracts the Always
Free allowance (4 Ampere A1 OCPUs and 24 GB RAM, 200 GB block storage, one
10 Mbps load balancer, 10 GB Object Storage) and **warns when a change pushes
you over it**:

```
$ ocibill plan.json --free-tier
...
WARNING: this change goes over the Always Free Ampere A1 OCPU-hours: 4,464 needed, 3,000 free
```

Unchanged resources in the plan count towards the allowance too. The allowance
is per tenancy, so ocibill assumes this plan is its only user.

### Prices

`ocibill` ships with a dated snapshot of Oracle's public price list (USD). To use
today's prices, or another currency, refresh the local cache (needs access to
`apexapps.oracle.com`):

```bash
ocibill --refresh-prices                 # USD
ocibill --refresh-prices --currency EUR  # then: ocibill plan.json --currency EUR
```

Estimates use list (pay-as-you-go) prices for 744 hours a month, like Oracle's
cost estimator. Discounts, Universal Credits, Support Rewards and the Always
Free tier are not applied, so treat the number as the upper bound.

## What it prices (v0.3)

| Resource | Priced on |
|---|---|
| `oci_core_instance` | flex shape OCPUs + memory (E3, E4, E5, E6, A1, A2, Dense I/O E4/E5, bare metal), boot volume size + VPUs |
| `oci_core_volume`, `oci_core_boot_volume` | GB + performance units (VPUs per GB) |
| `oci_load_balancer_load_balancer` | flexible shape base hours + minimum bandwidth |
| `oci_database_autonomous_database` | ECPU count (OLTP / Lakehouse, license included / BYOL) + storage; Always Free = 0 |
| `oci_database_db_system` | Base Database Service ECPUs by edition + storage |
| `oci_containerengine_cluster` | enhanced cluster fee (basic is free) |
| `oci_containerengine_node_pool` | node count x shape + boot volumes |
| `oci_network_firewall_network_firewall` | instance hours |
| VCN, subnets, gateways, NSGs, IAM, network load balancers, … | no charge |
| `oci_objectstorage_bucket`, `oci_file_storage_file_system` | from the usage file (GB stored, requests) |
| Outbound data transfer | from the usage file, after the free 10 TB |
| Functions, API Gateway, Streaming, Logging | flagged as usage-based |

Any other `oci_*` resource is listed under "Not priced yet", so nothing is
silently ignored.

## Tested on a real plan

[`examples/oci-demo`](examples/oci-demo) is a small OCI project (VMs, block
volume, load balancer, Autonomous DB, OKE). Its real `terraform plan` output
with the `oracle/oci` provider is in
[`samples/real-oci-plan.json`](samples/real-oci-plan.json) and runs in the test
suite. Planning new resources needs no OCI account, so you can try it yourself:

```bash
cd examples/oci-demo
openssl genrsa -out fake_key.pem 2048     # throwaway key, no API calls are made
terraform init && terraform plan -refresh=false -out=tfplan
terraform show -json tfplan | ocibill -
```

## CI

[`examples/github-actions/ocibill-pr-comment.yml`](examples/github-actions/ocibill-pr-comment.yml)
runs `terraform plan`, posts the cost change as a sticky PR comment and job
summary, and blocks the PR if the monthly increase is above a limit.

## Roadmap

- More OCI services (GPU and HPC shapes, Exadata, MySQL HeatWave, OpenSearch, data transfer)
- Universal Credits discount options
- More clouds, with the same private, plan-only approach

Issues and pull requests are welcome, especially from teams running OCI in production.

## Development

```bash
python3 -m unittest discover -s tests -v
python3 ocibill.py samples/oci-plan.json --usage samples/usage.json
```

## Disclaimer

Estimates are approximate. Always confirm with Oracle's official cost estimator
and your contract. Autonomous Database storage uses part B95754, the part
Oracle's ECPU billing docs list for database storage; older Oracle documents
use other storage parts and prices, so refresh prices before budgeting.
Oracle and OCI are trademarks of Oracle Corporation; ocibill is an independent
project, not affiliated with Oracle.

MIT licensed.
