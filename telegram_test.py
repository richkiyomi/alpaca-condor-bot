# telegram_test.py
import requests
import os
from dotenv import load_dotenv

# Load .env file
load_dotenv()  # This reads your .env file

# Debug: Print to confirm
print("Bot Token:", os.getenv("TELEGRAM_BOT_TOKEN"))
print("Chat ID:  ", os.getenv("TELEGRAM_CHAT_ID"))

# Send test message
response = requests.post(
    f"https://api.telegram.org/bot{os.getenv('TELEGRAM_BOT_TOKEN')}/sendMessage",
    data={
        "chat_id": os.getenv("TELEGRAM_CHAT_ID"),
        "text": "<b>Test from BabySitter</b>\nIt works!",
        "parse_mode": "HTML"
    }
)

print("Response:", response.json())