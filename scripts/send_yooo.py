import os
import urllib.request
import json

token = os.environ["BOT_TOKEN"]
chat_id = os.environ["CHAT_ID"]
url = f"https://api.telegram.org/bot{token}/sendMessage"

data = json.dumps({"chat_id": chat_id, "text": "Yooo"}).encode("utf-8")
req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})

try:
    with urllib.request.urlopen(req) as response:
        print("Message sent successfully!")
        print(response.read().decode())
except Exception as e:
    print(f"Failed to send: {e}")