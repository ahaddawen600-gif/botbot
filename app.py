import os
import sys
import json
import time
import shutil
import signal
import sqlite3
import zipfile
import logging
import threading
import subprocess
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from flask import Flask
import telebot
from telebot import types

# Load environment variables
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = [
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()
]
PORT = int(os.getenv("PORT", "10000"))
MAX_BOTS_PER_USER = int(os.getenv("MAX_BOTS_PER_USER", "5"))
MAX_ZIP_SIZE_MB = int(os.getenv("MAX_ZIP_SIZE_MB", "25"))

if not BOT_TOKEN:
    print("ERROR: BOT_TOKEN environment variable is missing! Set it in .env or Render Dashboard.")
    sys.exit(1)

# Directories
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
BOTS_DIR = DATA_DIR / "hosted_bots"
LOGS_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "hosting_bot.db"

for d in (DATA_DIR, BOTS_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("HostingBot")

# Initialize Telegram Bot & Flask Keep-Alive Server
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
flask_app = Flask(__name__)

# Active subprocesses: {bot_id: subprocess.Popen}
running_processes = {}
process_lock = threading.Lock()


# -------------------- Database Setup --------------------
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                is_banned INTEGER DEFAULT 0,
                joined_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hosted_bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                bot_name TEXT,
                folder_path TEXT,
                entry_file TEXT,
                runtime TEXT,
                status TEXT DEFAULT 'stopped',
                created_at TEXT
            )
        """)
        conn.commit()


def register_user(user):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users (user_id, username, first_name, joined_at)
            VALUES (?, ?, ?, ?)
        """, (user.id, user.username or "", user.first_name or "", datetime.utcnow().isoformat()))
        conn.commit()


def is_admin(user_id):
    return user_id in ADMIN_IDS


def get_user_bots(user_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM hosted_bots WHERE user_id = ? ORDER BY id DESC", (user_id,)
        ).fetchall()


def get_bot_by_id(bot_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM hosted_bots WHERE id = ?", (bot_id,)).fetchone()


def update_bot_status(bot_id, status):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE hosted_bots SET status = ? WHERE id = ?", (status, bot_id))
        conn.commit()


# -------------------- Process Management --------------------
def detect_entry_file(folder: Path):
    """Find main Python or Node.js entry file inside extracted folder."""
    py_candidates = ["main.py", "bot.py", "app.py", "run.py", "index.py", "start.py"]
    for name in py_candidates:
        matches = list(folder.rglob(name))
        if matches:
            return str(matches[0]), "python", matches[0].parent

    js_candidates = ["index.js", "bot.js", "main.js", "app.js", "server.js"]
    for name in js_candidates:
        matches = list(folder.rglob(name))
        if matches:
            return str(matches[0]), "node", matches[0].parent

    # Fallback: any .py file
    any_py = list(folder.rglob("*.py"))
    if any_py:
        return str(any_py[0]), "python", any_py[0].parent

    return None, None, None


def install_requirements(work_dir: Path, runtime: str, log_file):
    if runtime == "python":
        req_file = work_dir / "requirements.txt"
        if req_file.exists():
            log_file.write(f"\n[INFO] Installing Python dependencies from requirements.txt...\n")
            log_file.flush()
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(req_file)],
                cwd=str(work_dir),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                timeout=180,
            )
    elif runtime == "node":
        pkg_file = work_dir / "package.json"
        if pkg_file.exists() and shutil.which("npm"):
            log_file.write(f"\n[INFO] Installing Node.js dependencies...\n")
            log_file.flush()
            subprocess.run(
                ["npm", "install"],
                cwd=str(work_dir),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                timeout=180,
            )


