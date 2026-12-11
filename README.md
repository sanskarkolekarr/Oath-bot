# Year-Arc Accountability Discord Bot

A year-round group chat habit-and-rank accountability Discord bot built with **`discord.py` v2+**, **Appwrite (`TablesDB` & `Storage`)**, and **`Pillow` (`PIL`)**.

---

## Features

- **Daily Non-Negotiables (Minimum 5):**
  - `/add-task`, `/remove-task`, `/my-tasks`
  - Strictly enforces a minimum of 5 tasks before `/checkin` or `/logout` is allowed, and blocks `/remove-task` if it would drop your task count below 5.
- **Daily Accountability Loop:**
  - `/checkin` — Opens today's session (`Asia/Kolkata` timezone) and shows your checklist ephemerally.
  - `/done` — Requires a valid image attachment (`image/*`). Uploads to Appwrite Storage (if configured) and posts the proof embed to `PROOF_CHANNEL_ID` before marking the task complete.
  - `/logout` — Closes today's session, computes `completion_pct` and `earned_rp` (`10 RP` per `1%`), updates `year_rp`, `cycle_rp` (during `CLIMB`), `level`, `tasks_done`, `tasks_missed`, `days_logged`, and `clean_sweeps`, and posts a dark-mode PNG summary card to `SUMMARY_CHANNEL_ID`.
- **4-Month Cycles & Rank Hold:**
  - **Cycle 1:** Jan–Apr | **Cycle 2:** May–Aug | **Cycle 3:** Sep–Dec
  - **Months 1–3 (`CLIMB`):** Earn Cycle RP and climb from **Bronze III** up to **Apex (85,000+ RP)**.
  - **Month 4 (`HOLD`):** Cycle rank is locked and held while `/logout` continues stacking `year_rp`, `level`, and stats.
  - Automatic archiving of cycle standings (and full-year standings on Jan 1) into `cycle_history`, with announcements in `ANNOUNCEMENT_CHANNEL_ID`.
- **Leaderboards, Profiles & History:**
  - `/leaderboard` (`rp`, `perfect`, `ratio`, `done`, `year`) with generated PNG board.
  - `/profile [member]` with generated PNG player stat card.
  - `/history [member]` showing archived 4-month cycles and full-year standings.

---

## Project Structure

```text
.
├── bot.py                 # Discord bot entry point, slash commands & cycle scheduler
├── requirements.txt       # Python dependencies
├── .env.example           # Environment variable template
├── README.md              # Setup & Appwrite schema guide
└── src/
    ├── __init__.py
    ├── config.py          # Environment config & constants
    ├── ranks.py           # Rank tiers, RP math, level & 4-month cycle helpers
    ├── db_appwrite.py     # Appwrite TablesDB & Storage wrapper
    └── cards.py           # Pillow dark-mode PNG card renderers
```

---

## Appwrite Setup (Exact Tables, Columns & Indexes)

1. Create an Appwrite Project and note your **Project ID** and **Endpoint** (e.g. `https://cloud.appwrite.io/v1`).
2. Create a **Server API Key** with `databases.*`, `tables.*`, `rows.*`, and `files.*` permissions.
3. In **Databases**, create a database with ID: **`year_arc_db`** (or match `APPWRITE_DATABASE_ID` in `.env`).
4. In **Storage** (optional, for persisting proof images), create a bucket with ID: **`daily_proofs`** (or match `APPWRITE_PROOFS_BUCKET_ID`).
5. Create the following **5 Tables** inside `year_arc_db` with the exact columns and indexes below:

### 1. Table: `users`
| Column | Type | Size / Default | Required |
| :--- | :--- | :--- | :--- |
| `user_id` | String | 64 | Yes |
| `username` | String | 128 | Yes |
| `display_name` | String | 128 | Yes |
| `cycle_rp` | Integer | Default `0` | Yes |
| `year_rp` | Integer | Default `0` | Yes |
| `level` | Integer | Default `1` | Yes |
| `locked_rank` | String | 32 (Nullable) | No |
| `tasks_done` | Integer | Default `0` | Yes |
| `tasks_missed` | Integer | Default `0` | Yes |
| `days_logged` | Integer | Default `0` | Yes |
| `clean_sweeps` | Integer | Default `0` | Yes |
| `is_registered` | Boolean | Default `false` | Yes |
| `oath` | String | 256 (Nullable) | No |
| `registered_at` | String | 64 (Nullable) | No |

- **Indexes:**
  - `idx_user_id`: **Unique** on `user_id` (`ASC`)

---

### 2. Table: `tasks`
| Column | Type | Size / Default | Required |
| :--- | :--- | :--- | :--- |
| `user_id` | String | 64 | Yes |
| `title` | String | 128 | Yes |
| `created_at` | String | 64 | Yes |

