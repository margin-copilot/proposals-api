# Margin Copilot: proposals-api

Pending price-change drafts and the approval rules (D-012). No model: who may approve is decided by code, from the validated token and from facts this service reads itself.

Part of **Margin Copilot**, a secure multi-agent pricing assistant on Azure, built as a personal learning project.

**Start here:** [margin-copilot/docs](https://github.com/margin-copilot/docs) explains how the whole system works, the security model and the decisions behind it.

## Routes

| Route | Who may call | What |
|---|---|---|
| `POST /drafts` | the action agent's app only (`DRAFT_CALLERS`) | `DraftRequest` → 201 `Proposal`, status `pending` |
| `POST /rules/check` | the orchestrator's app only (`RULES_CALLERS`) | `RulesCheck` → 200 `RulesVerdict`; nothing is stored (D-047) |
| `GET /proposals?status=pending\|approved\|rejected` | apps people use (`REVIEW_CALLERS`) | `{"proposals": [...]}`: a manager's region, or every region for the director; newest first, at most 100 |
| `POST /proposals/{region}/{id}/approve`, `…/reject` | apps people use | 200 `Proposal` |

Each route group has its own instance of the shared token check, so an agent's token can never reach a decision, and the orchestrator's can only check rules.

**The rules check** is the draft's logic without the draft, for the orchestrator's fast lane: same token facts, same product lookup and current price read as the user, same rules. Its verdict is for the percent asked, not a rounded price's (4.05% on Tier B needs the director even though the price rounds to +4.00%):
- `allowed`: this caller may apply it (a manager within the manager's limit, or the director within the cap); `needs_director`: within the cap, over the caller's limit; `not_allowed`: over the cap. `approver` is absent only for `not_allowed`.
- `manager_limit_pct` and `cap_pct` are the tier's limits (PP-04 §3.1–3.3), both absent for fresh produce and for a PP-07 verdict; `clause` names the rule applied.
- The check applies the rules on the service clock's UTC date, as a draft made now would.
- A region the caller's token doesn't cover is 200 with only `refusal: "no_access"`, decided before any lookup. A missing product or price is 404, several matches 409, a token without a pricing role 403, a body that breaks the contract 400 `invalid check`, over 4,096 bytes 413.

**Where each fact comes from:**
- **Role and region:** the token's `groups` claim, mapped by `REGION_GROUPS`. A group overage, no region group, or two region groups without the directors group are refused.
- **Tier and current price:** Azure SQL, read as the user (on-behalf-of, row-level security). The current price is the shelf price on the last day with sales. A draft can't carry either.
- **The percent:** computed exactly. The approver needed is decided at draft time and stored, then decided again on the approval's date; the stricter one wins, so a stored director is never relaxed. The tier limits are one table (`TIER_LIMITS`), read by drafts and checks alike.
- **The date:** each action's own UTC date (Morocco keeps UTC during Ramadan). A draft has no effective date.

**Rules:**
- **Managers** approve Tier B up to +4% and Tier C up to +8% in their region.
- **The director** approves everything else: every Tier A change, every cut, and every fresh-produce increase (PP-04 §3.4: tomatoes, potatoes, onions and oranges, without the tier caps).
- **Ramadan (PP-07, 18 Feb to 19 Mar 2026 inclusive):** no Tier A increase at all, even with the director and for fresh produce (§2). A Tier C or dates increase (a product whose name has the word "dates") needs the director up to +5% and can't be drafted or approved over it (§3). Cuts follow PP-04. A draft made before Ramadan and approved during it is checked again on the approval's date.
- **Percents** are shown with two decimals, and rounding never lands on a limit (0, 3, 4, 5, 8, 10%) that the exact value isn't on. Prices are stored in cents.
- **Hard caps:** Tier A over +3% (PP-04 §3.1) and Tier B over +10% (PP-04 §3.2) can't be drafted.
- **Rejecting** needs access to the region only.

**Errors** come as `{"error", "clause"?, "matches"?}`:

| Status | Error |
|---|---|
| 403 | `region not allowed`, `needs the pricing director`, `no pricing role in your token` |
| 404 | `no product matches`, `no current price`, `no such proposal` |
| 409 | `several products match` (with `matches`), `already decided`, `changed meanwhile` |
| 422 | the hard caps and PP-07 (with `clause`), no change, `Say which region: …` for the director |

## Settings

Names in [.env.example](.env.example); no defaults in azure mode. `RULES_CALLERS` lists the app IDs allowed to check rules (the orchestrator), and the service doesn't start without it. `ALLOWED_ORIGINS` lists the exact browser origins (the web app) allowed to call the routes, comma-separated: CORS only, the token checks still decide. Proposals live in Table Storage (PartitionKey = region, RowKey = ID), written keylessly with the service's managed identity.

## Run and test

```bash
uv sync
uv run pytest -q
ADAPTERS=fake uv run uvicorn --factory proposals_api.main:create_app
```

## Deploy

A push to `main` runs the tests, publishes `ghcr.io/margin-copilot/proposals-api:sha-<commit>` after a check that the SQL driver loads in the image, then deploys the image to the container app through GitHub OIDC (no stored Azure secret). The deploy waits up to 5 minutes for the new revision to be ready and serve all traffic, or fails while the old revision keeps serving, then checks that `GET /proposals` without a token is 401. Runs on `main` go one at a time: a push waits until the running one has finished, and a newer waiting run replaces an older waiting one, so the latest commit ends up live. Other branches and pull requests get no Azure token. Repository secrets: `AZURE_CLIENT_ID` (this repo's deploy identity), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`, `CONTAINER_APP_NAME`. The infra repo creates the app and the identity; how it all fits: [docs](https://github.com/margin-copilot/docs).

## License

MIT. See [LICENSE](LICENSE).
