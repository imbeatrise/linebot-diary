import os
import json
import re
from datetime import datetime, timedelta
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import (
    MessageEvent, TextMessage, TextSendMessage,
    TemplateSendMessage, ButtonsTemplate, QuickReply, QuickReplyButton,
    MessageAction, PostbackEvent, PostbackAction,
    FlexSendMessage
)
from google.oauth2 import service_account
from googleapiclient.discovery import build
import gspread
import google.generativeai as genai
import pytz
import threading

app = Flask(__name__)

# ── 環境變數 ──
LINE_SECRET = os.environ["LINE_CHANNEL_SECRET"]
LINE_TOKEN  = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
USER_ID     = os.environ["LINE_USER_ID"]
SHEETS_ID   = os.environ["GOOGLE_SHEETS_ID"]
GEMINI_KEY  = os.environ["GEMINI_API_KEY"]
GOOGLE_CREDS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]

line_bot_api = LineBotApi(LINE_TOKEN)
handler      = WebhookHandler(LINE_SECRET)
TZ           = pytz.timezone("Asia/Taipei")

# ── Google 憑證 ──
creds_dict = json.loads(GOOGLE_CREDS_JSON)
SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]
creds = service_account.Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
gc    = gspread.authorize(creds)
sh    = gc.open_by_key(SHEETS_ID)

# ── Gemini ──
genai.configure(api_key=GEMINI_KEY)
gemini = genai.GenerativeModel("gemini-1.5-flash")

# ── 暫存對話狀態 ──
user_state = {}

# ══════════════════════════════════════════
# Google Calendar
# ══════════════════════════════════════════
def get_tomorrow_events():
    service = build("calendar", "v3", credentials=creds)
    tz_str  = "Asia/Taipei"
    tomorrow = datetime.now(TZ) + timedelta(days=1)
    start    = tomorrow.replace(hour=0,  minute=0,  second=0,  microsecond=0).isoformat()
    end      = tomorrow.replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
    result = service.events().list(
        calendarId="primary", timeMin=start, timeMax=end,
        singleEvents=True, orderBy="startTime", timeZone=tz_str
    ).execute()
    return result.get("items", [])

def format_events(events):
    if not events:
        return "明天目前沒有行程，好好休息 🌙"
    lines = []
    for e in events:
        start = e.get("start", {})
        t = start.get("dateTime", start.get("date", ""))
        if "T" in t:
            dt = datetime.fromisoformat(t).astimezone(TZ)
            time_str = dt.strftime("%H:%M")
        else:
            time_str = "全天"
        summary  = e.get("summary", "（無標題）")
        location = e.get("location", "")
        desc     = e.get("description", "")
        line     = f"{time_str} {summary}"
        if location:
            line += f"｜{location}"
        if desc:
            line += f"\n      📝 {desc}"
        lines.append(line)
    return "\n".join(lines)

# ══════════════════════════════════════════
# Google Sheets 工具
# ══════════════════════════════════════════
def get_or_create_sheet(name):
    try:
        return sh.worksheet(name)
    except:
        return sh.add_worksheet(title=name, rows=1000, cols=20)

def ensure_headers():
    sheets_config = {
        "每日記錄": ["日期","運動","閱讀","冥想","發呆","創作","創作細節","記帳","三餐記錄","心情摘要","願望"],
        "飲食記錄": ["日期","餐別","內容","熱量(kcal)","蛋白質(g)","碳水(g)","脂肪(g)","熱量達標","蛋白質達標","碳水達標","脂肪達標"],
        "消費記帳": ["日期","金額","品項名稱","類別"],
        "藝術創作筆記": ["日期","打卡","細節"],
        "每週回顧": ["週次","開始日期","結束日期","運動達成率","閱讀達成率","冥想達成率","發呆達成率","創作達成率","記帳達成率","三餐達成率","總完成分鐘數","反饋"],
        "每月回顧": ["月份","運動達成率","閱讀達成率","冥想達成率","發呆達成率","創作達成率","記帳達成率","三餐達成率","總完成分鐘數","閱讀本數","反饋"],
        "季度目標": ["季度","目標說明","運動目標天數","閱讀目標本數","實際運動天數","實際閱讀本數","反饋"],
    }
    for name, headers in sheets_config.items():
        ws = get_or_create_sheet(name)
        if ws.row_values(1) != headers:
            ws.update("A1", [headers])

