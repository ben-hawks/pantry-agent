# Pantry Agent

A Home Assistant add-on that does four things:

- pulls your grocery history from **Walmart, Costco and ALDI**: order emails, costco.com warehouse receipts, and scanned paper receipts
- estimates what's still in the house and when it'll spoil or run out
- suggests meals that use what you have and puts the ones you accept on the **Beacon** meal plan
- learns what you like and what you regularly buy over time

```
 Gmail (IMAP) ─┐                         ┌─> Beacon meal plan + recipes (/beacon-data API)
 costco.com ───┼─> Claude: extract ──> SQLite ──> inventory ──> Claude: meal ideas ─┤
 receipt scans ┘   + normalize        history    estimate                          ├─> HA notifications (Add / Not this)
                   + shelf life       votes,     (spoilage +                       ├─> HA sensors: use soon / restock
                                      feedback   consumption)                      ├─> MCP connector ─> each person's Claude / Claude Duet
                                                                                   └─> Grocy stock (optional mirror)
```

## How it works

| Piece | What it does |
|---|---|
| `sources/imap_mail.py` | Searches each mailbox with Gmail search syntax for Walmart, Costco.com and ALDI (Instacart) order emails. The last email for an order wins, so substitutions and refunds are reflected, unless it lists far fewer items (for example a "+40 items" teaser). |
| `sources/email_html.py` | Converts ~140 KB of retailer HTML to ~5 KB of text. Image alt text is kept (Walmart shows items as images), and the order JSON Costco embeds in a comment is kept too. |
| `sources/costco_web.py` | Signs in to costco.com with Playwright Chromium (persistent profile) and calls the receipts API the Orders page uses. In-warehouse trips never send email, so this is the only automatic way to get them. |
| `sources/receipt_scan.py` | Photos and PDFs uploaded in the Pantry panel or dropped into `/share/pantry_agent/receipts`, read with Claude vision. |
| `llm.py` | Every Claude call: structured outputs, adaptive thinking, and server-side refusal fallback. Products are normalized once per store and raw name, then cached. |
| `inventory.py` | Each purchase runs out at whichever comes first: spoilage (shelf life) or consumption (median gap between repeat purchases ÷ quantity). Household corrections ("used up", "still have") override the estimate. |
| `preferences.py` | Accepted, rejected and rated meals plus most-bought foods are fed into meal planning. |
| `integrations/beacon.py` | Writes meals and recipes with the same merge rules as Beacon's own `beacon_set_meal_plan`. Only open slots are filled. |
| `mcp_server.py` | Remote MCP connector with per-person voting, so two Claude Duets can coordinate (see below). |
| `web.py` | Pantry sidebar panel through HA ingress: meal ideas, receipt upload, pantry estimate, ratings. |

## Setup

1. **Add the repository:** Settings → Add-ons → Add-on Store → ⋮ → Repositories → `https://github.com/ben-hawks/pantry-agent`. Then install **Pantry Agent**.
2. **Anthropic API key:** put it in `anthropic_api_key`. Both `model` and `extraction_model` default to `claude-opus-5-5`. Extraction is high volume, so you can point `extraction_model` at a cheaper model if cost matters.
3. **Email:** for each Gmail account, create an [app password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification) and add an entry:
   ```yaml
   email_accounts:
     - name: ben
       imap_host: imap.gmail.com
       username: you@gmail.com
       password: "abcd efgh ijkl mnop"
       stores: [walmart, costco, aldi]
   ```
   On the first run it backfills `email_lookback_days` (180) of history.
4. **Beacon:** `beacon_url` defaults to `http://bc015843-beacon:3000`, the internal hostname of your Beacon add-on. Settings → Add-ons → Beacon shows the hostname if it differs.
5. **Notifications:** `notify_services` lists the `notify.*` services for your phones.
6. **Costco (optional):** set `costco.enabled` and credentials. The first sign-in may ask for a verification code; you'll get a notification if it does.
7. **Grocy (optional):** not needed, because Beacon has its own meal planner. If you install Grocy later, enable `grocy` to mirror stock into it, and see the grocy-mcp section below.

## Claude Duet: both of you deciding together

Claude Duet has no inbound API, but it reads the connectors on your Claude account every few hours. Pantry Agent exposes an MCP connector. Add it to **both** Claude accounts and each Duet can:

1. see meal ideas waiting on its person (`list_meal_ideas` shows who has and hasn't voted),
2. message that person, and record the answer (`vote_on_meal_idea`),
3. check the pantry, the restock list and the Beacon plan, or ask for new ideas.

Pantry Agent holds the shared state. With `mcp.approval: all` (the default), a meal goes on Beacon once you both say yes, and is dropped if either of you declines. Use `any` for first-yes-wins.

Setup:
- Set `mcp.enabled: true`, `mcp.household: [Ben, Meg]`, and a long random `mcp.path_token` (`openssl rand -hex 24`).
- Make port 8100 reachable over **HTTPS from the internet**. claude.ai connects from Anthropic's servers, not your LAN. Use a Cloudflare Tunnel or your existing reverse proxy, and do not forward the port directly.
- In Claude: Settings → Connectors → Add custom connector → `https://<your-host>/<path_token>/mcp`. Do this on both accounts.

Security note: the secret path is the only access check in this version. Anyone with the URL can read your pantry and vote. Keep it private. Adding OAuth is on the to-do list.

The phone notifications ("Add to Beacon" / "Not this") still work too. They decide the meal directly and skip the voting.

## grocy-mcp

If you add Grocy, [grocy-mcp](https://github.com/attmous/grocy-mcp) is the best way to *talk* to it from Claude ("what can I make with what's expiring?"). Pantry Agent does the extraction and normalization that grocy-mcp intentionally leaves to the client, then mirrors stock into Grocy, so the two complement each other.

## Development

```bash
cd pantry_agent
pip install -e ".[dev]"
pytest
```

To run locally against a real HA instance, use `PANTRY_OPTIONS=./options.json PANTRY_DATA_DIR=./data HA_URL=http://homeassistant.local:8123 HA_TOKEN=<long-lived token> python -m pantry_agent`. The panel is at http://localhost:8099.

## Status

| Area | State |
|---|---|
| Inventory estimate, Beacon writes, voting, MCP tools, HTML→text | Unit and integration tests (20); MCP checked over real HTTP |
| ALDI email parsing | Checked against a real ALDI receipt email (handles Refund / Replaced sections) |
| Claude extraction prompts | Not yet run against the live API |
| Walmart email item lists | Unverified whether confirmation emails list every item; partial-email guard in place |
| costco.com scraper | Unverified against the live site; the endpoint and headers come from how the Orders page works and may need updating |
| Add-on image build on aarch64 | Not yet built |
