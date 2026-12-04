Part of the setup and usage guides. Index: [README](../../README.md).

## Account budget alerts

`envs/account` emails you when **total** month-to-date spend in the AWS account (every project, not just this
one) passes each value in `alert_thresholds_usd` (default `[25, 50]`, max 5). Set the address in that folder's
gitignored `terraform.tfvars`, then:

```bash
make init ENV=account && make apply ENV=account
```