def today_str():
    return datetime.now(TZ).strftime("%Y-%m-%d")

def append_row(sheet_name, row):
    ws = get_or_create_sheet(sheet_name)
    ws.append_row(row)

def find_today_row(sheet_name):
    ws = get_or_create_sheet(sheet_name)
    records = ws.get_all_values()
    today = today_str()
    for i, r in enumerate(records):
        if r and r[0] == today:
            return ws, i+1, r
    return ws, None, None

def upsert_today_daily(col_index, value):
    """col_index: 1-based, matching 每日記錄 headers"""
    ws, row_num, row_data = find_today_row("每日記錄")
    if row_num is None:
        new_row = [today_str()] + [""] * 10
        ws.append_row(new_row)
        _, row_num, _ = find_today_row("每日記錄")
    ws.update_cell(row_num, col_index, value)

# ══════════════════════════════════════════
# Gemini 功能
# ══════════════════════════════════════════
def estimate_nutrition(meal_text):
    prompt = f"""
你是營養師，根據以下這餐的描述，估算營養成分。
這餐：{meal_text}

請只回覆 JSON 格式，不要其他文字：
{{"calories": 數字, "protein": 數字, "carbs": 數字, "fat": 數字, "suggestion": "一句話建議"}}

calories=大卡, protein=蛋白質克, carbs=碳水克, fat=脂肪克
"""
    response = gemini.generate_content(prompt)
    text = response.text.strip()
    text = re.sub(r"```json|```", "", text).strip()
    return json.loads(text)

def check_nutrition_goal(total):
    goals = {"calories": 1600, "protein": 116, "carbs": 180, "fat": 46}
    result = {}
    for k, g in goals.items():
        pct = round(total.get(k, 0) / g * 100)
        result[k] = pct
    return result

def gemini_mood_response(user_text):
    prompt = f"""
你是使用者的諮商師朋友，風格溫暖簡短。
使用者說：{user_text}

請用繁體中文，用一句溫暖的話回應並收尾，不超過30字。
"""
    response = gemini.generate_content(prompt)
    return response.text.strip()

def gemini_weekly_feedback(data_summary):
    prompt = f"""
你是使用者的諮商師朋友，請根據以下這週的習慣數據，用繁體中文給出溫暖、簡短的反饋（3-4句話）。
指出一個亮點和一個可以改善的地方。

數據：{data_summary}
"""
    response = gemini.generate_content(prompt)
    return response.text.strip()

# ══════════════════════════════════════════
# 推播功能
# ══════════════════════════════════════════
def push(msg):
    line_bot_api.push_message(USER_ID, TextSendMessage(text=msg))

def push_tomorrow_schedule():
    events  = get_tomorrow_events()
    content = format_events(events)
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).strftime("%m/%d")
    msg = f"📅 明天 {tomorrow} 的行程\n{'─'*16}\n{content}\n{'─'*16}\n睡個好覺 🌙"
    push(msg)

def push_habit_checkin():
    msg = (
        "活著已經很棒了，深呼吸 🌿\n"
        "你今天做了什麼？\n\n"
        "🏃🏼 運動 40分鐘\n"
        "🧘 冥想 15分鐘\n"
        "😌 發呆 15分鐘\n"
        "📖 閱讀 30頁\n"
        "🎨 創作 30分鐘\n"
        "🗒️ 三餐記錄\n"
        "💰 記帳\n\n"
        "傳「打卡」開始勾選 ✅"
    )
    push(msg)

