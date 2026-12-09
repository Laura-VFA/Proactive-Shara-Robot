import json
import logging
from datetime import datetime
from threading import Lock

from openai import OpenAI

from .utils import load_json, save_json


logger = logging.getLogger('ConversationManager')
logger.setLevel(logging.DEBUG)

client = OpenAI()
conversation_state_lock = Lock() # Lock to ensure thread-safe access to conversation state variables

DEFAULT_PROMPT_FILE = "files/shara_prompt.txt"
DEFAULT_TOOLS_FILE = "files/tools_config.json"
DEFAULT_SUMMARIES_FILE = "files/memory/users_summaries.json"
DEFAULT_CURRENT_CONVERSATIONS_FILE = "files/memory/current_conversations_db.json"
DEFAULT_FULL_CONVERSATIONS_FILE = "files/memory/conversations_db.json"
DEFAULT_UNKNOWN_CONVERSATIONS_FILE = "files/memory/conversations_unknown_db.json"

prev_current_conversations = []  # Persisted context loaded for the active known user.
current_conversation = []  # In-memory messages for the active conversation to be dumped later.
user_summary = ""  # User profile summary loaded for the active known user.


# Load prompt from file
def load_prompt(filename=DEFAULT_PROMPT_FILE):
    with open(filename, "r", encoding="utf-8") as file:
        return file.read().strip()


# Load function tools from file
def load_tools(filename=DEFAULT_TOOLS_FILE):
    with open(filename, "r", encoding="utf-8") as file:
        return json.load(file)


def load_user_summary(username, filename=DEFAULT_SUMMARIES_FILE):
    summary = ""

    if username:
        summaries = load_json(filename, {})
        summary = summaries.get("users", {}).get(username, "")

    return summary


def load_current_conversations_db(username, filename=DEFAULT_CURRENT_CONVERSATIONS_FILE):
    previous_current_conversations = []

    if username:
        current_conversations_dict = load_json(filename, {})
        previous_current_conversations = current_conversations_dict.get(username, [])

    return previous_current_conversations


def save_current_conversations_db(username, conversation_messages, filename=DEFAULT_CURRENT_CONVERSATIONS_FILE):
    if username and conversation_messages:
        # Update current conversations context with new messages for the user.
        current_conversations_dict = load_json(filename, {})
        current_conversations_dict.setdefault(username, []).extend(conversation_messages)
        save_json(filename, current_conversations_dict)


# Load context history (consisting of user summary and current conversations)
def load_conversation_history(username, filename=DEFAULT_FULL_CONVERSATIONS_FILE):
    global prev_current_conversations, user_summary

    with conversation_state_lock:
        if username:
            # Context history is loaded from current conversations plus profile summary.
            user_summary = load_user_summary(username)
            prev_current_conversations = load_current_conversations_db(username)
            logger.info(f"Loaded context for {username}: {len(prev_current_conversations)} previous messages, summary {'found' if user_summary else 'not found'}")

        else:
            logger.debug("No username provided, starting without conversation history")
            user_summary = ""
            prev_current_conversations = []


# Save conversation messages to full db and current-context db (or unknown db).
def save_conversation_history(
    username,
    filename=DEFAULT_FULL_CONVERSATIONS_FILE,
    current_conversations_filename=DEFAULT_CURRENT_CONVERSATIONS_FILE,
    unknown_filename=DEFAULT_UNKNOWN_CONVERSATIONS_FILE,
):
    with conversation_state_lock:
        if current_conversation:  # Save only if there are messages to persist
            if username:  # Save conversation history only if username is provided
                full_conversations_dict = load_json(filename, {})

                # Update conversation history
                full_conversations_dict.setdefault(username, []).extend(current_conversation)

                # Save conversation history to file (full conversation database)
                save_json(filename, full_conversations_dict)

                # Save/update current conversations database for contextual memory
                save_current_conversations_db(username, current_conversation, filename=current_conversations_filename)
                logger.info(f"Saved {len(current_conversation)} messages for {username}")

            else:  # Save conversation history to unknown user database. -- ONLY FOR TESTING PURPOSES --
                conversation = load_json(unknown_filename, [])

                conversation.extend(current_conversation)
                save_json(unknown_filename, conversation)
                logger.info(f"Saved {len(current_conversation)} messages to unknown users database")


