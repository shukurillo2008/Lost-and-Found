# Demo video script (8–9 minutes)

A scene-by-scene recording plan for the Campus Lost & Found project. The
interface is available in Uzbek, Russian and English; record in the language
you will use for the defense and switch once to prove the other catalogs work.

The course brief (§7.2) fixes what the video must contain, and §4.6 says
**"The demo video must use this data"** — the `seed_demo` data. So the main
take runs **locally from a clean state with seed data**; the public deployment
gets its own short scene at the end.

| Brief requirement (§7.2) | Scene |
| --- | --- |
| `docker compose up` from a clean state | 1 |
| a student reporting a lost item in the bot | 3 |
| another user reporting a found item, then the office registering it with a shelf code | 4, 5 |
| the automatic match suggestion arriving in the student's bot, confirmed by the office | 6 |
| the handover form and the lost report closing | 7 |
| the dashboard with charts and the storage list with an expiring item | 2 |

---

## 0. Before recording

**One bot per token.** Telegram lets only one process poll a bot token. While
you record locally, stop the server's bot so the local one receives the
updates, and start it again afterwards:

```bash
ssh root@193.7.203.196 "cd /opt/lnf && docker compose stop bot"     # before
ssh root@193.7.203.196 "cd /opt/lnf && docker compose start bot"    # after
```

(Alternatively put a separate test bot's token in the local `.env`, as the
brief recommends for development, and show that bot in the video.)

Checklist:

- [ ] Local `.env` has `BOT_TOKEN`, `OFFICE_GROUP_ID`, `SEED_ADMIN_USERNAME`
      and `SEED_ADMIN_PASSWORD` set.
- [ ] Two Telegram accounts are ready: the **owner** (lost item) and the
      **finder** (found item).
- [ ] Browser zoom 100–110%, notifications muted, extra tabs closed, office UI
      in the language you will speak.
- [ ] A second terminal is open in the project folder for the worker command
      in scene 6.
- [ ] Optional: a dry run of the whole script once, then reset (below).

Reset before the real take (deletes the local volumes and all local data):

```bash
docker compose down -v
```

---

## 1. Clean start — `docker compose up` (0:00–1:00)

**Show:** the terminal in the project folder. Run, on camera:

```bash
docker compose up -d --build
docker compose ps
docker compose exec web python web/manage.py seed_demo
```

Point at `docker compose ps`: `lnf_web` is **healthy**, `lnf_bot` and
`lnf_worker` are up. Then point at the `seed_demo` summary line (3 buildings
/ 20 areas, 9 categories, 12 colours, 30 users, 40 lost and 30 found reports,
25 stored items, handovers).

**Say:**

> This is a campus lost-and-found platform. Students use a Telegram bot; the
> office uses a Django web app. `docker compose up` starts three services from
> a clean clone — web, bot and worker — which all share one SQLite database on
> a Docker volume through the Django ORM. `seed_demo` loads two months of
> realistic data.

---

## 2. Office — dashboard and expiring items (1:00–2:00)

**Show:** <http://localhost:8000/>, log in with the seed admin.

- Point at the KPI cards: items in storage, **expiring within 7 days**, open
  lost reports, pending matches, returns this month.
- Show the Chart.js charts: items by category, top locations.
- Open **Storage**, tick **"Expiring within 7 days"**: the list shows the items
  close to their retention deadline. Open one and point at the retention date
  and the status history.
- Switch the language once (UZ → RU → EN) and back.

**Say:**

> Each category has its own retention period, so every item gets a deadline
> when it is received. Items within seven days of it are flagged here and in
> the daily digest. Only staff change an item's status; the worker never
> disposes of anything by itself.

---

## 3. Bot — a student reports a lost item (2:00–3:00)

**Show:** the owner's Telegram, `/start`.

1. Pick a language (e.g. Uzbek) and show the main menu.
2. Tap **"Yo'qotdim" / "I lost something"**.
3. Walk the wizard: category → title → description → colour → location
   (building, then area) → date → optional photo → summary → **Submit**. Use a
   distinctive title such as `qora himoya g'ilofli telefon`.
4. Show the confirmation with the report id.

**Say:**

> The wizard is an aiogram FSM; every step is validated, and all bot texts
> live in one strings file. The report starts as `open`.

