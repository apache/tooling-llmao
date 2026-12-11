# Architecture

How this repository is put together, written for someone arriving at
it: the pieces, how a request moves between them, where state lives,
and which module owns what. Product intent, credential rules, ownership
and non-goals live in the master design, `apache/rai-private` →
`services/llmao/README.md`. Each part of the system has its own design
doc, linked where it comes up; this document is the map between them.

## The pieces

Two processes are ours, both on one Puppet-managed host, and everything
else is outside.

- **The portal**, this repository, an [asfquart](https://github.com/apache/infrastructure-asfquart)
  application started from `main.py`. It knows who you are at the
  Foundation (OAuth, LDAP), turns projects into LiteLLM teams, issues and
  revokes keys, runs the fleet's control plane, meters the fleet, and
  renders every page. It never carries a prompt.
- **The LiteLLM proxy**, `llm.apache.org`, the inference pipe and the
  meter. A tool calls its OpenAI-compatible API with a key (TLS on 443
  at the Apache proxy in front; LiteLLM's own port is bound to loopback);
  it checks the key, the team's budget and rate limits, routes to a
  deployment, and records the spend with the key's attribution. Tool
  calling and vision work on the models that support them, and
  `/v1/messages` serves Anthropic-style clients without a shim. Two
  callbacks of ours, `litellm_hooks.py`, run inside it:
  `empty_completion_guard`, which rejects a 200 that carries no answer
  with a message saying why, and `prompt_log`, which writes every
  request to the prompt log.
- **Postgres**, LiteLLM's, holding teams, keys, spend and deployments.
  The portal has no database of its own; what it must remember goes in
  LiteLLM's `/v1/memory` store, a key-value table in the same Postgres.
- **The prompt log**, one file per UTC day on `/x1`, written by the hook
  inside the proxy and read only by tools at a shell on the host.
  Design: `docs/prompt-logging-design.md`.
- **The GPU rentals**, virtual machines rented from Vast and RunPod,
  each running one or more vLLM servers. They fetch their configuration
  from the portal at boot and are probed and sampled by it afterwards.
  Protocol: `docs/rental-protocol.md`; states: `docs/rental-lifecycle.md`;
  provisioning: `hosting/README.md`.
- **Paid providers**, xAI and OpenRouter, behind our own rentals in
  LiteLLM's routing order, for models we do not host or as overflow.
  `config.yaml` `providers` holds every account we pay: the GPU hosts
  `vast` and `runpod` (only an `api_key`; the portal reads their APIs for
  port mappings and prices) and the model providers. A provider's
  deployment is added at portal startup, skipped when already
  registered, with `order` putting it behind our rentals. As of November
  2026 the fleet is self-hosted only: nothing is served from a paid
  provider.
- **Puppet**, in `apache/infrastructure-p6`, renders the three config
  files from one set of node data: `config.yaml` for the portal,
  `litellm.yaml` for the proxy, and the systemd units. `models.yaml`,
  the model recipes, is in this repository and read by the portal only.

```mermaid
flowchart TB
  subgraph people [people and their tools]
    BROWSER[browser]
    TOOL[client tool<br/>with a PAT]
  end
  subgraph ourbox [our rental, Puppet-managed]
    direction TB
    LLMAO[llmao, the portal<br/>asfquart + runners]
    subgraph proxy [LiteLLM proxy]
      ROUTER["router: PAT, team budget,<br/>rate limits, spend log"]
      HOOKS["litellm_hooks.py:<br/>empty_completion_guard, prompt_log"]
      MEMORY[("memory store<br/>llmao:* rows")]
    end
    PG[(Postgres)]
  end
  subgraph fleet [GPU rentals]
    VLLM[vLLM servers<br/>/health /v1/models /metrics]
  end
  subgraph outside [outside services]
    OAUTH[oauth.apache.org + LDAP]
    PAID[model providers<br/>xAI, OpenRouter]
    RENT[rental providers' APIs<br/>Vast, RunPod]
  end

  BROWSER -->|HTTPS| LLMAO
  LLMAO <-->|sign-in| OAUTH
  TOOL -->|OpenAI API + PAT| ROUTER
  ROUTER --> HOOKS
  ROUTER <--> PG
  ROUTER -->|hosted_vllm, per-rental key| VLLM
  ROUTER -->|provider key| PAID
  LLMAO -->|admin API, master key:<br/>teams, keys, model/*, spend| ROUTER
  LLMAO <-->|/v1/memory| MEMORY
  VLLM -->|GET /vllm/config, fleet key| LLMAO
  LLMAO -->|probe + sample| VLLM
  LLMAO -->|listings, prices| RENT
```

The inference path, tool to model, never enters the portal. The portal
sees it afterwards, in LiteLLM's spend log and in the demand values
rolled up from it; the hooks see it as it happens, inside the proxy.

## The flows

Five traces, each from the first touch to the last place it leaves a
mark. Together they are the connections between the pages, LiteLLM, the
log files and the fleet.

### A sign-in

1. The browser reaches the portal over HTTPS and is sent to
   oauth.apache.org. There is no development auth mode; the process is
   always `asfquart.construct(...)`, locally with mkcert certificates
   for `localhost.apache.org`.
2. The session that comes back carries the uid, the committer
   `projects` and the PMC `committees`. That is all the portal knows
   about membership: the current person's projects, never a PMC's
   roster.
3. `llmao/seam.py` turns that into authorization per project: a member
   may see the project; a PMC member, or a site admin named in
   `config.yaml`, may administer it. `@asfquart.auth.require` guards the
   route; the project-scoped rule is the seam's. A site admin can
   operate as a normal user from the name menu: the standing goes
   everywhere, the Admin link, the work pointer and `/admin` itself; the
   flag is per browser session and names the uid that set it.
   Authorization toward a person is one decision too, made once:
   `Seam.person(viewer, uid)` returns a `Person` whose reads (keys, draw
   per key, allowance, draw per project, requests) are already cut to
   what the viewer may see. The person page `/u/<uid>` is that view
   rendered; `/keys`, My Keys, is the same page for oneself and
   redirects there. The person themself and a site admin see all
   of it. A PMC member sees the slice in the projects they administer
   that the person holds keys in, and never the allowance or the
   requests, which are personal. Anyone else is refused. The projects
   come from the person's keys in LiteLLM intersected with the viewer's
   committees from their own session, so the portal looks nothing up
   about the person; it still knows nothing about another person beyond
   what LiteLLM holds.
4. The home page is the front door: three steps, sign in, make a key,
   send a request, each marked done when the server can see that it is.
   A key exists for this person; a spend-log row exists for them, ever;
   each is one question to LiteLLM with a one-record answer. Picking a
   model is advice inside the connect step, not a step, since nothing is
   stored when someone picks one. The welcome page says nothing about
   who sees prompts; hosting facts live on the Models page, the FAQ and
   the Terms.

### A key

1. On `/keys` a person picks a project and a purpose. What kind of key
   it is, is its **tier** (`metadata.tier`): a *project* key draws on
   the project's share, a *free-tier* key on the person's own allowance,
   and a *service* key is one with no human at the keyboard, made for a
   script after an admin approved the request or made by an admin
   directly; who may create one is an open policy question (#94). Every
   key, whatever its tier, carries as its `user_id` the person who
   created it and saw the secret: that is who to ask about it, and what
   makes "the keys I created" one question. (Before 2026-12 a service
   key was defined as a key with no user, which hid every service key
   made through an approval from the Service keys page and left nobody
   but its creator able to revoke it. The rows that predated the rule,
   keys from before 2026-10 with no tier and two admin-made service keys
   with no user, were backfilled in Postgres when the rule shipped, so
   the code carries no reading for them.) My keys lists the
   keys whose user is the person, service ones labelled as such. Service
   keys lists every service key in the fleet to a site admin, from one
   listing that no membership of theirs narrows, and a project's own to
   its PMC members. A site admin may revoke any key, a PMC member any
   key of their project, a person their own.
2. The seam hands the request to `LiteLLMBackend` (`llmao/proxy/client.py`),
   which speaks LiteLLM's admin API with the master key over async
   httpx. Two errors come back from it, and pages treat them oppositely.
   `BackendUnavailableError` (a timeout, a connection refused, a 5xx, a
   404 or 429) is LiteLLM's trouble and passes with waiting: a page
   degrades on it, showing "unavailable" and never a zero. `BackendRequestError`
   (any other 4xx) is LiteLLM refusing a request our code built with the
   master key, so a bug of ours: it is logged with its traceback where it
   is raised, no page catches it, and the 500 handler says so. Before the
   split (2026-12-10) a 422 from an oversized page was shown as a project
   with zero usage. The project is a LiteLLM team whose alias is the project's
   LDAP name; the team id is cached in-process, warmed at startup and
   fail-fast if LiteLLM is down.
3. LiteLLM mints the virtual key into Postgres. The secret is shown once,
   as a flash on the redirect; the portal keeps no copy. From then on
   the key is a PAT a tool presents to the proxy, and the tier limits an
   admin set (`llmao:tiers`) are applied to it there.

### A prompt

1. A tool sends an OpenAI-style request to the proxy with the PAT. The
   proxy resolves the key to its team, applies the budget, the rate
   limits and the per-key tier, and picks a deployment for the model:
   our rentals first, a paid provider only behind them.
2. The request goes to a vLLM server on a rental as plain HTTP on the
   provider's public port, authenticated by that rental's own bearer. The
   reply streams back through the proxy to the tool. The portal is not
   on this path.
3. As the reply completes, LiteLLM writes a spend row to Postgres and
   calls the two hooks off the request path: the guard turns an empty
   answer into an error that says why, and the prompt log appends one
   JSON record, the prompt and
   the figures but never the response, to the day's file on `/x1`.
   Nothing a client sends switches the log off. A request to a paid
   provider is priced then, from LiteLLM's model cost map, and never
   re-priced: the spend is LiteLLM's estimate, not the provider's bill.
4. Spend and budget reach the pages live: `/projects` reads the team's
   spend from LiteLLM each time, and the usage API reads LiteLLM's
   daily activity.
5. The next day at 01:00 UTC the `demand-rollup` runner reads the closed
   day's spend log page by page, folds it into one demand value per
   model per hour, spawns `bin/llmao-prompt-log rollup --json` for the
   day's file to add what only the log knows, and stores the result.
   `/admin/capacity` reads those values as "What was asked".

### A rental

1. An admin rents a machine on Vast or RunPod with our `provision.sh`
   as its entrypoint. The rental boots, installs vLLM, and asks the portal
   `GET /vllm/config` with the fleet key, naming itself by the
   provider's instance id in `X-LLMAO-Host`. Before pulling weights it
   checks each model's `vram_gb` and `disk_gb` against the card and the
   disk, and sizes servers that share a card (`hosting/README.md`, "Fit
   check" and "Sizing servers that share a card"). That name is the server's
   identity: the key it is looked up by in `fleet.hosts`, what its
   bearer is derived from, what an approval is granted to.
2. The portal answers with the servers the rental should run, each a
   model recipe from `models.yaml`, a container listen port, and the
   derived key. The public port the provider maps it to is never sent;
   the portal learns it from the provider's listing. Vast's instance
   listing and RunPod's pod listing both carry the container-to-public
   mapping; RunPod reassigns the port on every pod recreate, even on the
   same machine, and the next listing read follows it. The optional
   fourth host-row element that pinned a RunPod port is deprecated: it
   loads with a warning and only seeds the port until the listing names
   the rental.
3. The `fleet-lifecycle` runner reads the provider's listing to place
   each server at an address, then probes `/health` and, when the key
   or context window needs asking, `/v1/models`. A server moves through
   Awaiting, Loading, Healthy, and on trouble Unhealthy, Stalled,
   Rejected or Foreign (`docs/rental-lifecycle.md`).
4. When a server is Healthy, `DeploymentManager` adds a deployment to
   LiteLLM with `/model/new`, re-reading `/model/info` to confirm, and
   the proxy starts routing to it. When it is Unhealthy, Stalled,
   Rejected or Foreign, or on an unlisted host that is not Healthy, the
   deployment is deleted. `fleet.hosts` plus in-memory approvals are the
   single source of intent; what LiteLLM holds that nothing intends is
   an orphan, shown to admins and never deleted unattended. A
   deployment's identity is its listen URL plus model name
   (`DeploymentKey`), stamped into the LiteLLM row as
   `model_info.llmao_key`; pages and log lines name it by
   `Deployment.label`: the model, then where it runs ("qwen3-8b on
   Vast 53865410:8001", the listen port, since one host can run several
   servers; "grok-4 at xAI"), with the public port only where it
   differs. The green badge means Healthy **and** LiteLLM has that
   `api_base`. "Remove from LiteLLM" deletes the route and nothing else;
   the rental keeps running. LiteLLM's own `/health`, which sends real
   completions every four hours, is cached on the deployment by the skew
   runner.
5. From then on the `metrics-sampler` reads the server's `/metrics` every
   `sample_interval_s`, folds the readings into the current hour, and
   the `capacity-writer` stores each finished hour as a capacity value.
   `/admin/capacity` reads those as what each server did, beside the
   demand values for what was asked. Design: `docs/capacity-design.md`.

### A day

- **At portal start:** the team-id cache is warmed, the fleet makes its
  first pass before the skew runner is allowed to compare, and the
  demand rollup catches up on every closed day the store lacks.
- **Every interval:** the lifecycle probe (`health_interval_s`), the
  provider listings, Vast and RunPod on one clock (a minute), the skew
  and outside-edits checks (`skew_interval_s`), the metrics sample
  (`sample_interval_s`).
- **At UTC midnight, inside the proxy:** the prompt log's sink closes
  the day's file, gzips it, and deletes files past
  `prompt_log_retention_days`.
- **At 01:00 UTC:** the demand rollup, an hour's grace for LiteLLM's
  background flush of the spend log.
- **Daily:** `capacity-prune` and `memory-prune` delete what has
  outlived its retention in the memory store.

All of these are runners: `app.add_runner` in `main.py`, each one
`while True` loop with its own interval, listed by name in the portal
diagram under "Reference".

One thing is not a runner and not the portal's at all: the analysis of
the prompt log's content. An admin runs the scripts in `analysis/` at a
shell on the host, in the quiet hours; they read the day files and keep
their own store, and nothing of theirs reaches the portal except what
an admin writes down. Design: `docs/analysis-design.md`.

## Where state lives

| Where | What | Written by | Read by | Kept |
|---|---|---|---|---|
| Postgres, LiteLLM's tables | teams, keys, spend log, daily activity, deployments (`store_model_in_db`) | LiteLLM | the portal through the admin API | LiteLLM's own rules |
| LiteLLM's scheduler, in the same Postgres | the model cost map reload, every 24 hours, set once with `POST /schedule/model_cost_map_reload?hours=24` (master key); LiteLLM fetches the map from GitHub at startup and prices paid requests from it | an admin, by hand | LiteLLM | lost with a rebuilt database; the portal logs an ERROR at startup when it is missing |
| `/v1/memory`: `llmao:request:<id>` | access requests | the portal | `/admin` | pending ones always; decided capped at the last 50, lapsed approvals dropped, by `memory-prune` |
| `llmao:tiers` | the tier limits an admin changed, one value | `/admin` | key issuance | overwritten |
| `llmao:skew:` | what the outside-edits check found | `litellm-outside-edits` | the "Work needed" strip | rewritten each pass |
| `llmao:action:<stamp>` | what site admins did | the admin actions | `/admin` Recent work | `action_retention_days`, by `memory-prune` |
| `llmao:log:admin:`, `llmao:log:user:<uid>:` | notices: something happened that the admins, or one person, ought to know | whatever has something to say | `/admin`, the person's pages | until acknowledged |
| `llmao:capacity:<hour>:<server>` | a **capacity value**: what one server did in one hour | `capacity-writer` | `/admin/capacity` | `capacity_retention_days`, by `capacity-prune` |
| `llmao:demand:<hour>:<model>` | a **demand value**: what was asked of one model in one hour, with each project's share | `demand-rollup` | `/admin/capacity` | the same |
| `llmao:demand-day:<day>` | a **day marker**: fold version, sources, count, log status for a rolled-up day | `demand-rollup` | `demand-rollup` | the same |
| `/x1/llmao/prompt-log/prompts-<day>[.<tag>].jsonl`, `.gz` after the day; a tag per proxy when there are several | the **prompt log**: one record per request | the `prompt_log` hook, through loguru | `bin/llmao-prompt-log` for the rollup; the `analysis/` scripts | `prompt_log_retention_days`, by the sink; root only |
| `analysis_dir/prompts.db` | the **analysis store**: which days are in, the clusters of records with one exemplar each, the judge's verdicts | the `analysis/` scripts, run by an admin | the same scripts; never the portal | `analysis_retention_days`, by the scripts; root only |
| in the portal's memory | `Fleet` (servers, deployments, approvals, rentals, orphans), `HourlyRollup` (the hour being sampled), the team-id cache | the runners | the pages | lost at restart, rebuilt from config and probing |
| `config.yaml`, `litellm.yaml` | settings, secrets, `fleet.hosts`, providers | Puppet | the portal, the proxy | the node data in p6 |
| `models.yaml` | model recipes, capability chips, governance fields | committers | the portal | this repository |

Per-project token caps are still team metadata in LiteLLM. Those three
stored kinds in the capacity domain have one name each, capacity value,
demand value and day marker; "row" means a row of LiteLLM's spend log
or a line of a rendered table.

### Changing the shape of stored data

Stored values outlive the code that wrote them, so each kind has a rule
for how a change reaches history.

- **Demand values are re-derived.** `FOLD_VERSION` in `llmao/capacity.py`
  is stamped into every day marker. When the fold changes what a demand
  value holds or what counts as demand, the constant is bumped, and the
  rollup's next run treats every day whose marker carries an older
  version as missing: it re-reads that day from LiteLLM's spend log and
  the prompt log, deletes the day's old demand values, writes the new
  ones and a new marker, oldest day first, one day at a time, stopping
  at the first failure and resuming next run. Nobody touches the store
  by hand. Observed on 2026-11-04, version 2 to 3: 89 days, the whole
  retention window, re-rolled in about five minutes, roughly three
  seconds a day, with the page serving throughout and reading a mix of
  old and new shapes, which the reader tolerates. Both design docs name
  the version and what each bump changed.
- **Capacity values are not.** They are written once from `/metrics`
  readings that cannot be taken again, so they carry no version. A
  change to their shape is a change the reader must tolerate for a
  retention window.
- **Prompt log records** gain fields; a reader treats a missing field
  as null, so older files stay readable. The record is built from
  LiteLLM's standard logging payload alone, never from the raw request.
- **Everything else** in the memory store is small enough to be
  rewritten or to lapse under its retention.

## The code

| Module | Role | Design |
|---|---|---|
| `main.py` | construct the asfquart app, build `Fleet` and `LiteLLMBackend`, register the runners | |
| `pages.py`, `api.py` | the HTML pages and the JSON API; both bind to `asfquart.APP` | |
| `llmao/auth.py`, `llmao/seam.py` | identity from the session; authorization per project; the project-scoped team and key operations | `docs/access-control-design.md` |
| `llmao/proxy/client.py` | `LiteLLMBackend`: the one transport to LiteLLM's admin API and its managers for teams, keys, metering, tiers, requests, skew, notices, memory | |
| `llmao/proxy/deployments.py` | `DeploymentManager`: what LiteLLM has, and the only writes that change it | `docs/fleet-reconcile-design.md` |
| `llmao/fleet.py`, `llmao/intent.py`, `llmao/reconcile.py` | the live fleet, what we intend to serve, and the pure joins between intent, rentals and LiteLLM | `docs/fleet-reconcile-design.md` |
| `llmao/provisioning.py`, `llmao/vllm_client.py`, `llmao/rentals/` | the rental's config at boot; what we read from a vLLM process; what each provider reports about our rentals (`Rental`, `Listing` and the `ListingReader` in the package, one module per provider) | `docs/rental-protocol.md` |
| `llmao/deployment.py` | one intended deployment and what has been observed of it: the rules (lifecycle, signals, badges) and the model roll-up | `docs/rental-lifecycle.md` |
| `llmao/models.py` | `models.yaml` | |
| `llmao/sampler.py`, `llmao/capacity.py`, `llmao/planning.py` | reading `/metrics`; capacity values, demand values, the rollup and the pruner; what the values say, for the page | `docs/capacity-design.md` |
| `llmao/prompt_log.py`, `litellm_hooks.py`, `bin/llmao-prompt-log` | the record, the day files and the rollup of a day; the hooks LiteLLM loads; the tool the runner spawns | `docs/prompt-logging-design.md` |
| `llmao/access_requests.py`, `llmao/actions.py`, `llmao/pruner.py` | requests a person makes and an admin answers; the admin action log; daily retention | |
| `llmao/token_window.py` | a rolling token allowance as daily buckets | |
| `llmao/fmt.py` | figures and moments as a person reads them | |
| `bin/` | the admin tools run at a shell on the host | `bin/README.md` |
| `analysis/` | the prompt log's reports and content analyses, R&D outside the package; nothing in `llmao/` or `bin/` imports from it | `docs/analysis-design.md`, `analysis/README.md` |
| `hosting/` | what runs on the rentals: `provision.sh`, the installer, the RunPod image | `hosting/README.md` |
| `tests/` | the suite, with `MockBackend` and a fake transport; injected only by tests, never a runtime mode | `docs/llmao-harnesses.md` |

## Vocabulary

The words the pages and the fleet code share.

- A **model** is what a user names by the `model` parameter
  (`qwen3-8b`). A **deployment** is one place it is served: a vLLM
  server on a rental, or a provider's endpoint. One model may have
  several deployments at once; LiteLLM's `order` puts our rentals first.
- **Self-hosted** means we control the virtual machine, not that we own
  the hardware (the ASF owns none). A model carries a vLLM recipe if we
  can run it ourselves and says nothing about where it is served; that
  is each deployment's.
- **Privacy** is a user-facing field answering "will my prompt leave the
  LLMs we control?": **Private**, served only by vLLM on machines we
  control; **External**, sent to a third party; **Mixed**, both kinds,
  or a deployment config does not list. Mixed is the least private, so
  a Private badge is never shown for a model that could route
  externally, and the wording must not overclaim: a GPU host's operator
  can in principle observe a rented machine's memory.
- A **rental** is a machine as its provider reports it and as we talk
  to it; a **server** is one vLLM process on it. A
  server's **name** is the provider's id, its **address** is where it is
  dialed, known only once the listing places it.
- **Usage** is LiteLLM's aggregate, what budgets run on. **Demand** is
  what the rollup derives from the spend log and the prompt log. They
  are compared once, in the reconciliation figure, and never mixed.
- **What users see** per model: Available, Degraded or Unavailable; the
  context window as the minimum across healthy deployments; concurrency
  as an upper bound of full-context requests; never an Awaiting, Loading
  or Stalled deployment. The Models page is a definitions-first table
  (name, id, Available, Request a key); context, license and hosting
  live in Details, and the supply-path fields there are site-admin only.
  Available is policy (always true until the models allow-list exists)
  **and** in service **and** in LiteLLM: a self-hosted model with
  nothing Healthy or no deployment is No, and the sort puts No last.
  **What admins see** besides: the attention strip, a replica summary,
  and the deployments drill-down with one primary action and a menu for
  the rest, showing measured KV cache against the served context window
  (the cache from each `/metrics` reading, the window from `/v1/models`
  with the working key, asked on the transition into Healthy and again
  until it has answered). A `--max-model-len` above what the cache holds
  makes vLLM hang rather than error, which that view is the only way to
  see.

## Rules worth knowing

- **Always asfquart.** No dev auth mode. `config.yaml` is loaded as
  `APP.cfg`, a Box, read with dotted access. Standalone
  `python main.py` watches `config.yaml` for changes; production
  restarts the service after Puppet writes it.
- **HTML mutations are `POST /do-*` then 303** to a GET display, with a
  flash for status. JSON handlers use `@api` in `api.py`. Do not wrap
  the Quart ASGI app with Werkzeug ProxyFix.
- **Every write to LiteLLM goes through `LiteLLMBackend`,** and every
  deployment write through `DeploymentManager`, which confirms by
  re-reading. The offline `MockBackend` lives under `tests/` and is a
  test fixture, not a second runtime.
- **Single source of intent.** `fleet.hosts` plus in-memory approvals say
  what should run; servers and LiteLLM deployments are derived. A
  deployment config intends but LiteLLM lacks is a visible skew, not a
  mystery, and nothing deletes an orphan unattended.
- **The proxy-to-rental hop is plain HTTP** on the provider's public port,
  authenticated by the per-rental bearer. It is not TLS.
- **A service that cannot do what its config says does not start.**
  A missing required setting, or a prompt-log directory that is not
  there, is a startup error, never a quiet default.
- **An exception in a log is a bug.** Recoverable paths are handled;
  what is logged as an exception is something to fix.
- **A `models.yaml` edit is not a live deployment.** The proxy does not
  read that file; LiteLLM keeps its deployments in its database
  (`store_model_in_db: true`), and a change reaches it only when the
  portal POSTs `/model/new` again. A model carries a vLLM recipe or a
  static `api_base`, one or the other, fail-fast; self-hosted is a
  property of a deployment, never written in `models.yaml`; a self-host
  deployment's `litellm_params.model` is `hosted_vllm/<name>`, not
  `openai/`.
- **The pages' house rules.** ASF vocabulary only (project, person,
  purpose); script-first, and a secret is shown once; every
  mutation flashes; the proxy being down is a loud banner, never silent
  zeros; supply-path model fields are site admin only.

The backlog is in GitHub issues; `docs/STATUS.md` holds what has not yet
moved to the document that owns it. Quickstart and the API surface:
`../README.md`.

## Reference

### /admin, the admin's inbox

Four pages share a row of pills under the heading: Overview, Capacity,
Tiers, Service keys. Work needed lists everything that needs a site
admin, the skew store's items and the fleet's (a machine nobody intends,
a stalled or unhealthy deployment, an orphan in LiteLLM) with their
buttons and the Approve modal; `/models` shows no list of them, only each
deployment's row with its state and buttons, which a Work needed item
links to. The tiles run in the order of the sections. The Gateway tile
carries the LiteLLM version against the pin, free space on the disk the
prompt log grows on (warm under 15%; the DataDog half of disk monitoring
is Infra's), and each provider's listing with how long since it was
read, warm with the last error once a listing is older than three
listing intervals, because RunPod's v1 API was retired and the last
report stood for a day with nothing saying so. A stale listing concludes
nothing about the hosts it lacks: a `/models` row no listing names says
the listing is stale rather than that the rental may have ended. A read
of LiteLLM that fails leaves a dash on its tile and "Could not read
LiteLLM" in its section, never a 0.

### Inside the portal

What runs in this process and what each part reads or writes. The HTML
and JSON handlers answer requests; the runners are the control plane and
the meters; everything they learn sits on `Fleet` or in the memory
store, where the pages read it.

```mermaid
flowchart LR
  subgraph handlers [request handlers]
    AUTH[OAuth + session<br/>require + seam.authorize]
    PAGES["pages.py: / projects keys<br/>models admin admin/capacity help"]
    JSON["api.py: /vllm/config, /models.json<br/>/v1/projects/…/usage, budget, /healthz"]
  end
  subgraph state [in-process state]
    FLEET["Fleet: servers, deployments,<br/>approvals, rentals, orphans"]
    ROLLUP[HourlyRollup]
  end
  subgraph runners [runners]
    LIFE[fleet-lifecycle]
    RUNPOD[runpod-rentals]
    SKEW[litellm-skew]
    EDITS[litellm-outside-edits]
    SAMPLER[metrics-sampler]
    WRITER[capacity-writer]
    DEMAND[demand-rollup]
    PRUNE[capacity-prune<br/>memory-prune]
  end
  subgraph backend [LiteLLMBackend, one transport]
    MGRS[teams keys metering tiers<br/>requests skew log deployments]
    MEM[MemoryStore]
  end
  RENTALS[vLLM servers]
  LITELLM[LiteLLM admin API]
  VAST[Vast API]
  RP[RunPod API]

  AUTH --> PAGES
  AUTH --> JSON
  PAGES --> MGRS
  PAGES --> FLEET
  JSON -->|config for a rental| FLEET
  LIFE -->|listing| VAST
  LIFE -->|probe /health, /v1/models| RENTALS
  LIFE --> FLEET
  LIFE -->|after_probe: sync_selfhost| MGRS
  RUNPOD --> RP
  RUNPOD --> FLEET
  SKEW -->|/model/info, /health| MGRS
  SKEW --> FLEET
  EDITS --> MGRS
  SAMPLER -->|/metrics| RENTALS
  SAMPLER --> ROLLUP
  WRITER --> ROLLUP
  WRITER --> MEM
  DEMAND -->|/spend/logs/v2, one closed day| MGRS
  DEMAND --> MEM
  PRUNE --> MEM
  MGRS --> LITELLM
  MEM -->|/v1/memory| LITELLM
```

### Class relationships

`Fleet` is built at startup from `config.yaml` (`intent.intended_deployments`
turns `fleet.hosts` and `providers` into `IntendedDeployment` rows) and
holds the fleet state the runners and pages read. `LiteLLMBackend` takes
the same `Fleet`; it and its `DeploymentManager`
(`llmao/proxy/deployments.py`, which adds and deletes deployments and
confirms every write by re-reading `/model/info`) are the only things
that write deployments to LiteLLM. `Deployment` (`llmao/deployment.py`)
is one intended deployment and what has been observed of it; the
lifecycle and skew rules are its methods, reading its own stored
observations at a given clock (`lifecycle`, `vllm_signal`,
`litellm_signal`, `counted`, `badges`), with the four thresholds handed
in at construction. The same module holds the state names and the
roll-up of one model's deployments (`model_status`). `fleet.py` builds
the deployments and runs the observers; `deployment.py` imports nothing
of it.

```mermaid
classDiagram
  class Fleet {
    +servers: the self-hosted deployments
    +deployments: list~Deployment~
    +models: models.yaml rows
    +provisioning: ProvisioningRecord
    +approvals: dict~host, Approval~
    +litellm: LiteLLMDeployments
    +orphans: list~Orphan~
    +listing_reader: ListingReader
    +discovered: dict~name, Discovered~
    +ready: Event
    +run_lifecycle()
    +probe_all()
    +place_servers()
    +approve_models()
    +model_rollup()
  }
  class Deployment {
    +model_name, name, served_name
    +self_hosted
    +provider, litellm_model
    +host, address, listen_port, public_port
    +api_key
    +rental: Rental
    +unlisted, unlisted_passes
    +probe: VllmProbe
    +state
    +config_served_at, first_probed_at, first_reached_at
    +last_ok, fails
    +key_rejected, rejected_passes
    +kv_cache_tokens, observed_max_model_len
    +litellm: tuple~LiteLLMDeployment~
    +litellm_health: LiteLLMHealth
    +skew: list
    +api_base
    +in_litellm
    +record_probe()
  }
  class IntendedDeployment {
    +key: DeploymentKey
    +model_name, name, origin
    +host, listen_port, recipe, api_key
    +provider, litellm_model, api_base
  }
  class Approval {
    +host
    +models
    +at
  }
  class Rental {
    +provider, id, name
    +host, ports, status
    +usd_per_hour
    +gpu, gpus, vram_gb
    +disk_gb, volume_gb, disk_used_gb
    +hardware
  }
  class VllmProbe {
    +url, at
    +reached, ok, error
    +served_status, max_model_len
    +key_rejected
  }
  class LiteLLMBackend {
    +deployments: DeploymentManager
    +memory: MemoryStore
    +teams, keys, metering, tiers
    +requests, skew, log
    +warm()
    +run_skew()
    +watch_outside_edits()
  }
  class DeploymentManager {
    +fleet
    +fetch_deployments()
    +add_deployment()
    +delete_deployment()
    +ensure_providers()
    +sync_selfhost()
    +check_config_skew()
    +check_health_skew()
  }
  class LiteLLMDeployments {
    +rows
    +read_at
    +under(key)
  }
  class ModelStatus

  Fleet "1" *-- "0..n" Deployment : deployments
  Fleet "1" *-- "0..n" Approval : approvals
  Deployment "1" o-- "1" IntendedDeployment : intent
  Deployment "1" o-- "0..1" Rental : placed on
  Deployment "1" o-- "0..1" VllmProbe : last probe
  Fleet "1" -- "1" LiteLLMBackend : held by
  LiteLLMBackend "1" *-- "1" DeploymentManager : deployments
  DeploymentManager ..> LiteLLMDeployments : fetch_deployments()
  Fleet ..> LiteLLMDeployments : update_litellm_deployments()
  Deployment ..> ModelStatus : model_status()
```

The capacity side has its own small set, all in `llmao/capacity.py` and
`llmao/sampler.py`, sharing nothing with the fleet classes but the
`Fleet` the sampler reads its targets from:

```mermaid
classDiagram
  class MetricsSampler {
    +targets()
    +sample_once()
    +run()
  }
  class HourlyRollup {
    +record()
    +missed()
    +take_finished()
    +put_back()
  }
  class Hour {
    +hour, server, model_name
    +readings, busy, queueing
    +kv_sum, kv_peak, counters, buckets
    +usd_per_hour
    +row()
  }
  class CapacityStore {
    +write() / read()
    +write_demand() / read_demand()
    +demand_days_done()
    +mark_demand_day() / clear_demand_day()
    +prune()
  }
  class CapacityWriter {
    +write_finished()
    +run()
  }
  class CapacityPruner {
    +run()
  }
  class DemandRollup {
    +missing_days()
    +roll_up(day)
    +roll_up_missing()
    +run()
  }
  class UsageManager {
    +spend_log(day)
  }
  MetricsSampler --> HourlyRollup : record()
  HourlyRollup "1" *-- "0..n" Hour
  CapacityWriter --> HourlyRollup : take_finished()
  CapacityWriter --> CapacityStore : write()
  CapacityPruner --> CapacityStore : prune()
  DemandRollup --> UsageManager : spend_log(day)
  DemandRollup --> CapacityStore : write_demand(), mark_demand_day()
  CapacityStore --> MemoryStore : /v1/memory
```
