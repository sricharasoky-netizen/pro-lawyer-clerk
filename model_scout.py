from google import genai
from dotenv import load_dotenv
import os

load_dotenv()
api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    print("หา API Key ในไฟล์ .env ไม่เจอนะคะ เช็คชื่อไฟล์ .env อีกที")
    exit()

client = genai.Client(api_key=api_key)

print("--- โมเดลที่ใช้ได้ตอนนี้ ---")
for model in client.models.list():
    print(f"- {model.name}")