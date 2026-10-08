import json
import logging

from openai import OpenAI


client = OpenAI()
logger = logging.getLogger("UserSummaryUpdater")


def summarize_user_profile(username, previous_summary, current_messages):
    payload = {
        "username": username,
        "previous_summary": previous_summary,
        "current_messages": current_messages,
    }

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        temperature=0.2,
        top_p=1,
        messages=[
            {
                "role": "developer",
                "content": (
                    "Genera un resumen de perfil del usuario en espanol. "
                    "Debe ser conciso, util para conversaciones futuras y sin inventar datos. "
                    "Devuelve SOLO JSON valido con la clave: summary."
                ),
            },
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
    )

    updated_summary = previous_summary

    try:
        summary_json = json.loads(response.choices[0].message.content)
        updated_summary = summary_json.get("summary", previous_summary)
    except (json.JSONDecodeError, KeyError, TypeError):
        logger.error(f"Invalid JSON response from OpenAI for user {username}. Returning previous summary.")
        updated_summary = previous_summary

    return updated_summary