def push_mood_checkin():
    msg = (
        "今天的你感覺到了什麼情緒呢？\n"
        "也可以跟我分享你讀到的書讓你想到了什麼；\n"
        "你的藝術創作現在進行到哪裡了？\n\n"
        "告訴我今天最感恩的三件事 🙏\n"
        "並許下一個願望 ✨ 我幫你達成\n\n"
        "（直接用文字告訴我吧）"
    )
    push(msg)

def push_meal_reminder(meal):
    icons = {"早餐": "🍳", "午餐": "🥗", "晚餐": "🍽️"}
    icon  = icons.get(meal, "🍱")
    msg   = f"{icon} {meal}吃了什麼？\n直接打給我，我幫你記錄營養 📊"
    push(msg)
    user_state[USER_ID] = {"mode": "meal", "meal": meal}

def push_breakfast():
    push_meal_reminder("早餐")

def push_lunch():
    # 只在早餐已記錄後自動觸發，否則等使用者手動
    push_meal_reminder("午餐")

def push_dinner():
    # 檢查早午餐是否補登
    ws, row_num, _ = find_today_row("飲食記錄")
    meals_today = []
    if row_num:
        ws2 = get_or_create_sheet("飲食記錄")
        all_rows = ws2.get_all_values()
        today = today_str()
        meals_today = [r[1] for r in all_rows if r and r[0] == today]

    msg = "🍽️ 晚餐吃了什麼？\n直接打給我，我幫你記錄營養 📊"
    if "早餐" not in meals_today or "午餐" not in meals_today:
        msg += "\n\n還沒記錄早午餐嗎？\n傳「早餐」或「午餐」可以補登 📝"
    push(msg)
    user_state[USER_ID] = {"mode": "meal", "meal": "晚餐"}

# ══════════════════════════════════════════
# 打卡流程
# ══════════════════════════════════════════
HABITS = [
    ("運動",   2, "🏃🏼 運動 40分鐘"),
    ("閱讀",   3, "📖 閱讀 30頁"),
    ("冥想",   4, "🧘 冥想 15分鐘"),
    ("發呆",   5, "😌 發呆 15分鐘"),
    ("創作",   6, "🎨 藝術創作 30分鐘"),
    ("記帳",   8, "💰 消費記帳"),
    ("三餐",   9, "🗒️ 三餐記錄"),
]

def start_habit_checkin(reply_token):
    user_state[USER_ID] = {"mode": "habit", "index": 0}
    send_habit_question(reply_token, 0)

def send_habit_question(reply_token, index):
    if index >= len(HABITS):
        # 創作細節
        line_bot_api.reply_message(reply_token, TextSendMessage(
            text="🎨 今天創作了什麼？\n（一句話就好，或傳「跳過」）"
        ))
        user_state[USER_ID] = {"mode": "art_detail"}
        return
    name, col, label = HABITS[index]
    line_bot_api.reply_message(reply_token, TextSendMessage(
        text=f"{label}",
        quick_reply=QuickReply(items=[
            QuickReplyButton(action=PostbackAction(label="✅ 完成", data=f"habit|{index}|1")),
            QuickReplyButton(action=PostbackAction(label="⬜ 今天沒有", data=f"habit|{index}|0")),
        ])
    ))

