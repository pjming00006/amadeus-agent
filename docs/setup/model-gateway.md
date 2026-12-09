## Model gateway (LiteLLM)

A local gateway on the host (`127.0.0.1:39200`) that later agent providers use to reach models by alias:
`local-qwen` (the self-hosted model on the GPU box) and `luna` (OpenAI `gpt-6-luna`, for comparison). It holds
the real API keys; agents only get a gateway key. How it works: [model-gateway.md](../architecture/model-gateway.md).

It's off by default and costs nothing until a harness sends a call. When on, it uses about 600 MB of the host's
RAM and 850 MB of disk.

### Turn it on

1. In `terraform/envs/prod/terraform.tfvars`, `agent_settings`:
   ```hcl
   model_gateway = "on"
   # model_gateway_daily_usd_luna = "2.00"              # default USD per day for this hosted alias
   # local_model_base_url = "http://10.0.1.23:8000/v1"   # the GPU box's private IP, once it exists (PR 1/2)
   # local_model_name     = "qwen3.6-27b"                # only if vLLM serves another name
   ```
2. `make deploy` (applies the config and installs the gateway: a few minutes the first time).
3. Set the keys from the laptop (asked for hidden, or `FILE=path`); each restarts the gateway:
   ```bash
   make gateway-secret NAME=openai_api_key      # for luna
   make gpu-key                                 # for local-qwen: copies the GPU box's vLLM key, sealed (box running)
   ```
4. Check: `make gateway-status` (units, health, aliases, which keys are set).

An alias without its key or address answers with a clear error (`local-qwen isn't set up yet: ...`); the other
aliases work.

Hosted aliases default to an estimated $2 per alias per day. Set `model_gateway_daily_usd_<alias>` in
`agent_settings` to change the amount. Use `"0"` to pause an alias. Also set a provider-side spend limit
for the project that owns the upstream API key.

### Chat with it from Telegram

The `local` agent runs Codex against the gateway ([local-provider.md](../architecture/local-provider.md)): send
`/new local` in a chat (or create a task with `--profile local`). It asks for `agent_settings.local_model_alias`
(default `local-qwen`; set `luna` to compare the same harness on OpenAI's model). When the gateway or the model
isn't available, the message goes to the fallback agent (Claude) with one line saying why.

### DeepSeek (the `deepseek` agent)

A cheaper agent for chats and scheduled tasks: the same Codex harness on DeepSeek's pay-as-you-go API
([deepseek-provider.md](../architecture/deepseek-provider.md)). With the gateway on:

1. Create an API key at platform.deepseek.com (API keys) and top up a small amount (it's prepaid).
2. Deploy the change that adds it (`/deploy <sha>`): the gateway accepts the key name only once the aliases
   are deployed.
3. From the laptop, run `make gateway-secret NAME=deepseek_api_key`. It restarts egress and the gateway.
4. Check: `make gateway-status` shows `deepseek-flash` and `deepseek-pro` ready.
5. In a chat: `/new deepseek-flash`. Tasks: `--profile deepseek-flash`.

Optional `agent_settings`: `deepseek_model_alias = "deepseek-pro"` (stronger, text only; default
`deepseek-flash`, which reads images), `model_gateway_daily_usd_deepseek-flash = "5"` (the $2 default is an
upper-bound estimate: real cost is lower with cache hits and off-peak hours).

### Turn it off

`model_gateway = "off"` (or remove it) and `make deploy`: both services stop and the venv is deleted. The keys stay
in `/srv/agent/secrets/model-gateway/` for next time.
