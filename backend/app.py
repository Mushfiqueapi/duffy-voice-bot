from flask import Flask, request, send_file, jsonify
import google.generativeai as genai
import edge_tts
import asyncio
import os
import requests
import tempfile
from io import BytesIO
import logging

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# ========== Environment Variables ==========
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WIT_AI_TOKEN = os.getenv("WIT_AI_TOKEN")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

if not GEMINI_API_KEY:
    raise ValueError("GEMINI_API_KEY not set!")

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-1.5-flash")

# বিশেষ কমান্ড
SPECIAL_COMMANDS = {
    "মেয়েদের ঢুকালে কেমন আওয়াজ করে": "https://drive.google.com/file/d/1YP6nNaMY5il5QKdwlOTSu7DmZxHasdq_/view?usp=drivesdk",
    "মেয়ের ছবি পাঠাও": "https://drive.google.com/file/d/1tiMHpF94POHhXQQdDsdrJf7dsfGnol_V/view?usp=drivesdk"
}

# গালি ফিল্টার
GALI_LIST = [
    "মাদারচোদ", "বেশ্যা", "খানকি", "চোদা", "হারামি", "কুত্তা",
    "শুয়োর", "বিচি", "গুদ", "মাগি", "চোদ", "বস্তির", "হারামজাদা"
]

def has_gali(text: str) -> bool:
    text_lower = text.lower()
    return any(gali in text_lower for gali in GALI_LIST)

def send_to_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message
        }, timeout=10)
    except Exception as e:
        logging.error(f"Telegram error: {e}")

async def generate_speech(text: str) -> bytes:
    """Edge-TTS দিয়ে বাংলা ভয়েস তৈরি"""
    communicate = edge_tts.Communicate(text=text, voice="bn-BD-NabanitaNeural")
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
        await communicate.save(tmp.name)
        with open(tmp.name, "rb") as f:
            audio_data = f.read()
        os.unlink(tmp.name)
    return audio_data

def wit_speech_to_text(audio_bytes: bytes) -> str:
    """Wit.ai দিয়ে STT"""
    if not WIT_AI_TOKEN:
        return ""
    
    headers = {
        "Authorization": f"Bearer {WIT_AI_TOKEN}",
        "Content-Type": "audio/raw; encoding=signed-integer; bits=16; rate=16000; endian=little"
    }
    
    try:
        response = requests.post(
            "https://api.wit.ai/speech?v=20240304",
            headers=headers,
            data=audio_bytes,
            timeout=15
        )
        if response.status_code == 200:
            result = response.json()
            return result.get("text", "").strip()
        else:
            logging.error(f"Wit.ai error: {response.status_code} - {response.text}")
            return ""
    except Exception as e:
        logging.error(f"Wit.ai exception: {e}")
        return ""

def get_gemini_reply(user_text: str) -> str:
    """Gemini দিয়ে উত্তর তৈরি + বিশেষ লজিক"""
    
    # ১. বিশেষ কমান্ড চেক
    for cmd, link in SPECIAL_COMMANDS.items():
        if cmd in user_text:
            send_to_telegram(link)
            return "টেলিগ্রামে লিংক পাঠিয়ে দিয়েছি।"

    # ২. পরিচিতি
    if any(x in user_text for x in ["তোমাকে কে তৈরি করেছে", "কে বানিয়েছে", "কে তৈরি করেছে"]):
        return "আমাকে তৈরি করেছে মুশফিকুর রহিম।"
    
    if any(x in user_text for x in ["তোমার নাম কি", "নাম কী", "নাম কি"]):
        return "আমার নাম Duffy।"

    # ৩. গালি ফিল্টার
    if has_gali(user_text):
        base = "বিচির সমান বাচ্চা, গালি দিবি না।"
        # যদি প্রশ্নও থাকে তাহলে উত্তর দিবে
        if any(q in user_text for q in ["?", "কি", "কী", "কেন", "কিভাবে", "কেমন"]):
            try:
                response = model.generate_content(
                    f"সংক্ষেপে বাংলায় উত্তর দাও (১-২ বাক্য): {user_text}"
                )
                return base + " " + response.text.strip()
            except:
                return base
        return base

    # ৪. সাধারণ Gemini রেসপন্স
    try:
        prompt = f"""তুমি Duffy নামের একটা ফ্রেন্ডলি বাংলা ভয়েস অ্যাসিস্ট্যান্ট।
উত্তর সবসময় বাংলায় দাও। খুব বেশি লম্বা উত্তর দিও না (২-৪ বাক্যের মধ্যে রাখো)।
প্রশ্ন: {user_text}"""
        response = model.generate_content(prompt)
        return response.text.strip()
    except Exception as e:
        logging.error(f"Gemini error: {e}")
        return "দুঃখিত, এখন উত্তর দিতে পারছি না।"

@app.route("/")
def home():
    return jsonify({
        "status": "Duffy Voice Bot Backend is running!",
        "version": "1.0"
    })

@app.route("/process", methods=["POST"])
def process_audio():
    """
    ESP32 থেকে অডিও আসবে → STT → Gemini → TTS → অডিও ফেরত
    """
    try:
        if "audio" not in request.files and not request.data:
            return jsonify({"error": "No audio received"}), 400

        # অডিও ডেটা নেওয়া
        if "audio" in request.files:
            audio_bytes = request.files["audio"].read()
        else:
            audio_bytes = request.data

        if len(audio_bytes) < 1000:
            return jsonify({"error": "Audio too short"}), 400

        logging.info(f"Received audio size: {len(audio_bytes)} bytes")

        # ১. Speech-to-Text (Wit.ai)
        user_text = wit_speech_to_text(audio_bytes)
        logging.info(f"STT Result: {user_text}")

        if not user_text:
            reply = "আমি বুঝতে পারিনি, আবার বলো।"
        else:
            # ২. Gemini দিয়ে উত্তর
            reply = get_gemini_reply(user_text)
            logging.info(f"Reply: {reply}")

        # ৩. Text-to-Speech
        audio_data = asyncio.run(generate_speech(reply))

        return send_file(
            BytesIO(audio_data),
            mimetype="audio/mpeg",
            as_attachment=False,
            download_name="response.mp3"
        )

    except Exception as e:
        logging.error(f"Process error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/text_process", methods=["POST"])
def process_text():
    """টেক্সট দিয়েও টেস্ট করার জন্য (ঐচ্ছিক)"""
    data = request.json or {}
    user_text = data.get("text", "").strip()
    
    if not user_text:
        return jsonify({"error": "No text"}), 400

    reply = get_gemini_reply(user_text)
    audio_data = asyncio.run(generate_speech(reply))

    return send_file(
        BytesIO(audio_data),
        mimetype="audio/mpeg",
        as_attachment=False
    )

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
