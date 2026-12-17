import os
import hmac
import hashlib
import base64
import json
from fastapi import FastAPI, Request, HTTPException
from dotenv import load_dotenv
import httpx
from openai import OpenAI

from database import (
    init_db,
    ensure_user,
    set_weight_and_goal,
    set_medical_restriction,
    add_water_log,
    undo_last_log,
    get_today_summary,
)

load_dotenv()

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

app = FastAPI()
client = OpenAI(
    api_key=OPENAI_API_KEY,
    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
)

init_db()


def verify_signature(body: bytes, signature: str) -> bool:
    if not LINE_CHANNEL_SECRET or not signature:
        return False
    digest = hmac.new(
        LINE_CHANNEL_SECRET.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)


async def trigger_loading_animation(user_id: str, loading_seconds: int = 10) -> None:
    if not user_id or user_id == "unknown_user" or not LINE_CHANNEL_ACCESS_TOKEN:
        return

    clamped_seconds = max(5, min(60, round(loading_seconds / 5) * 5))
    url = "https://api.line.me/v2/bot/chat/loading/start"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }
    payload = {
        "chatId": user_id,
        "loadingSeconds": clamped_seconds,
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as http_client:
            res = await http_client.post(url, headers=headers, json=payload)
            print(f"Loading animation status: {res.status_code}, body: {res.text}")
    except Exception as exc:
        print(f"Loading animation error: {exc}")


async def reply_line_message(reply_token: str, text: str):
    url = "https://api.line.me/v2/bot/message/reply"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }
    payload = {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": text}],
    }
    async with httpx.AsyncClient(timeout=15.0) as http_client:
        res = await http_client.post(url, headers=headers, json=payload)
        res.raise_for_status()


def parse_user_message(message_text: str) -> dict:
    """用 LLM 將使用者的自然語言轉成結構化指令"""
    system_prompt = """
你是「智慧飲水助理」的意圖解析器。請分析使用者輸入的句子，只回傳合法 JSON。
可選 intent 值：
- "log_water": 使用者紀錄喝水或喝飲料（例如：「喝了300ml」、「剛喝了一大杯水」、「喝了一杯無糖綠茶」）
- "set_weight": 使用者提供體重想設定每日目標（例如：「我體重65公斤」、「體重 58」）
- "undo": 使用者想撤銷或刪除上一筆紀錄（例如：「撤銷」、「剛剛記錯了，取消上一筆」）
- "status": 使用者想查詢今天喝了多少、剩多少（例如：「今天喝了多少」、「進度」）
- "other": 其他問候或一般問題

容量估算規則：
- 若使用者明確說出容量（如 300ml、500cc、一瓶600ml），amount_ml 填該數字，is_estimated 填 false。
- 若未說出明確容量（如「一大杯水」、「一馬克杯綠茶」、「一瓶礦泉水」），amount_ml 預設估算為 350，is_estimated 填 true。
- 若使用者提到腎臟病、心臟病、洗腎、醫師限制飲水等狀況，mentions_medical_restriction 填 true。

JSON 欄位：
{
  "intent": "log_water" | "set_weight" | "undo" | "status" | "other",
  "beverage": "飲品名稱（預設：白開水）",
  "amount_ml": 350,
  "is_estimated": false,
  "weight_kg": null,
  "mentions_medical_restriction": false
}
"""

    response = client.chat.completions.create(
        model="gemini-3.5-flash-lite",
        temperature=0,
        messages=[
            {
                "role": "system",
                "content": system_prompt + "\n重要：只能輸出純 JSON 字串，不要加上 ```json 或任何多餘文字。",
            },
            {"role": "user", "content": message_text},
        ],
    )
    content = (response.choices[0].message.content or "{}").strip()
    if content.startswith("```"):
        content = content.strip("`")
        if content.lower().startswith("json"):
            content = content[4:].strip()
    return json.loads(content)