def start_hosted_bot(bot_row):
    bot_id = bot_row["id"]
    entry_file = Path(bot_row["entry_file"])
    runtime = bot_row["runtime"]
    work_dir = entry_file.parent
    log_path = LOGS_DIR / f"bot_{bot_id}.log"

    with process_lock:
        if bot_id in running_processes:
            proc = running_processes[bot_id]
            if proc.poll() is None:
                return True, "Bot age thekei chaloo ache!"

        if not entry_file.exists():
            update_bot_status(bot_id, "error")
            return False, "Entry file pawa jayni!"

        log_file = open(log_path, "a", encoding="utf-8", errors="replace")
        log_file.write(f"\n=== Starting Bot #{bot_id} at {datetime.utcnow().isoformat()} ===\n")
        log_file.flush()

        try:
            install_requirements(work_dir, runtime, log_file)
            cmd = [sys.executable, str(entry_file)] if runtime == "python" else ["node", str(entry_file)]
            proc = subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid if os.name != "nt" else None,
            )
            running_processes[bot_id] = proc
            update_bot_status(bot_id, "running")
            return True, f"Bot safolbhabe start hoyeche! (PID: {proc.pid})"
        except Exception as e:
            log_file.write(f"\n[ERROR] Failed to start: {e}\n")
            log_file.close()
            update_bot_status(bot_id, "error")
            return False, f"Start korte somossa hoyeche: {e}"


def stop_hosted_bot(bot_id):
    with process_lock:
        proc = running_processes.pop(bot_id, None)
        if proc and proc.poll() is None:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        update_bot_status(bot_id, "stopped")
        return True, "Bot bondho kora hoyeche."


def get_bot_status_live(bot_id):
    with process_lock:
        proc = running_processes.get(bot_id)
        if proc and proc.poll() is None:
            return "🟢 Running"
        elif proc and proc.poll() is not None:
            running_processes.pop(bot_id, None)
            update_bot_status(bot_id, "crashed")
            return "🔴 Crashed / Stopped"
    row = get_bot_by_id(bot_id)
    if row and row["status"] == "running":
        update_bot_status(bot_id, "stopped")
    return "⚪ Stopped"


# -------------------- Keyboards --------------------
def main_menu_keyboard(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("📤 Upload Bot (.zip / .py)"),
        types.KeyboardButton("🤖 My Bots"),
        types.KeyboardButton("📊 Server Status"),
        types.KeyboardButton("❓ Help"),
    )
    if is_admin(user_id):
        markup.add(types.KeyboardButton("🛠 Admin Panel"))
    return markup


def bot_control_keyboard(bot_id):
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("▶️ Start", callback_data=f"start_{bot_id}"),
        types.InlineKeyboardButton("⏹ Stop", callback_data=f"stop_{bot_id}"),
        types.InlineKeyboardButton("🔄 Restart", callback_data=f"restart_{bot_id}"),
        types.InlineKeyboardButton("📜 Logs", callback_data=f"logs_{bot_id}"),
        types.InlineKeyboardButton("🗑 Delete", callback_data=f"del_{bot_id}"),
    )
    return markup


# -------------------- Bot Handlers --------------------
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    register_user(message.from_user)
    text = (
        "👋 <b>Swagotom! Ami Tomar Telegram Hosting Bot.</b>\n\n"
        "Ekhane tumi sohojei tomar <b>Python (.py)</b> ba <b>Node.js (.js)</b> bot "
        "upload kore 24/7 host korte parbe.\n\n"
        "📌 <b>Ki ki korte parbe:</b>\n"
        "• <code>.zip</code> ba <code>.py</code> file upload koro\n"
        "• Automatic <code>requirements.txt</code> install hobe\n"
        "• Start / Stop / Restart / Live Logs dekho\n\n"
        "Nicher menu theke ekta option select koro:"
    )
    bot.send_message(message.chat.id, text, reply_markup=main_menu_keyboard(message.from_user.id))


@bot.message_handler(func=lambda m: m.text == "📤 Upload Bot (.zip / .py)")
def ask_upload(message):
    bot.send_message(
        message.chat.id,
        f"📂 Tomar bot-er <b>.zip</b> (max {MAX_ZIP_SIZE_MB}MB) athoba single <b>.py</b> file ekhane pathiye daw.\n\n"
        "<i>Note: Zip file-er bhitore <code>requirements.txt</code> thakle seta automatic install hobe.</i>"
    )


