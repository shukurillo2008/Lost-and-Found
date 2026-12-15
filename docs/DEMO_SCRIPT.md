# Demo video script (7–8 minutes)

A scene-by-scene recording plan for the Campus Lost & Found project. The
interface is available in Uzbek, Russian and English; record in the language
you will use for the defense and switch once to prove the other catalogs work.

The recommended take uses the **live site** at <https://ttpulost.uz/> and the
real bot `@lost_and_found_ttpu_bot`: a public HTTPS address is more convincing
than `localhost`. A local Docker take with demo data is the fallback (see
section 0.2).

---

## 0. Before recording

### 0.1 Live take (recommended)

Do **not** run `seed_demo` on the server: it would add 30 fake users and 70
fake reports to the production database. On the live site, every report in the
video is one you create yourself in scenes 2–3.

Server commands below are run from your computer as
`ssh root@193.7.203.196 "cd /opt/lnf && <command>"`.

Checklist:

- [ ] `docker compose ps` on the server shows `lnf_web` healthy and `lnf_bot`,
      `lnf_worker`, `lnf_caddy` up.
- [ ] <https://ttpulost.uz/> opens with a valid certificate and the office
      login works with your staff account.
- [ ] <https://ttpulost.uz/found/> opens without logging in.
- [ ] The bot `@lost_and_found_ttpu_bot` responds to `/start`.
- [ ] Two Telegram accounts are available: one **owner** (lost item) and one
      **finder** (found item).
- [ ] At least one category and colour exist (the reference data is already
      seeded on the server).
- [ ] Browser zoom is 100–110%, notifications are muted, extra tabs are closed,
      and the office UI is in the language you will speak.
- [ ] The latest run on GitHub → **Actions** is green (scene 10).

Clean-up after the take: in the office panel, return or dispose the demo item
(or delete the demo rows in `/admin/`) so the public page does not keep
showing it.

### 0.2 Local take with demo data (fallback)

Use this when you want full charts and many rows without touching production.

```bash
# Fresh demo data (deletes the local volumes and all local data)
docker compose down -v
docker compose up -d --build
docker compose exec web python web/manage.py seed_demo
```

Then use <http://localhost:8000/> instead of `https://ttpulost.uz/` in every
scene. Stop the local `bot` and `worker` containers when you are done:
`docker compose stop bot worker`. Only one bot may poll a token, so while the
local bot runs, the server bot stops answering.

Reset between local takes: `docker compose exec web python web/manage.py seed_demo`
(idempotent; it never duplicates rows).

---

## 1. Opening — problem and architecture (0:00–0:35)

**Show:** the README architecture diagram, then <https://ttpulost.uz/>.

**Say:**

> This is a campus lost-and-found platform, live at ttpulost.uz. Students
> report lost or found items in a Telegram bot, the office receives physical
> items into storage, and a matching engine proposes pairs. It runs as four
> Docker services on one server: Django for the office, an aiogram bot, a
> background worker, and Caddy for automatic HTTPS. All services share one
> SQLite database through the Django ORM.

---

## 2. Bot — report a lost item (0:35–1:30)

**Show:** the owner's Telegram, `/start`.

1. Pick a language (e.g. Uzbek) and show the main menu.
2. Tap **"Yo'qotdim" / "I lost something"**.
3. Walk the wizard: category → colour → title → description → location →
   date. Use a distinctive title such as `qora himoya g'ilofli telefon`.
4. Submit and show the confirmation with the report id.

**Say:**

> The wizard validates each step, stores the report in the reporter's
> language, and fills the other two language streams. The report starts as
> `open`.

---

## 3. Bot — report a found item with consent (1:30–2:30)

**Show:** the finder's Telegram, `/start` → **"Topdim" / "I found
something"**.

1. Use the **same category and colour** as the lost report, a matching title
   and location, and a found date on or after the loss date.
2. Choose **"Ofisga topshirdim" / "Handed to the office"**.
3. Show the contact-consent question; choose **allow** so the later match
   notification can include the finder's `@username` and phone.
4. Submit.

**Say:**

> Custody is explicit: the finder either hands the item to the office or
> keeps it. Contact details are shared with a possible owner only when the
> finder consents.

---

## 4. Office — dashboard (2:30–3:00)

**Show:** <https://ttpulost.uz/>, log in.

- Point at the KPI cards: items in storage, open lost reports, pending
  matches, returns this month.
- Show the charts (on the live site they are small; the local take shows full
  charts).
- Switch the language once (UZ → RU → EN) and point out that every label
  changes.

**Say:**

> The dashboard is the office's daily overview. The numbers come from the same
> querysets as the lists and the digest, so they never disagree. The login
> form locks an address for 15 minutes after repeated wrong passwords.

---

## 5. Office — receive the found item (3:00–4:00)

**Show:** **Receive item** (`/storage/receive/`).

1. In the **found report** selector, pick the report from scene 3.
2. Show the prefill: title, description, category and colour are filled from
   the report; the report details card shows the finder and consent.