# ══════════════════════════════════════════
# 飲食記錄處理
# ══════════════════════════════════════════
def handle_meal_input(reply_token, meal, text):
    try:
        nutrition = estimate_nutrition(text)
        cal  = nutrition["calories"]
        pro  = nutrition["protein"]
        carb = nutrition["carbs"]
        fat  = nutrition["fat"]
        sug  = nutrition.get("suggestion", "")

        append_row("飲食記錄", [
            today_str(), meal, text,
            cal, pro, carb, fat,
            "✅" if cal  <= 1600 else "⚠️",
            "✅" if pro  >= 116  else "⚠️",
            "✅" if carb <= 180  else "⚠️",
            "✅" if fat  <= 46   else "⚠️",
        ])

        reply = (
            f"✅ {meal}已記錄\n"
            f"─────────\n"
            f"🔥 熱量：{cal} kcal\n"
            f"💪 蛋白質：{pro}g\n"
            f"🌾 碳水：{carb}g\n"
            f"🫒 脂肪：{fat}g\n"
            f"─────────\n"
            f"💡 {sug}"
        )

        # 早餐後自動跳午餐
        if meal == "早餐":
            line_bot_api.reply_message(reply_token, TextSendMessage(text=reply))
            import time; time.sleep(1)
            push_meal_reminder("午餐")
        else:
            line_bot_api.reply_message(reply_token, TextSendMessage(text=reply))
            user_state[USER_ID] = {}

    except Exception as e:
        line_bot_api.reply_message(reply_token, TextSendMessage(
            text="記錄失敗了，請再試一次 🙏"
        ))

# ══════════════════════════════════════════
# 消費記帳
# ══════════════════════════════════════════
CATEGORIES = ["餐飲", "衣物", "住居", "交通", "教育", "育樂", "其他"]

def handle_expense_input(reply_token, text):
    parts = [p.strip() for p in text.split("/")]
    if len(parts) < 2:
        line_bot_api.reply_message(reply_token, TextSendMessage(
            text="格式：金額/品項名稱/類別\n例如：120/咖啡/餐飲"
        ))
        return
    amount = parts[0]
    name   = parts[1] if len(parts) > 1 else ""
    cat    = parts[2] if len(parts) > 2 else "其他"
    append_row("消費記帳", [today_str(), amount, name, cat])
    line_bot_api.reply_message(reply_token, TextSendMessage(
        text=f"✅ 已記錄\n{amount}元｜{name}｜{cat}"
    ))

# ══════════════════════════════════════════
# Webhook 處理
# ══════════════════════════════════════════
@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers["X-Line-Signature"]
    body      = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"

@handler.add(PostbackEvent)
def handle_postback(event):
    data  = event.postback.data
    token = event.reply_token

    if data.startswith("habit|"):
        _, index_str, value = data.split("|")
        index = int(index_str)
        name, col, label = HABITS[index]
        result = "✅" if value == "1" else "⬜"
        upsert_today_daily(col, result)

        next_index = index + 1
        user_state[USER_ID] = {"mode": "habit", "index": next_index}
        send_habit_question(token, next_index)

@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    text  = event.message.text.strip()
    token = event.reply_token
    state = user_state.get(USER_ID, {})
    mode  = state.get("mode", "")

    # ── 關鍵字觸發 ──
    if text == "打卡":
        start_habit_checkin(token)
        return

    if text in ["早餐", "午餐", "晚餐"]:
        user_state[USER_ID] = {"mode": "meal", "meal": text}
        line_bot_api.reply_message(token, TextSendMessage(
            text=f"{'🍳' if text=='早餐' else '🥗' if text=='午餐' else '🍽️'} {text}吃了什麼？"
        ))
        return

    if text.startswith("記帳") or (len(text.split("/")) >= 2 and text[0].isdigit()):
        handle_expense_input(token, text.replace("記帳", "").strip())
        return

    # ── 狀態模式 ──
    if mode == "meal":
        meal = state.get("meal", "這餐")
        handle_meal_input(token, meal, text)
        return

    if mode == "art_detail":
        if text != "跳過":
            upsert_today_daily(7, text)
            append_row("藝術創作筆記", [today_str(), "✅", text])
        else:
            append_row("藝術創作筆記", [today_str(), "✅", ""])
        user_state[USER_ID] = {}
        line_bot_api.reply_message(token, TextSendMessage(
            text="✅ 打卡完成！今天也很努力了 🌟\n\n記得看看今天的心情記錄喔 💬"
        ))
        return

    if mode == "mood":
        # 儲存心情摘要
        upsert_today_daily(10, text)
        reply = gemini_mood_response(text)
        user_state[USER_ID] = {}
        line_bot_api.reply_message(token, TextSendMessage(text=f"🌿 {reply}"))
        return

    # ── 預設：心情記錄模式 ──
    if len(text) > 10:
        user_state[USER_ID] = {"mode": "mood"}
        upsert_today_daily(10, text)
        reply = gemini_mood_response(text)
        user_state[USER_ID] = {}
        line_bot_api.reply_message(token, TextSendMessage(text=f"🌿 {reply}"))
        return

    line_bot_api.reply_message(token, TextSendMessage(
        text="傳「打卡」開始今日習慣打卡 ✅\n傳「早餐」「午餐」「晚餐」記錄飲食 🍱\n傳「金額/品項/類別」記帳 💰"
    ))

