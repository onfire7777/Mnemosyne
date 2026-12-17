# Connect hosted AI accounts to one memory

Run one Mnemosyne server on the machine holding your shared profile. ChatGPT, Claude and Gemini connect to its HTTPS endpoint. During each account's OAuth consent flow, sign in as the same memory owner. Eligible subscriptions can then recall the same records, and accounts with write permission can save new memories. The assistant accesses your Mnemosyne store when it invokes a connected tool. Bringing in earlier conversations requires a separate import.

## Configure the identity provider

Register each host as an OAuth client at your identity provider. Enable the authorization-code flow with PKCE S256 and register the redirect URL prescribed by that host. Configure JWT access tokens signed with RS256 or ES256. Publish OAuth authorization-server or OpenID discovery and a JWKS endpoint. For sessions that should survive access-token expiration, enable refresh tokens under your identity provider's policy. [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) · [OpenAI OAuth requirements](https://developers.openai.com/plugins/build/auth)

Configure the resource audience to the complete public MCP URL, including the path. Issue a space-separated JWT `scope` claim with `memory:read`, plus `memory:write` when the owner grants permission to save or replace memories and `memory:delete` when the owner allows erasure. Mnemosyne checks the signature, issuer, audience and expiry before matching the subject and OAuth client registration. The token needs `sub` and either `client_id` or `azp`. Client secrets belong in the vendor's OAuth client settings.

Install the locked dependencies from the checkout before creating the configuration. These commands work in PowerShell and POSIX shells.

```text
uv sync --locked --extra mcp --extra native
```

The native extra builds the Rust kernels in `rust/mnemosyne-native` and requires Cargo. Omit `--extra native` to use Python alone. Include any other extras your installation uses, such as `--extra postgres` or `--extra sqlitevec`. An exact sync removes extras you leave out. The remaining commands use that environment unchanged. Run `uv run --no-sync mneme profile doctor` to check the active implementation.

If this machine has no profile yet, follow [the profile setup](shared-profiles.md) first. Create the server configuration from the selected profile, using your identity provider's issuer, signing-key URL, registration IDs and verified subject. Repeat `--subject` to link another login. For a named profile, add `--profile "PATH_TO_PROFILE_JSON"`. These example addresses and identifiers are placeholders.

```text
uv run --no-sync mneme profile host-config --resource https://memory.example.com/mcp --issuer https://identity.example.com/realms/memory --jwks-url https://identity.example.com/realms/memory/protocol/openid-connect/certs --subject verified-subject-from-your-issuer --client chatgpt-client-id=chatgpt --client claude-client-id=claude --client gemini-client-id=gemini --out hosted.json
```

The command writes the following structure using the profile's tenant and user.

```json
{
  "resource": "https://memory.example.com/mcp",
  "issuer": "https://identity.example.com/realms/memory",
  "jwks_url": "https://identity.example.com/realms/memory/protocol/openid-connect/certs",
  "clients": {
    "chatgpt-client-id": "chatgpt",
    "claude-client-id": "claude",
    "gemini-client-id": "gemini"
  },
  "owners": {
    "verified-subject-from-your-issuer": { "tenant_id": "personal", "user_id": "owner" }
  }
}
```