def handle_agent_turn(user_id: str, text: str) -> str:
    ensure_user(user_id)
    parsed = parse_user_message(text)

    intent = parsed.get("intent", "other")
    mentions_medical = bool(parsed.get("mentions_medical_restriction", False))

    if mentions_medical:
        set_medical_restriction(user_id, True)
        return (
            "本系統僅供一般健康生活參考，特殊生理狀況（如腎臟疾病、心臟病或需限制飲水）"
            "請務必遵照醫師指導飲水，我已先為您暫停自動目標調整。"
        )

    if intent == "set_weight":
        weight = parsed.get("weight_kg")
        if not weight or float(weight) <= 0:
            return "請告訴我您的體重（公斤），例如：「我體重 60 公斤」，我會幫您估算每日飲水目標。"

        raw_goal, safe_goal = set_weight_and_goal(user_id, float(weight))
        summary = get_today_summary(user_id)
        cap_note = ""
        if raw_goal > 4000:
            cap_note = f"\n⚠️ 依安全上限設定，單日目標上限為 4,000ml（原估算 {raw_goal:,}ml）。"

        return (
            f"已更新體重為 {float(weight):g} kg，每日飲水目標設定為 {safe_goal:,} ml{cap_note}\n"
            f"今天目前已喝：{summary['total_ml']:,} ml，還差：{summary['remaining_ml']:,} ml。"
        )

    if intent == "log_water":
        beverage = parsed.get("beverage") or "白開水"
        amount_ml = int(parsed.get("amount_ml") or 350)
        amount_ml = max(amount_ml, 1)
        is_estimated = bool(parsed.get("is_estimated", False))

        add_water_log(
            user_id=user_id,
            beverage=beverage,
            amount_ml=amount_ml,
            is_estimated=is_estimated,
            is_proactive=True,
        )
        summary = get_today_summary(user_id)

        reply = f"💧 已紀錄「{beverage}」{amount_ml} ml！\n"
        if is_estimated:
            reply += f"（未提供精確容量，先為您紀錄約 {amount_ml} ml；如果是其他容量，隨時告訴我修正或輸入「撤銷」）\n"
        reply += f"今日進度：{summary['total_ml']:,} / {summary['daily_goal_ml']:,} ml"

        if summary["remaining_ml"] == 0:
            reply += "\n🎉 太棒了，今天已經達成每日飲水目標！"
        else:
            reply += f"（還差 {summary['remaining_ml']:,} ml）"

        return reply

    if intent == "undo":
        removed = undo_last_log(user_id)
        if not removed:
            return "目前沒有可撤銷的飲水紀錄喔。"
        summary = get_today_summary(user_id)
        return (
            f"↩️ 已撤銷上一筆紀錄：「{removed['beverage']}」{removed['amount_ml']} ml。\n"
            f"今日進度：{summary['total_ml']:,} / {summary['daily_goal_ml']:,} ml"
        )

    if intent == "status":
        summary = get_today_summary(user_id)
        return (
            f"📊 今日飲水進度\n"
            f"・已攝取：{summary['total_ml']:,} ml\n"
            f"・每日目標：{summary['daily_goal_ml']:,} ml\n"
            f"・剩餘：{summary['remaining_ml']:,} ml\n"
            f"・今日紀錄筆數：{summary['log_count']} 筆"
        )

    return (
        "嗨！我是你的智慧飲水助理 💧\n"
        "你可以直接跟我說：\n"
        "・體重設定：「我體重 62 公斤」\n"
        "・隨手記水：「剛喝了 300ml」或「喝了一大杯水」\n"
        "・查進度：「今天喝了多少」\n"
        "・撤銷紀錄：「撤銷」"
    )


@app.post("/webhook")
async def webhook(request: Request):
    signature = request.headers.get("X-Line-Signature", "")
    body = await request.body()

    if not verify_signature(body, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    data = json.loads(body.decode("utf-8"))
    for event in data.get("events", []):
        if event.get("type") == "message" and event.get("message", {}).get("type") == "text":
            user_id = event["source"].get("userId", "unknown_user")
            reply_token = event["replyToken"]
            user_text = event["message"]["text"]

            await trigger_loading_animation(user_id, loading_seconds=10)
            reply_text = handle_agent_turn(user_id, user_text)
            await reply_line_message(reply_token, reply_text)

    return {"status": "ok"}