3. Type a shelf code. Show the inline shelf check accepting `A1-01` and
   rejecting a malformed or occupied code.
4. Upload a photo (or tick **"Use the report photo"**).
5. Save. The page redirects to the new item detail.

**Say:**

> Receiving creates the physical item, computes the retention deadline from
> the category policy, writes the first status-log row, and marks the linked
> found report `registered` — all in one transaction. The database itself
> refuses a second item on an occupied shelf. Uploaded photos are checked to be
> real images.

---

## 6. Bonus — QR label and the public page (4:00–4:45)

**Show:** on the item detail, **Print QR label**.

1. Show the label: QR code, shelf code, title, category, dates.
2. Scan the QR code with your phone: it opens this item's page in the office
   panel (behind the staff login).
3. Optional: on the inventory page, **QR labels for this page** prints every
   in-storage item at once; **Print / save as PDF** produces the PDF.

**Show:** <https://ttpulost.uz/found/> in a private window (not logged in).

1. The item from scene 5 is listed with title, category, colour and date.
2. Search for a word from its title; switch the language once.
3. Point at the bot button.

**Say:**

> Staff print a QR sticker for every shelf item; scanning it opens the record.
> Anyone on campus can browse what the office is holding without logging in.
> The public page deliberately hides photos, descriptions, shelf codes and all
> personal data, so it cannot be used to identify an owner or to claim
> someone else's item — the owner goes through the bot and the office checks.

---

## 7. Worker — matching and notification (4:45–5:30)

**Show:** the **Match review** page (`/reports/matches/`).

- The worker runs every 10 minutes. To avoid waiting, run one cycle:

  ```bash
  ssh root@193.7.203.196 "cd /opt/lnf && docker compose exec -T worker python -c 'import worker.main as w; print(w.run_matching_cycle())'"
  ```

  (Local take: `docker compose exec worker python -c "import worker.main as w; print(w.run_matching_cycle())"`.)

- Refresh the page and point at the score breakdown (colour, time,
  building/area, shared words).
- Confirm the suggestion.

**Show:** the owner's Telegram — the match notification with the finder's
`@username` and phone (because consent was given).

**Say:**

> The worker only suggests pairs scoring above the threshold; a human always
> confirms. The same scoring function is used by the worker, the office and
> the bot, so one weight change re-scores everything consistently.

---

## 8. Office — handover (5:30–6:15)

**Show:** the item detail → **Return**.

1. Point at the status history and the match block.
2. Open the handover form: the receiver is prefilled from the confirmed lost
   claim (never from the finder).
3. Enter the receiver's name and the last four digits of their ID; add a note.
4. Submit.

**Show:** the item becomes `returned`, the status log has a new row, and the
linked found/lost reports are closed. The owner receives the handover
notification. Refresh `/found/`: the item is gone from the public list.

**Say:**

> A return always records who took the item. The ID digits live only in the
> confidential handover record; they never appear in the item or the audit
> log.

---

## 9. Office — found reports, users, reference data, CSV (6:15–7:05)

Keep each stop short (about 10 seconds).

- **Reports → Found reports** (`/reports/found/`): the custody and consent
  columns, and **"Mark as handed to office"** for a report the finder kept.
- **Users** (`/users/`): search by `@username` or phone; the profile fields and
  report counts.
- **Catalog → Categories** (`/catalog/categories/`): add a category (e.g.
  `Sinov kategoriyasi`, retention 45 days) and show it in the receive dropdown.
- **Storage inventory → Export CSV**: open the file and point at the localized
  headers and local dates.

Optional, if time allows — the daily digest preview:

```bash
ssh root@193.7.203.196 "cd /opt/lnf && docker compose exec -T web python -c 'from bot_app.digest import build_digest; t, c = build_digest(); print(t)'"
```

> The digest goes to the office group once per local day at 09:00
> Asia/Tashkent, is idempotent per date and stays under Telegram's
> 4096-character limit.

---

## 10. Quality and close (7:05–7:45)

**Show:** the repository on GitHub → **Actions** → the latest green **tests**
run, and open its log at the test summary.

**Say:**

> 147 automated tests cover scoring, state transitions, privacy, expiry, the
> digest, the CSV export, the office pages and the bonus features. GitHub
> Actions runs them, plus a missing-migration check, on every push. The server
> takes a verified database and media backup every night.

Fallback if the Actions page is slow: run the suite locally (see the README
**Tests** section) and show `OK`.

**Close:** one sentence on what you would build next — for example
PostgreSQL and a task queue for scale, or rate limiting in the bot.

---

## Recording tips

- Record at 1080p, 30 fps; use a large cursor and keep the pointer still while
  speaking.
- Cut dead time between wizard steps; keep each scene under 90 seconds.
- Open the public page in a private/incognito window so it is obvious that no
  login is involved.
- If a bot notification does not arrive during the take, show
  `docker compose logs --tail 20 bot` on the server and continue — do not
  restart the demo.
- Keep a terminal with the matching-cycle command already typed so scene 7
  never waits.
