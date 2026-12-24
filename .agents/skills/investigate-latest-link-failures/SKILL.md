---
name: investigate-latest-link-failures
description: >-
  Investigate the latest External Links GitHub Actions failure by verifying one
  example URL per host in the user's local Chrome browser (via Chrome DevTools
  MCP) and producing a filtered report of real failing URLs. Use when the user
  invokes /investigate-latest-link-failures or asks to triage the latest
  External Links action run.
---

# Investigate Latest Link Failures

Triage the latest `External Links` (`.github/workflows/links.yml`) GitHub Actions run by separating GitHub-runner blocks and auto-resolving bot challenges from genuine broken links.

## Step 1: Check MCP Availability & Prompt User to Start Local Chrome

First, verify whether the `chrome-devtools` MCP server is available in this session (e.g., listed under `# chrome-devtools` in your MCP servers or callable via `call_mcp_tool(ServerName="chrome-devtools", ToolName="list_pages", Arguments={})`).

Then, **before running any browser checks**, instruct the user to complete setup and **stop and wait for their reply**:

1. **If the `chrome-devtools` MCP server is NOT available**, tell the user to add it to `~/.gemini/config/mcp_config.json` (and reload/reconnect under **`...` → MCP Servers** in the Antigravity IDE side panel, **Plugins → Installed → MCP Servers** in the Antigravity App, or `/mcp` in CLI):
   ```json
   {
     "mcpServers": {
       "chrome-devtools": {
         "command": "npx",
         "args": [
           "-y",
           "chrome-devtools-mcp@latest",
           "--browser-url=http://127.0.0.1:9222"
         ]
       }
     }
   }
   ```
2. Start Chrome in the background:
   ```bash
   google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug
   ```
3. Navigate to `chrome://inspect/#remote-debugging`, ensure remote debugging is turned on, and close that settings tab.
4. Set the agent to **Turbo mode** so the parallel browser checks don't spam or time out on per-call MCP permission prompts.
5. Reply when ready.

Do **not** proceed to browser checks until the user confirms Chrome (and MCP, if needed) and Turbo mode are ready.

## Step 2: Fetch Latest `External Links` Action Log

Once the user replies:

1. Verify `call_mcp_tool(ServerName="chrome-devtools", ToolName="list_pages", Arguments={})` succeeds.
2. Fetch the latest `External Links` (`links.yml`) run and its `Links` job log using `gh` (needs network and keyring access):
   ```bash
   gh run list --repo buddhist-uni/buddhist-uni.github.io --workflow links.yml --limit 1 --json databaseId,status,conclusion,createdAt
   ```
   Then get the `Links` job ID and download its raw log to `/tmp/gh_links_log.txt`:
   ```bash
   gh api repos/buddhist-uni/buddhist-uni.github.io/actions/runs/<RUN_ID>/jobs --jq '.jobs[] | select(.name=="Links") | .id'
   gh api repos/buddhist-uni/buddhist-uni.github.io/actions/jobs/<JOB_ID>/logs > /tmp/gh_links_log.txt
   ```

## Step 3: Extract One Example URL per `(host, status)` Pair

Run the helper script to parse `## Errors per input` (up to `## Timeouts per input`) and write one example URL per unique `(host, gha_status)` pair (so a spurious `403` on a host never masks a real `404` on that same host):

```bash
python3 .agents/skills/investigate-latest-link-failures/scripts/parse_errors.py extract /tmp/gh_links_log.txt /tmp/urls_to_check.json
```

## Step 4: Verify Hosts in Local Chrome (Two-Stage Check)

Define a lightweight subagent type with `define_subagent` (`EnableMCPTools: true`, `EnableWriteTools: false`, `EnableSubagentTools: false`) so each worker has direct access to `chrome-devtools` MCP tools via `call_mcp_tool`. Split the extracted host URLs into about 6–8 batches and launch parallel instances of that subagent (`Model: "flash"`). Instruct each subagent:

1. Open **one** blank tab (`new_page(url="about:blank", background=true)`) and use only its `pageId`.
2. **Stage 1 (Fast pass)**: For each URL:
   - Call `navigate_page(pageId=<id>, type="url", url=<url>, timeout=3000)`. (Timeout is expected on slow pages—do not retry.)
   - Call `list_network_requests(pageId=<id>, resourceTypes=["document"], pageSize=5)` to read the document HTTP status.
   - If the status is `200` (or `304` cached, or redirects to `200`, including PDFs rendered in Chrome's PDF viewer or triggered as downloads) and the title is not a bot challenge (`"Just a moment..."`, `"Checking your browser"`, `"Let's confirm you are human"`, `"Making sure you're not a bot!"`, etc.), classify as `ok`.
3. **Stage 2 (Challenge wait)**: Only if Stage 1 hits a `403`, `429`, `405`, or bot-challenge title:
   - Wait ~6–8 seconds (e.g., `evaluate_script` with `async () => { await new Promise(r => setTimeout(r, 7000)); return {url: location.href, title: document.title}; }`) and re-check `list_network_requests(pageId=<id>, resourceTypes=["document"], pageSize=10)`.
   - If a subsequent `200` document request appeared and the title changed to real content, classify as `ok` (auto-resolved managed challenge).
   - Otherwise, check `get_network_request` on the `403`/`429`/`405` `reqid` for challenge headers (`cf-mitigated`, `x-amzn-waf-action`) vs static origin/WAF blocks (e.g., CloudFront `403`, Varnish `403`), and the page content to classify as `hard_block` or `interactive_challenge`.
4. Close the tab (`close_page(pageId=<id>)`) when done and return JSON results.

Note: Classify as spurious (`ok`) any host whose HTML renders normally despite an origin `500` (such as `newbooksnetwork.com`) or fake `404` (e.g. `collection.bccampus.ca`), etc. Keep as real failures genuine `404`s, `500`/`502`/`503` error pages, `net::ERR_*` (DNS/TLS/connection failures), local timeouts, confirmed `hard_block`s / `interactive_challenge`s, retirement/login-wall redirects (e.g., `bartleby.com` → retirement notice, `listennotes.com`/`lnns.co` → login gate), and soft-404 redirects to a repository homepage (e.g., `irep.ntu.ac.uk`).

## Step 5: Generate the Filtered Report Artifact

Save the confirmed real-failure `(host, gha_status)` pairs (keyed as `"host|gha_status"` -> local status note) to `/tmp/keep_pairs.json`, then run:

```bash
python3 .agents/skills/investigate-latest-link-failures/scripts/parse_errors.py filter /tmp/gh_links_log.txt /tmp/keep_pairs.json /tmp/real_failing_urls.md
```

Write the resulting markdown to `real_failing_urls.md` in the conversation artifact directory (`UserFacing: true`) and link it in your final response.