- **Indexes:**
  - `idx_tasks_user`: **Key** on `user_id` (`ASC`)

---

### 3. Table: `day_sessions`
| Column | Type | Size / Default | Required |
| :--- | :--- | :--- | :--- |
| `user_id` | String | 64 | Yes |
| `session_date` | String | 16 | Yes |
| `status` | String | 16 | Yes |
| `task_ids` | Text | — | Yes |
| `task_titles` | Text | — | Yes |
| `completed_ids` | Text | — | Yes |
| `proof_urls` | Text | — | Yes |
| `checked_in_at` | String | 64 | Yes |
| `logged_out_at` | String | 64 (Nullable) | No |
| `completion_pct` | Float | Default `0.0` | Yes |
| `earned_rp` | Integer | Default `0` | Yes |

- **Indexes:**
  - `idx_session_user_date`: **Unique** on `user_id` (`ASC`), `session_date` (`ASC`)

---

### 4. Table: `cycle_history`
| Column | Type | Size / Default | Required |
| :--- | :--- | :--- | :--- |
| `user_id` | String | 64 | Yes |
| `year` | Integer | — | Yes |
| `cycle_number` | Integer | — | Yes |
| `cycle_key` | String | 32 | Yes |
| `cycle_rp` | Integer | — | Yes |
| `final_rank` | String | 32 | Yes |
| `record_type` | String | 16 | Yes |
| `archived_at` | String | 64 | Yes |

- **Indexes:**
  - `idx_history_user`: **Key** on `user_id` (`ASC`), `year` (`DESC`), `cycle_number` (`DESC`)

---

### 5. Table: `meta`
| Column | Type | Size / Default | Required |
| :--- | :--- | :--- | :--- |
| `key` | String | 64 | Yes |
| `current_year` | Integer | — | Yes |
| `current_cycle` | Integer | — | Yes |
| `current_phase` | String | 16 | Yes |
| `updated_at` | String | 64 | Yes |

- **Indexes:**
  - `idx_meta_key`: **Unique** on `key` (`ASC`)

---

## Local Setup & Running

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Fill in DISCORD_BOT_TOKEN, APPWRITE_PROJECT_ID, APPWRITE_API_KEY, and channel IDs
python bot.py
```

---

## Rank Tiers (3-Month Climb)

| Tier | Min Cycle RP |
| :--- | :--- |
| Initiate 1 – 3 | `0` / `2,000` / `4,500` |
| Vanguard 1 – 3 | `7,500` / `11,000` / `15,000` |
| Sentinel 1 – 4 | `19,500` / `24,000` / `28,500` / `33,000` |
| Warden 1 – 4 | `38,000` / `43,000` / `48,000` / `53,000` |
| Ascendant 1 – 4 | `58,500` / `63,500` / `68,500` / `73,500` |
| Sovereign 1 – 3 | `77,500` / `80,500` / `83,000` |
| **Oathkeeper** | **`85,000+`** |

Full-year standing (`get_year_rank`) scales these thresholds 3× across the calendar year (`Oathkeeper` at `255,000+` Year RP).

---

## Hosting on Oracle Cloud (OCI Always Free VM)

1. **Create an Oracle Cloud VM:**
   - Launch an **Ubuntu 22.04 / 24.04** instance (Always Free `VM.Standard.E2.1.Micro` or `VM.Standard.A1.Flex`).
   - No inbound firewall ports are needed because the Discord bot uses an outbound WebSocket + HTTPS to Appwrite.

2. **SSH in and install dependencies:**
   ```bash
   sudo apt update && sudo apt install -y python3 python3-venv python3-pip fonts-dejavu-core git
   ```
   *(Installing `fonts-dejavu-core` ensures crisp `Pillow` PNG cards on Linux.)*

3. **Upload the project & `.env`:**
   ```bash
   git clone <your-repo-url> ~/discord-arc-bot
   cd ~/discord-arc-bot
   # Copy your local .env into ~/discord-arc-bot/.env (never commit .env to Git)
   ```

4. **Create the virtual environment:**
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

5. **Run 24/7 with `systemd`:**
   Create `/etc/systemd/system/year-arc-bot.service`:
   ```ini
   [Unit]
   Description=Year-Arc Accountability Discord Bot
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=ubuntu
   WorkingDirectory=/home/ubuntu/discord-arc-bot
   ExecStart=/home/ubuntu/discord-arc-bot/.venv/bin/python bot.py
   Restart=always
   RestartSec=10

   [Install]
   WantedBy=multi-user.target
   ```
   Enable and start it:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now year-arc-bot
   sudo journalctl -u year-arc-bot -f
   ```
