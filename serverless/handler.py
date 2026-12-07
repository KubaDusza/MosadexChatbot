"""Serverless port of the Mosadex pharmacy assistant (AWS Lambda + Amazon Bedrock).

The original Streamlit app (app.py, modules/) is unchanged. This handler does what modules/chat.py did for one
chat turn, with the same prompts, mock data and tools from constants.py:
  - the duck mood of the user's message (was a local PyTorch emotion model, now a short Bedrock call)
  - the assistant's answer, with the three tools: change a record field, notify the pharmacist, opening hours API
The page (index.html) keeps the chat, the records, the pharmacy text and the system prompt in the browser and
sends them with each message, like Streamlit's session state did.

Environment: MODEL (default eu.amazon.nova-lite-v1:0), MOOD_MODEL (default eu.amazon.nova-micro-v1:0),
USAGE_BUCKET and DAILY_LIMIT for a simple daily message cap.
"""

import json
import os
from datetime import datetime, timezone

import boto3

from constants import (MAIN_ICON, MOCK_PHARMACY_STORE_IDS, NAME_OF_THE_SITE, OPENING_HOURS_MOCK_PHARMACY_API_RESPONSE,
                       PHARMACY_EXAMPLE_RECORD_DATA, PHARMACY_EXAMPLE_TEXT_INFO, SLIDING_CHAT_WINDOW_SIZE,
                       SYSTEM_MESSAGE, WHOAMI)

bedrock = boto3.client("bedrock-runtime")
s3 = boto3.client("s3")
MODEL = os.environ.get("MODEL", "eu.amazon.nova-lite-v1:0")
MOOD_MODEL = os.environ.get("MOOD_MODEL", "eu.amazon.nova-micro-v1:0")
USAGE_BUCKET = os.environ.get("USAGE_BUCKET", "")
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "200"))
EMOTIONS = {'anger': '🤬', 'disgust': '🤢', 'fear': '😨', 'joy': '😀', 'neutral': '🙂', 'sadness': '😭', 'surprise': '😲'}

# The tools from modules/chat.py, in Bedrock's format.
TOOLS = [
    {"toolSpec": {"name": "manipulate_dataframe",
        "description": "Use only when asked to manipulate a record by default do not use it. Modifies a specified field in a DataFrame by setting it to a new value and provides a response to the user.",
        "inputSchema": {"json": {"type": "object", "properties": {
            "response": {"type": "string", "description": "The response to the user before the operation is performed, informing, what action is being performed, but shortly."},
            "row": {"type": "integer", "description": "The index (row number) of the DataFrame where the change is to be applied."},
            "column": {"type": "string", "description": "The name of the column in the DataFrame where the change is to be applied."},
            "new_value": {"type": "string", "description": "The new value to set for the specified field (cell) in the DataFrame. If you want to set an empty field, use \"None\" "}},
            "required": ["response", "row", "column", "new_value"]}}}},
    {"toolSpec": {"name": "notify_pharmacist",
        "description": "Sends a notification message, OR WARNING WHEN DETECTED HARMFUL MESSAGE to the pharmacist and provides a predetermined response to the user to confirm the action. User can also request to send this message",
        "inputSchema": {"json": {"type": "object", "properties": {
            "response": {"type": "string", "description": "The response to the user after the notification is sent, informing them about the action taken in a brief manner."},
            "message": {"type": "string", "description": "The message to be sent to the pharmacist. This should be clear and concise, providing all necessary information."},
            "notification_type": {"type": "string", "enum": ["warning", "info"], "description": "The type of notification to send. Can be either 'warning' for urgent matters or 'info' for informational messages."}},
            "required": ["message", "response", "notification_type"]}}}},
    {"toolSpec": {"name": "get_pharmacy_opening_hours",
        "description": "Retrieves and displays the opening hours for a specified pharmacy.",
        "inputSchema": {"json": {"type": "object", "properties": {
            "store_code": {"type": "string", "description": f"The unique identifier for the pharmacy whose opening hours are to be retrieved. For demonstration purposes, unless a valid id given, use \"GV-001\", or use this dict to find the code: {MOCK_PHARMACY_STORE_IDS} "}},
            "required": ["store_code"]}}}},
]


def respond(status, value):
    return {"statusCode": status, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(value, ensure_ascii=False)}


def under_daily_limit():
    """Count today's messages in S3; refuse once the cap is reached, so a public demo can't run up a bill."""
    if not USAGE_BUCKET:
        return True
    key = f"demo-usage/mosadex/{datetime.now(timezone.utc):%Y-%m-%d}"
    try:
        count = int(s3.get_object(Bucket=USAGE_BUCKET, Key=key)["Body"].read())
    except s3.exceptions.NoSuchKey:
        count = 0
    if count >= DAILY_LIMIT:
        return False
    s3.put_object(Bucket=USAGE_BUCKET, Key=key, Body=str(count + 1).encode())
    return True


