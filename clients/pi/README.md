# Pi extension

Apache LLMAO as a provider for the [Pi coding agent](https://pi.dev). People
install it with `pi install git:github.com/apache/tooling-llmao@main`, which
reads the `pi` manifest in the repository's root `package.json`; setup for
users is in `docs/help/pi.md`, and the reasoning behind it in
`docs/llmao-harnesses.md`.

- `catalog.js` is everything that decides what Pi sees: which models, their
  windows, output ceilings, image input and thinking levels. Governor's rules,
  plain JavaScript so CI can test it with any Node.
- `index.ts` is the Pi wiring: the provider, `/login`, the fetch, and the
  `before_provider_request` handler that adds `reasoning_effort`.

Nothing here names a model. A change to `models.yaml` needs no change here.

## Testing

`make test` runs `catalog.test.mjs` through `tests/test_pi_extension.py`, and
skips it without Node 18 or later. Directly:

```shell
node --test clients/pi/catalog.test.mjs
```

`index.ts` is type-checked against Pi rather than tested, since it needs Pi's
packages. Its imports resolve from where the file sits, so copy it beside
them in a scratch directory:

```shell
mkdir /tmp/pi-check && cd /tmp/pi-check
npm init -y && npm pkg set type=module
npm install @earendil-works/pi-coding-agent typescript @types/node
cp -r path/to/tooling-llmao/clients/pi ./pi
npx tsc --noEmit --strict --allowJs --checkJs --skipLibCheck \
  --module NodeNext --moduleResolution NodeNext --target ES2023 --lib ES2023,DOM \
  --types node pi/index.ts
```

Written against Pi 1.8.0, and checked end to end with it against a stand-in
gateway: the refresh at interactive startup, the list it saves, and the
request sent at every thinking level. Pi moves quickly; when it breaks, it
will be in `index.ts`, and the type-check is the first place to look.