A second AI subscription using the same identity-provider login shares this owner automatically. If your identity provider issues a different subject to the second registration, add that verified subject to `owners` with the same pair. Keep other people out of a personal profile. Use a separate tenant and user for each owner on a multi-owner server, as described [below](#start-the-endpoint). Startup checks the durable owner binding for each tenant. To use a local copy of the signing keys, replace `jwks_url` with `jwks_file`. Relative key paths resolve next to `hosted.json`.

### Authorize automatically registered clients

For a pre-registered OAuth app, configure the same issuer-assigned client ID in the AI client and in `hosted.json`. A client using **Dynamic Client Registration (DCR)** can receive a new ID for each connection or installation. Start with a pre-registered client or a known client metadata URL in the server configuration. Begin the new client's sign-in, then find that registration in your issuer's administration console using the authorization event and verified redirect URI. Add its exact ID to the existing `clients` map with a writer label, restart `mneme profile host` with the updated configuration, and reconnect. [OpenCode OAuth registration](https://opencode.ai/docs/mcp-servers/#client-registration)

For a **Client ID Metadata Document (CIMD)**, the registration ID is the full document URL. Allowlist the exact URL your issuer places in the access token's `client_id` or `azp`. ChatGPT's MCP management page shows the document URL and redirect URI for that connection. Some use a callback-specific URL. Antigravity publishes its own document URL. [OpenAI OAuth registration](https://developers.openai.com/plugins/build/auth) · [Antigravity OAuth setup](https://antigravity.google/docs/mcp)

## Start the endpoint

From the same checkout, start the existing personal profile with the OAuth mappings you created and the same store as your local clients.

```text
uv run --no-sync mneme profile host --oauth-config hosted.json
```

If you created a named profile, add `--profile "PATH_TO_PROFILE_JSON"`. The command verifies that all configured OAuth subjects map to this profile's owner. A deployment serving several owners can use `uv run --no-sync mneme-mcp --sdk-streamable-http --backend sqlite --store "ABSOLUTE_STORE_DIRECTORY" --hosted-oauth hosted.json` with a separate tenant per owner.

Mnemosyne listens on `127.0.0.1:8765`. Route the public HTTPS hostname through a TLS reverse proxy on that machine. For example, with DNS pointing to your server and Caddy installed, run the following in a second terminal. Keep the HTTP service and proxy running while the hosted clients need access. [Caddy reverse proxy](https://caddyserver.com/docs/quick-starts/reverse-proxy)

```text
caddy reverse-proxy --from memory.example.com --to 127.0.0.1:8765
```

Open `https://memory.example.com/.well-known/oauth-protected-resource/mcp`. The response should advertise the exact resource, issuer and memory scopes from your configuration. An unauthenticated request to `/mcp` should return HTTP 401 with the discovery URL. A different endpoint path must match both the public `resource` and `--sdk-streamable-http-path`.

## Connect the accounts

| Host | Where to connect | Access |
| --- | --- | --- |
| ChatGPT web | In **Plugins**, choose **Add custom MCP server**, enter the public URL, select OAuth and the registered client, authorize, then install the plugin. Legacy workspaces use **Settings → Apps → Create**. | OpenAI documents read/fetch access for Pro. Business, Enterprise and Edu can enable writes according to workspace permissions. Deep research uses read/fetch. Copy the exact callback URL shown for your connection. [OpenAI setup](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) |
| Claude web and remote Claude Desktop connectors | In **Customize → Connectors**, add a custom connector, paste the URL and choose **Use your own OAuth client** with the registration's credentials. Enable the connector in the chat. | The owner signs in separately for each account. Managed workspaces may need an administrator to add the connector. Anthropic documents the redirect URL for pre-registered OAuth clients. [Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) |
| Gemini personal | On Gemini web, open **Settings → Connected Apps → Add a custom app**, paste the URL, and expand the advanced options for a pre-registered client. Use the connected app on web or mobile. | Google's documented availability covers eligible US personal accounts, age 18+, English and enabled activity history. Google's automatic registration flow expects a registration endpoint on the issuer. [Gemini account eligibility and setup](https://support.google.com/gemini/answer/17209137) · [Gemini OAuth](https://developers.google.com/connected-apps/mcp/oauth) |
| Gemini Enterprise | Create a **Custom MCP Server** data store. Supply the HTTPS URL, OAuth authorization and token URLs, client ID, client secret and memory scopes. Add the connector to the app or agent. | Configure the issuer to mint the exact resource audience for this client. Google provides an authorization URL parameter field for providers that request an explicit audience. [Google Cloud connector setup](https://docs.cloud.google.com/gemini/enterprise/docs/connectors/custom-mcp-server/set-up-custom-mcp-server) |

## Verify sharing

1. In a write-enabled account, select Mnemosyne and ask it to remember that the fictional garden key hangs beside the marigolds. Confirm that `capture` returns a stored evidence ID.
2. In a second account, select Mnemosyne and ask where the garden key hangs. The hosted `search` result contains evidence IDs and citation URLs. `fetch` returns the authorized source text. Its ID should match the capture from the first account.
3. For the native ranked response, call `deep_search`. For record provenance, call `get` with the evidence ID. `reflect` requires a configured grounded-answer provider. The tool definition exposes no owner, role or privilege argument. A write-enabled account can also call `supersede` to replace an outdated memory (`memory:write`; an assertion is replaced only by a correction the user stated). `forget` erases one memory and requires the separate `memory:delete` scope.

Each captured record carries the authenticated agent label and an opaque connection identifier. Turns recorded through the lifecycle path (`observe_turn`, the Claude and Codex hooks, the Hermes provider) carry the writing client in `metadata.agent_id`; a turn another client already stored keeps its first writer's label. A hosted connection may span several conversations or change on token renewal. Evidence URLs require the same authorized access as the underlying source. The hosted `search(query)` and `fetch(id)` responses use OpenAI's citation format for company knowledge and deep research. [Search and fetch compatibility](https://developers.openai.com/api/docs/mcp)

If account linking returns HTTP 401, check the token's issuer, complete audience, approved client ID and subject mapping. HTTP 403 at connection time indicates missing `memory:read`. A denied capture requires both a write-capable vendor plan and `memory:write` consent. If a record is missing, compare the SQLite directory, tenant and owner at both ends.