def converse(system, messages, tools=None, model=MODEL, max_tokens=800):
    kwargs = {"modelId": model, "system": [{"text": system}], "messages": messages,
              "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0.7}}
    if tools:
        kwargs["toolConfig"] = {"tools": tools}
    return bedrock.converse(**kwargs)["output"]["message"]


def mood(text):
    """Was utils/emotion_classification.py (j-hartmann/emotion-english-distilroberta-base)."""
    answer = converse("Classify the emotion of the user's message as exactly one of: anger, disgust, fear, joy, "
                      "neutral, sadness, surprise. Answer with that one word only.",
                      [{"role": "user", "content": [{"text": text[:2000]}]}], model=MOOD_MODEL, max_tokens=5)
    word = "".join(block.get("text", "") for block in answer["content"]).strip().lower().strip(".")
    return EMOTIONS.get(word, EMOTIONS["neutral"])


def manipulate_record(records, args):
    """Was manipulate_dataframe in modules/chat.py; records are {column: [values]} like the DataFrame."""
    row, column, new_value = args.get("row"), args.get("column"), args.get("new_value")
    if isinstance(new_value, str) and new_value.strip().lower() in ["none", "null", ""]:
        new_value = None
    if column not in records:
        return {"error": "Column not found."}
    try:
        row = int(row)
    except (TypeError, ValueError):
        return {"error": "Row index out of range."}
    if row >= len(records[column]) or row < 0:
        return {"error": "Row index out of range."}
    if isinstance(records[column][row], bool) and isinstance(new_value, str):
        new_value = new_value.strip().lower() in ["true", "yes", "1"]
    elif isinstance(records[column][row], int) and isinstance(new_value, str) and new_value.strip().lstrip("-").isdigit():
        new_value = int(new_value)
    records[column][row] = new_value
    return {"success": f" succesfully changed field [{row},{column}] to {new_value}"}


def handler(event, context):
    if event["requestContext"]["http"]["method"] == "GET":
        # The page's starting state, straight from constants.py.
        return respond(200, {"name": NAME_OF_THE_SITE, "icon": MAIN_ICON, "whoami": WHOAMI,
                             "records": PHARMACY_EXAMPLE_RECORD_DATA, "text_info": PHARMACY_EXAMPLE_TEXT_INFO,
                             "store_ids": MOCK_PHARMACY_STORE_IDS, "opening_hours": OPENING_HOURS_MOCK_PHARMACY_API_RESPONSE})
    if event["requestContext"]["http"]["method"] != "POST":
        return respond(405, {"error": "POST only."})
    try:
        body = json.loads(event.get("body") or "{}")
        history = [m for m in body["messages"] if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)]
        records = body.get("records") or {}
        whoami = str(body.get("whoami") or WHOAMI)[:4000]
        text_info = str(body.get("text_info") or "")[:6000]
        if not history or history[-1]["role"] != "user" or len(json.dumps(body)) > 40000:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return respond(400, {"error": "Bad request."})
    if not under_daily_limit():
        return respond(429, {"error": "The demo has reached today's message limit. Try again tomorrow."})

    avatar = mood(history[-1]["content"])
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Same prompt as ai_message(): instructions, the two documents, then the last few messages.
    system = (SYSTEM_MESSAGE.format(ASSISTANT_IDENTITY=whoami) + f" current date and time: {now}\n"
              + "content of document fragment:\n" + text_info + "\n"
              + "content of document fragment:\n" + json.dumps(records, ensure_ascii=False) + "\n"
              + "### end of relevant documents. the next messages contain the chat history ###")
    window = history[-SLIDING_CHAT_WINDOW_SIZE:]
    while window and window[0]["role"] != "user":  # Bedrock wants the history to start with the user
        window = window[1:]
    messages = [{"role": m["role"], "content": [{"text": m["content"] or "…"}]} for m in window]

    answer = converse(system, messages, tools=TOOLS)
    reply = "".join(block.get("text", "") for block in answer["content"])
    tool = next((block["toolUse"] for block in answer["content"] if "toolUse" in block), None)
    notifications, function_call = None, None
    if tool:
        name, args = tool["name"], tool.get("input") or {}
        function_call = f"function_name: {name}, arguments: {json.dumps(args, ensure_ascii=False)}"
        if name == "manipulate_dataframe":
            notifications = manipulate_record(records, args)
            reply = args.get("response") or reply
        elif name == "notify_pharmacist":
            notifications = {args.get("notification_type", "info"): args.get("message", "")}
            reply = args.get("response") or reply
        elif name == "get_pharmacy_opening_hours":
            store_code = args.get("store_code")
            opening_hours = OPENING_HOURS_MOCK_PHARMACY_API_RESPONSE.get(store_code)
            if opening_hours is None:
                reply = f"couldn't find a store code \"{store_code}\" in the database"
            else:
                notifications = {"info": f"made a call to the API with arguments: \n \n 'store_code': '{store_code}' \n\n and got a response:\n\n {opening_hours}"}
                follow = converse(SYSTEM_MESSAGE.format(ASSISTANT_IDENTITY=whoami) + f" current date and time: {now}",
                                  messages + [{"role": "assistant", "content": [{"text": "Let me check the opening hours."}]},
                                              {"role": "user", "content": [{"text": f"### give the opening hours to the user given this data: {opening_hours}"}]}])
                reply = "".join(block.get("text", "") for block in follow["content"])
    return respond(200, {"reply": reply, "avatar": avatar, "assistant_avatar": MAIN_ICON,
                         "function_call": function_call, "notifications": notifications, "records": records})