@bot.message_handler(func=lambda m: m.text == "🤖 My Bots")
def list_my_bots(message):
    bots = get_user_bots(message.from_user.id)
    if not bots:
        bot.send_message(message.chat.id, "Tomar ekhono kono hosted bot nei. <b>Upload Bot</b> e click kore notun bot upload koro!")
        return

    for b in bots:
        status = get_bot_status_live(b["id"])
        text = (
            f"🤖 <b>{b['bot_name']}</b> (ID: <code>#{b['id']}</code>)\n"
            f"• Runtime: <code>{b['runtime']}</code>\n"
            f"• Status: {status}\n"
            f"• Entry: <code>{Path(b['entry_file']).name}</code>"
        )
        bot.send_message(message.chat.id, text, reply_markup=bot_control_keyboard(b["id"]))


@bot.message_handler(func=lambda m: m.text == "📊 Server Status")
def server_status(message):
    total_bots = 0
    with sqlite3.connect(DB_PATH) as conn:
        total_bots = conn.execute("SELECT COUNT(*) FROM hosted_bots").fetchone()[0]
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    with process_lock:
        active_count = sum(1 for p in running_processes.values() if p.poll() is None)

    text = (
        "📊 <b>Server Status</b>\n\n"
        f"• Total Users: <code>{total_users}</code>\n"
        f"• Total Uploaded Bots: <code>{total_bots}</code>\n"
        f"• Currently Running: <code>{active_count}</code>\n"
        f"• Python Version: <code>{sys.version.split()[0]}</code>\n"
        f"• Hosting Port: <code>{PORT}</code>"
    )
    bot.send_message(message.chat.id, text)


@bot.message_handler(func=lambda m: m.text == "❓ Help")
def show_help(message):
    bot.send_message(
        message.chat.id,
        "📖 <b>Hosting Guide:</b>\n"
        "1. Tomar bot code <code>.zip</code> koro (bhetore <code>main.py</code>/<code>bot.py</code> o <code>requirements.txt</code> rakho).\n"
        "2. File-ta ei chat e send koro.\n"
        "3. Upload sesh hole <b>▶️ Start</b> button e click koro.\n"
        "4. Kono error hole <b>📜 Logs</b> e click kore check koro."
    )


@bot.message_handler(func=lambda m: m.text == "🛠 Admin Panel")
def admin_panel(message):
    if not is_admin(message.from_user.id):
        return
    with sqlite3.connect(DB_PATH) as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        bots_count = conn.execute("SELECT COUNT(*) FROM hosted_bots").fetchone()[0]
    bot.send_message(
        message.chat.id,
        f"🛠 <b>Admin Panel</b>\n"
        f"• Registered Users: <code>{users}</code>\n"
        f"• Total Hosted Bots: <code>{bots_count}</code>\n"
        f"• Active Processes: <code>{len(running_processes)}</code>"
    )


