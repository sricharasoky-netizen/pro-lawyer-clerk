import os
import time
from google import genai
from google.genai import errors
from dotenv import load_dotenv

load_dotenv()
client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"))

# กำหนดโมเดลเป้าหมาย
MODEL_NAME = "gemini-3.8-flash" 

print(f"⏳ กำลังเชื่อมต่อ {MODEL_NAME} เพื่อทดสอบระบบ...")

try:
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents="สวัสดี ทดสอบระบบกฎหมาย"
    )
    print("\n✅ เชื่อมต่อสำเร็จ! ผลลัพธ์:")
    print(response.text)

except errors.ClientError as e:
    if e.code == 429:
        print("\n⚠️ [429 Rate Limit]: โควตาฟรีรายวันเต็มแล้วจ้า แนะนำให้เว้นระยะห่าง หรือผูกบัตรเครดิตเพื่อใช้แบบ Pay-as-you-go ใน AI Studio")
    elif e.code == 404:
        print(f"\n⚠️ [404 Not Found]: โมเดล '{MODEL_NAME}' ไม่เปิดให้ใช้งานแล้ว ลองสลับเป็นรุ่นอื่นดูนะจ๊ะ")
    else:
        print(f"\n⚠️ เกิดข้อผิดพลาดจากฝั่ง Client: {e}")

except errors.APIError as e:
    if e.code == 503:
        print("\n⚠️ [503 Service Unavailable]: เซิร์ฟเวอร์ของ Google กำลังแน่นมากในขณะนี้! พักจิบกาแฟสักครู่แล้วค่อยลองใหม่นะจ๊ะ ☕")
    else:
        print(f"\n⚠️ เกิดข้อผิดพลาดจากระบบ API: {e}")

except Exception as e:
    print(f"\n⚠️ เกิดข้อผิดพลาดที่ไม่คาดคิด: {e}")