# Clear conversation history in-RAM (temporal context conversation)
def clear_conversation_history():
    with conversation_state_lock:
        prev_current_conversations.clear()
        current_conversation.clear()


shara_prompt = load_prompt()
tools = load_tools()


def handle_tool_call(tool_call, context_data):
    """Tool (functions) calling handler. Process tool calls and return the result and robot action if needed."""

    tool_name = tool_call.function.name
    args = json.loads(tool_call.function.arguments)

    logger.info(f"Tool call '{tool_name}' :: {args}")

    result = ""
    robot_action = {}

    if tool_name == "record_face" and context_data.get("proactive_question") == "who_are_you_response":
        username = args.get("username", "Desconocido")
        if username != "Desconocido":
            result = "True"
            robot_action = {"action": "record_face", "username": args["username"]}
        else:
            result = "False"
            logger.warning("record_face tool called with unknown username")

    elif tool_name == "set_username":
        username = args.get("username", "Desconocido")
        if username != "Desconocido":
            result = "True"
            robot_action = {"action": "set_username", "username": args["username"]}
        else:
            result = "False"
            logger.warning("set_username tool called with unknown username")

    else:
        logger.warning(f"Tool call '{tool_name}' ignored (unknown tool or invalid context)")

    return result, robot_action


def build_messages(input_text, context_data):
    """Build messages with conversation history."""

    messages = [{"role": "developer", "content": shara_prompt}]

    # Inject user summary as high-priority context when available.
    if user_summary:
        messages.append({"role": "developer", "content": f"Memoria del usuario: {json.dumps(user_summary, ensure_ascii=False)}"})

    messages += prev_current_conversations + current_conversation  # include current contextual conversations
    user_message = {
        "role": "user",
        "content": json.dumps(
            {
                **context_data,
                "user_input": input_text,
                "timestamp": datetime.now().strftime("%d-%m-%Y %H:%M"),
            },
            ensure_ascii=False,
        ),
    }

    messages.append(user_message)
    current_conversation.append(user_message)

    return messages


def get_tools_for_context(context_data):
    """Return tools to use based on context data."""
    # Filter who_are_you proactive question (avoid unnecessary record_face tool)
    pq = context_data.get("proactive_question", None)
    tools_to_use = []

    if pq == "who_are_you_response":
        tools_to_use = [t for t in tools if t["function"]["name"] == "record_face"]

    elif pq == "casual_ask_known_username":
        tools_to_use = [t for t in tools if t["function"]["name"] == "set_username"]

    return tools_to_use


def _create_completion(completion_args):
    try:
        return client.chat.completions.create(**completion_args)
    except Exception as e:
        logger.error(f"OpenAI chat completion request failed :: {e}")
        raise


def generate_response(input_text, context_data=None):
    """Generate response from user input, context data, and conversation history."""

    if context_data is None:
        context_data = {}

    with conversation_state_lock:
        messages = build_messages(input_text, context_data)
        tools_to_use = get_tools_for_context(context_data)

    completion_args = {
        "model": "gpt-6-luna", 
        "response_format": {"type": "json_object"},
        "store": True,
        "reasoning_effort": "low", # TODO check if medium better
        "messages": messages,
    }
    if tools_to_use:  # Only add 'tools' if there are tools available
        completion_args["tools"] = tools_to_use
        completion_args["reasoning_effort"] = "none" # gpt-6 does not allow reasoning with tool calls

    robot_action = {}
    response = _create_completion(completion_args)

    if response.choices[0].message.tool_calls:
        tool_call = response.choices[0].message.tool_calls[0]
        result, robot_action = handle_tool_call(tool_call, context_data)

        messages.append(response.choices[0].message)  # append model's function call message
        messages.append(  # append result message
            {
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": result,
            }
        )

        response = _create_completion(completion_args)

    # Extract response text from OpenAI response
    response_text = response.choices[0].message.content

    with conversation_state_lock:
        # Add response to conversation history
        current_conversation.append({"role": "assistant", "content": response_text})

    try:
        robot_context = json.loads(response_text)
    except json.JSONDecodeError:
        logger.error(f"LLM response is not valid JSON :: {response_text}")
        robot_context = {}

    response_text = robot_context.pop("response", "").translate(str.maketrans("'", '"', "*_#"))
    robot_context = robot_context | robot_action

    return response_text, robot_context