# ══════════════════════════════════════════
# Cron 排程（簡易版，用 Thread）
# ══════════════════════════════════════════
import time as time_module

def scheduler():
    ensure_headers()
    while True:
        now = datetime.now(TZ)
        hm  = now.strftime("%H:%M")
        wd  = now.weekday()  # 0=Monday, 6=Sunday

        if hm == "23:00":
            push_tomorrow_schedule()
        elif hm == "14:00":
            push_breakfast()
        elif hm == "19:00":
            push_dinner()
            time_module.sleep(5)
            push_habit_checkin()
            time_module.sleep(5)
            push_mood_checkin()
        elif hm == "19:01" and wd == 6:  # 週日週回顧
            generate_weekly_review()

        time_module.sleep(60)

def generate_weekly_review():
    ws = get_or_create_sheet("每日記錄")
    rows = ws.get_all_values()
    if len(rows) < 2:
        return
    headers = rows[0]
    data    = rows[1:]
    today   = datetime.now(TZ)
    week_ago = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    week_rows = [r for r in data if r and r[0] >= week_ago]
    if not week_rows:
        return

    habit_cols = {"運動":1,"閱讀":2,"冥想":3,"發呆":4,"創作":5,"記帳":7,"三餐":8}
    rates = {}
    total_days = len(week_rows)
    for name, col in habit_cols.items():
        done = sum(1 for r in week_rows if len(r) > col and r[col] == "✅")
        rates[name] = f"{done}/{total_days}天 ({round(done/total_days*100)}%)"

    minutes = {"運動":40,"閱讀":30,"冥想":15,"發呆":15,"創作":30}
    total_min = sum(
        minutes[n] * sum(1 for r in week_rows if len(r) > c and r[c] == "✅")
        for n, c in [("運動",1),("閱讀",2),("冥想",3),("發呆",4),("創作",5)]
    )

    summary = "\n".join([f"{k}：{v}" for k, v in rates.items()])
    feedback = gemini_weekly_feedback(summary + f"\n總分鐘數：{total_min}")

    bar_msg = "📊 本週回顧來了！\n" + "─"*16 + "\n"
    for name, rate in rates.items():
        bar_msg += f"{name}｜{rate}\n"
    bar_msg += f"\n⏱️ 本週共完成 {total_min} 分鐘\n"
    bar_msg += "─"*16 + f"\n{feedback}\n\n"
    bar_msg += "📋 詳細數據在 Google Sheets 等你 👉"

    # 存進週回顧
    start_str = week_ago
    end_str   = today.strftime("%Y-%m-%d")
    week_ws   = get_or_create_sheet("每週回顧")
    week_ws.append_row([
        f"{start_str}~{end_str}", start_str, end_str,
        rates.get("運動",""), rates.get("閱讀",""), rates.get("冥想",""),
        rates.get("發呆",""), rates.get("創作",""), rates.get("記帳",""),
        rates.get("三餐",""), total_min, feedback
    ])
    push(bar_msg)

threading.Thread(target=scheduler, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
