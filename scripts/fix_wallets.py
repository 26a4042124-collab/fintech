import json
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USERS_PATH = os.path.join(BASE_DIR, "data", "users.json")

with open(USERS_PATH, encoding="utf-8") as f:
    data = json.load(f)

for user in data:
    if user.get("username") == "nguyen_van_a":
        for wallet in user.get("wallets", []):
            # Reset currentBalance về initialBalance
            wallet["currentBalance"] = wallet.get("initialBalance", 0)
        print(f"Đã reset số dư ví cho {user['username']}")
        
with open(USERS_PATH, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)

print("Hoàn tất!")
