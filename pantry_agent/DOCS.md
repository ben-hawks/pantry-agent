# Pantry Agent

A Home Assistant add-on that does four things:

- pulls your grocery history from **Walmart, Costco and ALDI**: order emails, costco.com warehouse receipts, and scanned paper receipts
- estimates what's still in the house and when it'll spoil or run out
- suggests meals that use what you have and puts the ones you accept on the **Beacon** meal plan
- learns what you like and what you regularly buy over time

```
 Gmail (IMAP) ─┐                         ┌─> Beacon meal plan + recipes (/beacon-data API)
 Costco API ───┼─> Claude: extract ──> SQLite ──> inventory ──> Claude: meal ideas ─┤
 receipt scans ┘   + normalize        history    estimate                          ├─> HA notifications (Add / Skip / No)  
                   + shelf life       votes,     (spoilage +                       ├─> HA sensors: use soon / restock
                                      feedback   consumption)                      ├─> MCP connector ─> each person's Claude / Claude Duet
                                                                                   └─> Grocy stock (optional mirror)
```

## How it works

| Piece | What it does |
|---|---|
| `sources/imap_mail.py` | Searches each mailbox with Gmail search syntax for Walmart, Costco.com and ALDI (Instacart) order emails. The last email for an order wins, so substitutions and refunds are reflected, unless it lists far fewer items (for example a "+40 items" teaser). |
| `sources/email_html.py` | Converts ~140 KB of retailer HTML to ~5 KB of text. Image alt text is kept (Walmart shows items as images), and the order JSON Costco embeds in a comment is kept too. |
| `sources/costco_api.py` | Costco warehouse receipts from Costco's order API, using a sign-in token from your own browser. In-warehouse trips never send email, so this is the only automatic way to get them. Approach adapted from [costco-mcp](https://github.com/thehesiod/costco-mcp) (MIT). |
| `sources/receipt_scan.py` | Photos and PDFs uploaded in the Pantry panel or dropped into `/share/pantry_agent/receipts`, read with Claude vision. |
| `llm.py` | Every Claude call: structured outputs, adaptive thinking, and server-side refusal fallback. Products are normalized once per store and raw name, then cached. |
| `inventory.py` | Each purchase runs out at whichever comes first: spoilage (shelf life) or consumption (median gap between repeat purchases ÷ quantity). Household corrections ("used up", "still have") override the estimate. Items that expired more than `drop_expired_after_days` (default 30) ago are hidden; their purchase history is kept for learning, and buying the item again brings it back. |
| `preferences.py` | Accepted, rejected and rated meals plus most-bought foods are fed into meal planning. |
| `integrations/beacon.py` | Writes meals and recipes with the same merge rules as Beacon's own `beacon_set_meal_plan`. Only open slots are filled. |
| `mcp_server.py` | Remote MCP connector with per-person voting, so two Claude Duets can coordinate (see below). |
| `web.py`, `ui.py` | The Pantry sidebar panel (HA ingress): **Meals** (two-week view, this week and next, Monday to Sunday, where you drag meals to another day — press and hold on a phone; planned meals move in Beacon too, swapping days if that slot is taken — plus meal idea cards), **Pantry** (grouped by fridge/freezer/pantry/spice rack/counter with freshness bars, filters, search and a quantity stepper; **+ Add item** for things that didn't come on a receipt, and an **Edit** page per item to fix its name, storage, shelf life or category, merge duplicates by renaming, or undo a hand-added purchase), **History** (did-you-make-it, star ratings, receipts) and **Settings** (receipts, email, Costco, Claude, behaviour), plus a printable recipe page with cook mode. Warm kitchen theme with dark mode; phone-first. |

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
4. **Beacon:** `beacon_url` defaults to `http://bc015843-beacon:3000`, the internal hostname of your Beacon add-on. Settings → Add-ons → Beacon shows the hostname if it differs. Beacon 1.54 and later also needs an access token: in Beacon open **Settings → Devices → Create access token**, copy it (Beacon shows it only once), paste it into `beacon_token`, and restart Pantry Agent. If it's missing or revoked, the panel and your Claude's `alerts` say so.
5. **Notifications:** `notify_services` lists the `notify.*` services for your phones.
6. **Costco (optional):** set `costco.enabled`, then connect it from the Pantry panel's **Costco** section.
   Costco's sign-in page blocks automated logins, so you sign in on costco.com in your own browser and hand the add-on the long-lived sign-in (refresh) token:
   1. Drag **Pantry: copy Costco token** from the Pantry panel to your bookmarks bar.
   2. Sign in at costco.com (tick *Keep me signed in*), then click the bookmark. It copies the token to your clipboard; nothing leaves your browser.
   3. Paste it into the Costco box in the Pantry panel and press **Save**. An import starts right away.

   The add-on swaps that token for short-lived sign-in tokens at Costco's sign-in service, saves the replacement token Costco issues each time, and reads receipts from the same order API the Orders page uses: receipts listed in roughly 3-month windows, then each new in-warehouse trip's lines (the "View receipt" call). Requests use Chrome's TLS fingerprint (`curl_cffi`), because Costco's edge drops connections that don't look like a browser. If the token ever expires (Costco allows about 90 days without use), you get a notification and repeat steps 2–3.

   The token can read your Costco account's order history. It's stored only in the add-on's private database (`/data`), never in the add-on options or logs. This uses Costco's undocumented internal API, which may change or be blocked, and its use may conflict with Costco's terms; costco-mcp's README discusses the same trade-off.
7. **Grocy (optional):** not needed, because Beacon has its own meal planner. If you install Grocy later, enable `grocy` to mirror stock into it, and see the grocy-mcp section below.

## Meal ideas and recipes

Every meal idea comes with a full recipe: ingredients with amounts for the stated servings, and numbered steps.

- **Pantry panel:** idea cards show the description, time, servings and anything to buy. **Recipe** opens a printable recipe page; planned meals in **How were these?** link to theirs too.
- **Beacon:** the meal's ingredient list is saved as a Beacon recipe, so Beacon's "add ingredients to grocery list" works. The steps go in the meal's **Notes**, after the description, because Beacon recipes have no field for steps.
- **Claude:** the connector's `get_recipe` tool returns the recipe, so you can ask your Claude "what's the recipe for tonight?"

Ideas saved before 0.5.0 have no steps. Their recipe page has a **Write the recipe** button; accepting one also writes it first, and refreshes Beacon's notes if the meal is already planned.

## Cookbook: your own recipes

**📖 Cookbook** (on the Meals tab) holds the household's own recipes. To save one:
- **+ Add recipe:** ingredients and steps one per line; pasted bullets and numbers are fine.
- **📖 Save to cookbook** on any meal idea's recipe page.
- **Ask your Claude:** "save this recipe" (`save_recipe`).

Saved recipes also go into Beacon's recipe box.

**Plan it** puts a recipe on a day:
- It goes on the Beacon plan right away.
- Claude compares the ingredients with the pantry, so what's missing goes on the Shop list, and the amounts it uses (e.g. 1 of your 3 lb of beef) come off when you confirm it was made.
- A day that already has that meal is left alone.

**Changed your mind?** In the panel, **Change…** on a meal idea, or on a planned meal's recipe page, opens that day's meal:
- **Swap it** for a cookbook recipe, or **Ask** Claude for something else ("something vegetarian").
- **Move it** to another day.
- **Skip this day:** off the plan, and it can still be suggested another time.
- **Not for us** (ideas only): don't suggest it again.

Meal idea cards also have one-tap **Skip** (neutral) and **Not for us** (a dislike) buttons. Meals added directly in Beacon open the same page from the week strip. Or tell your Claude. `replace_planned_meal` swaps a planned meal for a cookbook recipe ("make Thursday the lasagna instead") or for something new from your request ("something vegetarian on Friday"); the old meal's Shop list items come off and the new one's go on. `remove_planned_meal` and `move_planned_meal` do what they say. Replaced meals don't count as dislikes.

When Claude suggests meals it sees your cookbook, and when it picks one of your recipes it uses your version rather than writing a new one. Your Claude has `find_recipes`, `get_cookbook_recipe`, `plan_recipe` and `save_meal_to_cookbook` too.

## After a meal: did you make it?

Each meal idea lists the pantry items it **uses up entirely** (the pack of ground beef, the 8 oz of mushrooms), and **how much it uses** of things you have a counted amount of: 2 of your "4 lb" of chicken, 3 of 12 eggs. Claude sees those amounts, in each item's unit, when it plans, along with what's already **set aside** for meals on the plan and ideas waiting for an answer ("3 lb on hand; 2 lb set aside for Taco night (Fri); 1 lb free"), so it doesn't count on the same food twice. The meal cards and recipe page show them too: each pantry item with "· all" or "· 1.5 lb". Staples it only dips into (rice, spices, a splash of milk) are left alone. The morning after a planned meal (`meal_followup_at`, default 09:07) you get a notification:

- **Made it:** used-up items come off the pantry list, dated the day of the meal, so groceries bought since are unaffected, and the partial amounts come off what's on hand (4 lb of chicken becomes 2 lb). Then "How was it?" (**Loved it / It was OK / Not again**) feeds the household's preferences.
- **Didn't make it:** nothing changes; the ingredients stay available for future ideas.
- **No answer:** after `assume_meal_made_after_hours` (default 24) it's assumed made. Set 0 to change the pantry only on an explicit answer.

**Made it / Didn't** buttons show wherever a meal is due:
- a **Did you make these?** card on the Meals tab (today's meals from 5 pm);
- the meal's recipe page;
- the History tab, which lists tonight's meals too.

You can change an answer any time, including one Pantry Agent assumed, and the pantry follows: switching to "Didn't" puts back what the meal had taken off. **Undo** sets a meal back to unanswered.

**Fixing history.** On the History tab, tap a receipt's date to open it. You can change its store or date, point any line at the right pantry item (or type a new one) and fix quantities, remove a line, or delete the receipt. A corrected line is remembered for that store, so future receipts map right. Each item's page lists its corrections ("marked used up", "set to 2 left") with **Undo**, and links each purchase to its receipt.

You can also answer through Claude: the connector's `meals_to_confirm` and `report_meal` tools let your Duet ask about it in chat.

To add something that didn't come on a receipt (farm stand eggs, garden tomatoes, a gift), use **+ Add item** on the Pantry tab, or tell your Claude: the connector's `add_pantry_item` tool does the same. Leave storage and shelf life blank and they're filled in the way receipt items are.

Your Claude can also look up and fix pantry details in chat. `get_pantry` shows where each item is kept, how many are on hand and when it'll be gone (search by name). `edit_pantry_item` changes where it's kept, how long it lasts, its category or name, so "we keep the bread in the freezer" sticks for future loaves too.

**Units and quantities.** Each item can have an optional **unit** (Edit page, "+ Add item", or your Claude). When you add something and leave the unit blank, Claude suggests one ("lb" for ground beef, "breasts" for chicken breasts); new items from receipts get one only when it matches how the receipt counts them ("lb" for weighed items). Its quantity then counts in that unit, e.g. "4 lb" of chicken breasts instead of 4 packs, on the pantry list, the Shop list and the Claude in Chrome prompt. For an item counted in pounds, weighed receipt lines count their weight. On an item's Edit page you can type how many are left, or use − / +.

## Scanning receipts

**🧾 Receipt** (Pantry tab, or Settings → Receipts) opens the receipt scanner. First choose **One receipt** (one photo, or a long receipt in parts) or **Several receipts** (each photo or file is its own receipt); the page labels photos as "Part 1, 2…" or "Receipt 1, 2…" to match.
- **From:** pick the store (ALDI, Walmart, Costco, elsewhere), or let Claude work it out.
- **📸 Capture** takes a photo from the live camera. For a long receipt, capture it in sections, top to bottom, with a little overlap. The sections are sent together and read as **one** receipt, so nothing needs stitching.
- **Take a photo** and **Choose files** (several at once, photos or PDFs) work too. With more than one, choose "one long receipt" or "separate receipts".
- Big photos are shrunk and straightened before reading. Results show under **Recent**: how many items went into the pantry, or why a receipt couldn't be read.

**Read wrong?** Each result under **Recent** has **Fix it** (correct lines, store or date) and **Delete & rescan**. Deleting a receipt, from there or from History, takes its items out of the pantry and puts anything it checked off back on the Shop list. A deleted emailed or Costco receipt isn't re-imported later.

**The Shop list checks itself off:** when any receipt comes in (scanned, emailed or from Costco), or you add or scan something by hand, matching Shop list items are marked bought and taken off the list. Receipts dated before an item went on the list don't count, so an old emailed receipt can't clear this week's list.

## Barcode scanning

Tap **📷 Scan** on the Pantry or Shop tab, then choose a mode:
- **Add to pantry** records it like a hand-added item.
- **Used up** takes one off if you have several, otherwise marks the item used up.
- **Shop list** puts it on this week's cart, or bumps the quantity if it's already there.

**How codes are read:**
- **Live viewfinder** reads codes continuously. Android Chrome uses the phone's built-in detector; elsewhere (iPhone included) frames go to the add-on and are decoded there (zxing-cpp).
- **Camera blocked:** if Home Assistant's frame doesn't allow the camera, use **Take a photo instead** or **Open full screen**.
- **By hand:** type the number in the box, or use a USB/Bluetooth scanner, which types into it.

**Lookups and learning:**
- Codes are looked up in [Open Food Facts](https://world.openfoodfacts.org) (only the barcode is sent) and cached.
- Store-brand items it doesn't know just need a name once.
- After the first add or "used up", each barcode is remembered as that pantry item.

## Weekly groceries: ALDI pickup first, then Walmart

The **Shop** tab builds this week's list from:
- regular buys that are probably out or running out;
- what planned meals in the next week still need;
- anything you, Megan or your Claudes add.

Each item shows the name from your last receipt, e.g. "Friendly Farms 2% Milk", so searches find the product you usually buy.

**Costco list.** Things you usually buy at Costco (bulk and household items) go on a **Costco** list on the Shop tab for your next in-store trip, with **Got it** / **Not there** buttons. It stays out of the online carts.
- **Move** on any item sends it to another store's list, and that item goes there from then on.
- Your Claude can read the list with `get_costco_list` ("what do we need from Costco?") and add to it.

**Deals.** Set `shopping.postal_code` (your ZIP) and Pantry Agent reads the ALDI, Walmart and Costco weekly ads for your area. It checks every few hours and reads the ads again only when new ones come out (ALDI's start Wednesdays).
- Claude picks what's worth it for you: your regular buys (with "you usually pay $X" from your receipts), things planned meals need, and a few new things you'd likely enjoy.
- Picks wait under **💰 Deals this week** with **Add** / **No thanks**. A deal on something already on your list moves that item to the store with the sale.
- **Plan next week** builds meals and grocery suggestions around what's on sale.
- **💰 Check deals** re-reads the ads now. Your Claude can ask with `get_deals` ("is chicken on sale anywhere?").
- The ads come from Flipp, the flyer service these stores publish through. It has no official API, so if it changes, deals stop and everything else carries on. Walmart's everyday prices aren't checked, only its weekly flyer.

**One-off wishes.** Above the Plan next week and Suggest meals buttons there's a box for this run only: "no fish", "quick weeknight meals", "use up the chicken". It's not saved; for lasting preferences use `household_notes`. Your Claude can pass the same with `instructions`.

**Planning next week.** **🗓️ Plan next week** (Meals or Shop tab, or ask your Claude) has Claude suggest meals for next Monday to Sunday (every open slot, or pick 3, 4 or 5 meals spread across the week), and a few extra groceries (staples, breakfast basics, regular buys).
- Claude knows what's already on the Shop list and counts it as coming, so a meal's "need to buy" is only what you'd still add (the card notes anything already listed). Accepting a meal puts those on the Shop list straight away.
- Suggested groceries wait in **Suggested for next week** on the Shop tab until you tap **Add** (or **Add all**) or **No thanks**.
- Nothing reaches the cart prompt until it's accepted.

**Filling the carts.** Tap **Copy prompt for Claude in Chrome** and paste it into Claude in Chrome's side panel (or **Open in the Claude app**, which starts a desktop app chat with the prompt filled in).
1. It adds the ALDI items as a pickup order on ALDI's own site.
2. Then it adds the Walmart items, plus anything ALDI didn't have.
3. It stops before checkout so you can review and pay yourself.
4. If it has the Pantry Agent connector, it reports back with `report_cart_items`. Otherwise mark items on the Shop tab with **In cart**, **Not at ALDI** or **Skip**.

Items ALDI doesn't carry move to the Walmart list, and next week they go straight there.

**Reminder.** Once a week (`shopping.reminder_day`, default Saturday, at `shopping.reminder_at`), the list is refreshed and you get a phone notification. Your Duet also mentions it when it checks `alerts`, until everything is in a cart. Duet can't drive your browser, so it hands you the prompt.

When the orders are placed, tap **Done shopping** (or tell your Claude). The connector tools are `get_cart_list`, `report_cart_items`, `add_to_shopping_list`, `done_shopping`, `plan_next_week`, `answer_grocery_suggestions`, `get_costco_list`, `move_list_item` and `get_deals`. `get_meal_plan` shows the planned meals with ingredients and notes (for meals added in Beacon too), and `get_recipe` gives the full steps.

## Claude Duet: both of you deciding together

Claude Duet has no inbound API, but it reads the connectors on your Claude account every few hours. Pantry Agent exposes an MCP connector. Each of you adds it to your **own** Claude account and signs in with your **own Home Assistant login**, and then your Duet can:

1. see meal ideas still waiting on you (`list_meal_ideas` shows who has voted),
2. message you and record your answer (`vote_on_meal_idea`, which always counts for whoever is signed in),
3. check the pantry, the restock list and the Beacon plan, or ask for new ideas.

With `mcp.approval: all` (the default), a meal goes on Beacon once you both say yes, and is dropped if either of you declines. Use `any` for first-yes-wins.

### Letting Claude handle it instead of phone notifications

Set `ha_notifications` to choose what Pantry Agent sends to your phones through Home Assistant:

| Value | Sends |
|---|---|
| `all` (default) | Meal ideas, "did you make it?", ratings, and alerts |
| `alerts_only` | Only problems that need someone to act (today: Costco sign-in expired). Meal ideas, follow-ups and ratings are left to each person's Claude |
| `off` | Nothing |

Meals work the same either way: ideas still wait for votes, and an unanswered meal is still assumed made after `assume_meal_made_after_hours`. That gives your Claude a window to ask in chat. The connector's `alerts` tool lists the same problems an alert would, so with notifications `off` your Duet can still pass them on.

### How it's reached: your existing HA address

No Traefik or port-forwarding changes are needed. The **Pantry Agent Gateway** integration (in `custom_components/`) adds these routes to Home Assistant's own web server and forwards them to the add-on over the internal network:

| Public URL | Purpose |
|---|---|
| `https://ha.archer.industries/api/pantry_agent/mcp` | the connector URL you give Claude |
| `/api/pantry_agent/{authorize,token,register,revoke,ha/callback}` | OAuth sign-in |
| `/.well-known/oauth-protected-resource/api/pantry_agent/mcp` and `/.well-known/oauth-authorization-server/api/pantry_agent` | OAuth discovery |

These routes skip Home Assistant's own authentication on purpose. The add-on checks an OAuth token on every connector request. HA's own API, and HA's own OAuth metadata at `/.well-known/oauth-authorization-server`, are unaffected. The gateway strips HA cookies before forwarding, so HA session data never reaches the add-on.

### Sign-in flow

1. Claude discovers the add-on's OAuth endpoints and registers itself. Registration only accepts redirect URIs on `claude.ai` and `claude.com` (`mcp.allowed_redirect_hosts`), so nobody can register a look-alike client that phishes your login.
2. Your browser is sent to Home Assistant's normal login page. HA will say that `https://ha.archer.industries/api/pantry_agent/` is requesting access; that's the add-on.
3. The add-on uses HA's one-time code to ask who you are, then **revokes that HA token immediately**. It never stores an HA token, because one could control the whole house.
4. Your HA user is matched to a household name. Only people listed in `mcp.household` can connect.
5. Claude receives a pantry-only token. Access tokens last 1 hour; refresh tokens last 30 days and rotate on every use. Tokens are stored only as SHA-256 hashes.

You can see and disconnect connected apps in the Pantry panel under **Connected Claude apps**.

### Setup

1. **Install the gateway into Home Assistant.** HACS can't install from a private repo, so copy `custom_components/pantry_agent_gateway/` into your HA `/config/custom_components/` (via the File editor, Samba, or SSH add-on). Then add this to `configuration.yaml`:
   ```yaml
   pantry_agent_gateway:
     addon_url: http://5ed1058b-pantry-agent:8100
   ```
   The hostname is the add-on's internal hostname, shown on its Info page. Restart Home Assistant.
2. **Configure the add-on's `mcp` options:**
   ```yaml
   mcp:
     enabled: true
     public_url: https://ha.archer.industries/api/pantry_agent
     ha_public_url: https://ha.archer.industries
     household:
       - Ben              # matched to your HA display name ("Ben Hawks" matches "Ben")
       - Meg              # or "Meg:<HA display name or user id>" if it differs
     approval: all
   ```
   Restart the add-on.
3. **Add the connector in Claude.** Go to Settings → Connectors → Add custom connector, use `https://ha.archer.industries/api/pantry_agent/mcp`, and sign in with your HA account. Meg does the same on her account with her HA login.
4. Ask Claude "who am I signed in to Pantry Agent as?" It should answer with your household name (the `whoami` tool).

The phone notifications ("Add to Beacon" / "Skip" / "Not for us") still work too. They decide the meal directly and skip the voting. "Skip" is neutral: the meal can be suggested again another time. "Not for us" counts as a dislike. Your Claude has the same choice: `skip_meal_idea` for "not this time", or a "no" vote for "we don't want it".

## grocy-mcp

If you add Grocy, [grocy-mcp](https://github.com/attmous/grocy-mcp) is the best way to *talk* to it from Claude ("what can I make with what's expiring?"). Pantry Agent does the extraction and normalization that grocy-mcp intentionally leaves to the client, then mirrors stock into Grocy, so the two complement each other.

## Development

```bash
cd pantry_agent
pip install -e ".[dev]"
pytest
```

The gateway's Home Assistant tests need HA's test harness and run from the repo root:

```bash
pip install pytest-homeassistant-custom-component "mcp>=2.3,<3" websockets
pytest tests_ha -o asyncio_mode=auto
```

To run locally against a real HA instance, use `PANTRY_OPTIONS=./options.json PANTRY_DATA_DIR=./data HA_URL=http://homeassistant.local:8123 HA_TOKEN=<long-lived token> python -m pantry_agent`. The panel is at http://localhost:8099.

## Status

| Area | State |
|---|---|
| Inventory estimate, Beacon writes, voting, MCP tools, HTML→text | Unit and integration tests; MCP checked over real HTTP |
| Connector OAuth (registration, HA sign-in, tokens, refresh rotation, revoke, two-person voting) | End-to-end over real HTTP, through the gateway, with a fake HA login |
| Gateway integration and HA login hand-off | Loaded into a real Home Assistant 2026.2: routing, token pass-through, no clash with HA's own OAuth metadata, `auth/current_user` and token revocation |
| ALDI email parsing | Checked against a real ALDI receipt email (handles Refund / Replaced sections) |
| Claude extraction prompts | Running in production on Walmart order emails |
| Walmart email item lists | Unverified whether confirmation emails list every item; partial-email guard in place |
| Costco import | Built from a recorded real session and costco-mcp's working client; tested against a local fake of Costco's token endpoint and order API (token rotation, expiry, 401 recovery, list-then-detail receipts, 3-month windows), and the bookmarklet in real Chromium; not yet confirmed against costco.com |
| Add-on image build on aarch64 | Builds and runs on a Home Assistant Yellow; 0.3.0 drops Chromium, so the image is much smaller |