@bot.message_handler(content_types=["document"])
def handle_file_upload(message):
    register_user(message.from_user)
    user_id = message.from_user.id

    user_bots = get_user_bots(user_id)
    if len(user_bots) >= MAX_BOTS_PER_USER and not is_admin(user_id):
        bot.reply_to(message, f"⚠️ Tumi shorbochcho {MAX_BOTS_PER_USER} ta bot host korte parbe. Notun upload korte ager ekta delete koro.")
        return

    doc = message.document
    filename = doc.file_name or "uploaded_file"
    if not (filename.endswith(".zip") or filename.endswith(".py") or filename.endswith(".js")):
        bot.reply_to(message, "❌ Shudhu <code>.zip</code>, <code>.py</code>, ba <code>.js</code> file upload kora jabe!")
        return

    if doc.file_size > MAX_ZIP_SIZE_MB * 1024 * 1024:
        bot.reply_to(message, f"❌ File size {MAX_ZIP_SIZE_MB}MB er beshi hote parbe na!")
        return

    msg = bot.reply_to(message, "⏳ File download o extract kora hocche...")

    try:
        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)

        bot_slug = f"{user_id}_{int(time.time())}"
        target_dir = BOTS_DIR / bot_slug
        target_dir.mkdir(parents=True, exist_ok=True)
        saved_path = target_dir / filename

        with open(saved_path, "wb") as f:
            f.write(downloaded)

        if filename.endswith(".zip"):
            with zipfile.ZipFile(saved_path, "r") as zf:
                zf.extractall(target_dir)
            saved_path.unlink(missing_ok=True)

        entry_file, runtime, _ = detect_entry_file(target_dir)
        if not entry_file:
            shutil.rmtree(target_dir, ignore_errors=True)
            bot.edit_message_text("❌ Ei file-er bhitore kono <code>.py</code> ba <code>.js</code> entry file pawa jayni!", message.chat.id, msg.message_id)
            return

        bot_name = Path(filename).stem
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                """INSERT INTO hosted_bots (user_id, bot_name, folder_path, entry_file, runtime, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'stopped', ?)""",
                (user_id, bot_name, str(target_dir), entry_file, runtime, datetime.utcnow().isoformat()),
            )
            bot_id = cur.lastrowid
            conn.commit()

        bot.edit_message_text(
            f"✅ <b>Bot Upload Safol Hoyeche!</b>\n\n"
            f"• Name: <b>{bot_name}</b> (ID: <code>#{bot_id}</code>)\n"
            f"• Runtime: <code>{runtime}</code>\n"
            f"• Entry File: <code>{Path(entry_file).name}</code>\n\n"
            "Nicher <b>▶️ Start</b> button e click kore chalu koro!",
            message.chat.id,
            msg.message_id,
            reply_markup=bot_control_keyboard(bot_id),
        )
    except Exception as e:
        logger.exception("Upload failed")
        bot.edit_message_text(f"❌ Upload korte somossa hoyeche: <code>{e}</code>", message.chat.id, msg.message_id)


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    try:
        action, bot_id_str = call.data.split("_", 1)
        bot_id = int(bot_id_str)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid action")
        return

    bot_row = get_bot_by_id(bot_id)
    if not bot_row:
        bot.answer_callback_query(call.id, "Bot pawa jayni!")
        return

    if bot_row["user_id"] != call.from_user.id and not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Ei bot control korar permission tomar nei!", show_alert=True)
        return

    if action == "start":
        bot.answer_callback_query(call.id, "Starting bot...")
        ok, info = start_hosted_bot(bot_row)
        bot.send_message(call.message.chat.id, f"{'✅' if ok else '❌'} [Bot #{bot_id}] {info}")

    elif action == "stop":
        ok, info = stop_hosted_bot(bot_id)
        bot.answer_callback_query(call.id, info)
        bot.send_message(call.message.chat.id, f"⏹ [Bot #{bot_id}] {info}")

    elif action == "restart":
        bot.answer_callback_query(call.id, "Restarting...")
        stop_hosted_bot(bot_id)
        time.sleep(1)
        ok, info = start_hosted_bot(bot_row)
        bot.send_message(call.message.chat.id, f"🔄 [Bot #{bot_id}] {info}")

    elif action == "logs":
        log_path = LOGS_DIR / f"bot_{bot_id}.log"
        if not log_path.exists():
            bot.answer_callback_query(call.id, "Ekhono kono log nei!", show_alert=True)
            return
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()[-3500:]
        bot.answer_callback_query(call.id, "Logs pathano hoyeche.")
        bot.send_message(call.message.chat.id, f"📜 <b>Logs (Bot #{bot_id}):</b>\n<pre>{content or 'Empty log'}</pre>")

    elif action == "del":
        stop_hosted_bot(bot_id)
        shutil.rmtree(bot_row["folder_path"], ignore_errors=True)
        (LOGS_DIR / f"bot_{bot_id}.log").unlink(missing_ok=True)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM hosted_bots WHERE id = ?", (bot_id,))
            conn.commit()
        bot.answer_callback_query(call.id, "Bot delete hoyeche!", show_alert=True)
        bot.edit_message_text(f"🗑 Bot #{bot_id} ({bot_row['bot_name']}) delete kora hoyeche.", call.message.chat.id, call.message.message_id)


# -------------------- Flask Keep-Alive Server --------------------
@flask_app.route("/")
def health_check():
    return "Hosting Bot is running smoothly!", 200


def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


if __name__ == "__main__":
    init_db()
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    logger.info(f"Flask health server started on port {PORT}")
    logger.info("Starting Telegram Hosting Bot polling...")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
