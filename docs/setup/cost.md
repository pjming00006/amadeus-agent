Part of the setup and usage guides. Index: [README](../../README.md).

## Cost (us-west-2, on-demand)

Running costs $0.0386/hour (t4g.medium + public IPv4); the 36 GB of EBS is $2.88/month whether on or off.
Lambda, SQS, EventBridge Scheduler, SSM and logs stay inside the free tier.

| Usage | AWS / month |
|---|---|
| Always on (`idle_stop_minutes = 0`) | **≈ $31** |
| ~6 h/day of use, idle stop at 60 min | **≈ $11** |
| ~2 h/day of use, idle stop at 60 min | **≈ $6.35** |
| Stopped | **≈ $2.90** |

Daily snapshots of the data volume add ≈ $0.25–0.75/month ([Data volume snapshots](snapshots.md#data-volume-snapshots)).
Plus Claude Pro ($20/month, outside AWS). Breakdown and assumptions: [docs/ARCHITECTURE.md § Cost](../architecture/cost.md#8-cost).
Use `t4g.small` (2 GiB) to save ~$12/mo when always on, if you only run one chat at a time.
