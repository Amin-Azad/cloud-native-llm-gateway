# Tenant configs

One YAML file per tenant. llm-gateway loads and validates these at startup and refuses to start
if a file is invalid.

- A tenant owns one or more **applications**. Each application gets its own API key (created by
  the admin script, shown once, stored hashed). The gateway derives the tenant from the key;
  clients never send a tenant id.
- `allowed_models` are aliases defined in `config/models.yaml`, not provider deployment names.
- `max_input_bytes` is the largest `input` accepted, in UTF-8 bytes (not characters).
- Budgets are USD strings parsed as Decimal; the ledger stores integer micro-USD. Budget periods
  are UTC calendar months.
- `requests_per_minute` and `cache` are reserved fields: validated in R1, enforced only if the
  backlog items are built.
- No secrets here, ever. Changes go through a pull request.

The two examples are generic and deliberately different: `demo-docs` has a small budget and only
the small model.