---

## 4. Bot — another user reports a found item (3:00–3:50)

**Show:** the finder's Telegram, `/start` → **"Topdim" / "I found something"**.

1. Use the **same category and colour** as the lost report, a similar title,
   the same building and a date on or after the loss date.
2. Choose **"Ofisga topshirdim" / "Handed to the office"**.
3. Answer the contact-consent question with **allow**.
4. Submit.

**Say:**

> Custody is explicit: the finder hands the item to the office or keeps it.
> Their contact is shared with the owner only with this consent.

---

## 5. Office — register the item with a shelf code (3:50–4:50)

**Show:** **Receive item** (`/storage/receive/`).

1. In the **found report** selector, pick the report from scene 4: title,
   description, category and colour are prefilled.
2. Point at the suggested next free shelf code; type a taken or malformed code
   once to show it is rejected, then use a free one (e.g. `C1-01`).
3. Upload a photo or tick **"Use the report photo"**. Save.
4. **Show the finder's Telegram:** the "item received by the office" message.

**Say:**

> Receiving creates the StoredItem — the physical object — separately from the
> FoundReport, which is only the finder's claim. It computes the retention
> date, writes the first status-log row and moves the found report to
> `registered`, all in one transaction; then the finder is notified.

---

## 6. Worker — automatic match, confirmed by the office (4:50–6:00)

The worker runs every 10 minutes. To avoid waiting, run one cycle in the
second terminal:

```bash
docker compose exec worker python -c "import worker.main as w; print(w.run_matching_cycle())"
```

1. Point at the printed counters (`suggestions: 1`, `notified: 1`).
2. **Show the owner's Telegram:** "An item similar to your lost … was handed
   to the office" with **Yes, that's mine / No** buttons.
3. In the office, open **Lost reports** → the report → the suggestion with its
   **score breakdown** (colour +3, time +2, building +2, shared words).
4. **Confirm** it. Show the owner's confirmation message with the finder's
   contact (consent was given).

**Say:**

> `match_score` lives in its own module with all weights as constants: same
> category is required, colour +3, time window +2, building +2 and area +1,
> shared words up to +4. Pairs scoring 5 or more become suggestions. A unique
> constraint on lost report plus item means the worker can never create the
> same suggestion twice, even if it restarts mid-run.

---

## 7. Office — handover closes the item and the report (6:00–7:00)

**Show:** the item detail → **Return**.

1. The receiver is prefilled from the confirmed lost report (never from the
   finder).
2. Enter the receiver's name and the **last four digits** of their ID; add a
   note. Save.
3. The item is `returned`, the status history has a new row; open the lost
   report — it is `returned` too.
4. **Show the owner's Telegram:** the "your item was returned" message.

**Say:**

> One item has at most one handover. Only the last four ID digits are stored,
> and only on the handover record.

---

## 8. Bonus features and the public deployment (7:00–8:15)

**Show:** on any shelf item, **Print QR label** → **Download PDF**. Scan the
QR code with your phone: it opens the item page (after the staff login).

**Show:** <https://ttpulost.uz/> — the same system deployed on a VPS with
HTTPS — and <https://ttpulost.uz/found/> in a private window: the public,
login-free list of found items with search. Point at what is **not** shown
(photos, descriptions, shelf codes, people).

**Show:** GitHub → **Actions**: the green **tests** run (154 tests and a
missing-migration check on every push).

**Say:**

> Bonus features: printable QR labels as PDF, a public found-items page that
> hides everything that could identify an owner, and CI. The live site runs
> the same Compose stack behind Caddy, which manages the certificate, with a
> nightly verified backup.

---

## 9. Close (8:15–8:30)

> Lost and found reports from the bot, physical items in the office, an
> explainable matching engine, and a full audit trail — thank you.

After recording, start the server bot again (section 0).

---

## Recording tips

- Record at 1080p, 30 fps; use a large cursor and keep the pointer still while
  speaking.
- Cut dead time between wizard steps and during the Docker build; keep each
  scene under 90 seconds. Total length must stay within 6–10 minutes.
- Keep the worker command already typed in the second terminal.
- If a bot message is slow, show `docker compose logs --tail 20 bot` and
  continue — do not restart the demo.
