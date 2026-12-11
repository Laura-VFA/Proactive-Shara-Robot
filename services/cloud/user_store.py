"""
Per-user storage of the robot memory.

Layout (one folder per user, so nobody has to load the history of everybody else):

  files/memory/users/<username>/
      conversations.jsonl          -> full conversation history of the user (never summarized or deleted)
      current_conversations.jsonl  -> messages not summarized yet (context for the LLM + input of the nightly summary)
      summary.json                 -> long-term memory summary of the user
  files/memory/conversations_unknown.jsonl -> conversations without user -- ONLY FOR TESTING PURPOSES --
  files/memory/summary_state.json  -> global state of the summary updater ({"last_run": "DD-MM-YYYY HH:MM"})

The conversation files are JSON Lines (one message per line): saving a conversation only appends lines at the end of
the file, it does not read and rewrite the whole history.

The list of users that have had conversations is simply the list of folders (see `list_users`).
"""

import logging
import os
import re
import threading
import unicodedata

from .utils import append_jsonl, load_json, load_jsonl, save_json, save_jsonl

logger = logging.getLogger('UserStore')
logger.setLevel(logging.DEBUG)

MEMORY_DIR = 'files/memory'
USERS_DIR = os.path.join(MEMORY_DIR, 'users')
STATE_FILE = os.path.join(MEMORY_DIR, 'summary_state.json')

CONVERSATIONS_FILE = 'conversations.jsonl'
CURRENT_CONVERSATIONS_FILE = 'current_conversations.jsonl'
SUMMARY_FILE = 'summary.json'
UNKNOWN_CONVERSATIONS_FILE = os.path.join(MEMORY_DIR, 'conversations_unknown.jsonl')

_lock = threading.RLock()  # Read-modify-write operations on the files are not interleaved
_ready = False


# ---------------------------------------------------------------------------------------------
# Names and paths
# ---------------------------------------------------------------------------------------------
def _encode_name(username):
    ''' Username -> safe folder name. Letters, digits, spaces, "_" and "-" are kept; any other character
    (like "/", "." or "%") is written as %HEX% so a username can never escape the users folder.
    Example: "María" -> "María", "a/b" -> "a%2F%b" '''
    name = str(username).strip()
    if not name:
        raise ValueError('empty username')
    return re.sub(r'[^\w \-]', lambda m: f'%{ord(m.group()):X}%', name)


def _decode_name(dirname):
    ''' Folder name -> username (inverse of _encode_name) '''
    return re.sub(r'%([0-9A-F]+)%', lambda m: chr(int(m.group(1), 16)), dirname)


def normalize_name(username):
    ''' Key to decide if two spellings are the same user: ignores case, accents and surrounding spaces.
    Example: "María", "maria" and "MARÍA " -> "maria" '''
    decomposed = unicodedata.normalize('NFKD', str(username).strip())
    return ''.join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _user_dirs():
    users_dirs = []
    if os.path.isdir(USERS_DIR):
        users_dirs = sorted(d for d in os.listdir(USERS_DIR) if os.path.isdir(os.path.join(USERS_DIR, d)))
    return users_dirs


def _match_dir(username):
    ''' Existing folder of the user, whatever the spelling ("María" vs "maria"). None if the user does not exist. '''
    key = normalize_name(username)
    return next((d for d in _user_dirs() if normalize_name(_decode_name(d)) == key), None)


def _user_path(username, filename):
    return os.path.join(USERS_DIR, _match_dir(username) or _encode_name(username), filename)


def canonical_username(username):
    ''' Spelling with which the user is already stored (if any), otherwise the given name.
    Example: "maria" -> "María" if that folder exists. '''
    _ensure_ready()
    name = str(username).strip() if username else username
    dirname = _match_dir(name) if name else None
    return _decode_name(dirname) if dirname else name


# ---------------------------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------------------------
def _ensure_ready():
    ''' Create the users folder the first time the module is used. '''
    global _ready

    if not _ready:
        with _lock:
            if not _ready:
                os.makedirs(USERS_DIR, exist_ok=True)
                _ready = True


def _write(username, filename, data):
    path = _user_path(username, filename)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    save_json(path, data)


# ---------------------------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------------------------
def list_users():
    ''' Usernames that have had at least one conversation. '''
    _ensure_ready()
    return [_decode_name(d) for d in _user_dirs() if os.path.exists(os.path.join(USERS_DIR, d, CONVERSATIONS_FILE))]


# ---------------------------------------------------------------------------------------------
# Full conversation history
# ---------------------------------------------------------------------------------------------
def append_conversations(username, messages):
    _ensure_ready()
    with _lock:
        append_jsonl(_user_path(username, CONVERSATIONS_FILE), messages)


# ---------------------------------------------------------------------------------------------
# Current conversations (not summarized yet)
# ---------------------------------------------------------------------------------------------
def load_current_conversations(username):
    _ensure_ready()
    with _lock:
        return load_jsonl(_user_path(username, CURRENT_CONVERSATIONS_FILE))


def append_current_conversations(username, messages):
    _ensure_ready()
    with _lock:
        append_jsonl(_user_path(username, CURRENT_CONVERSATIONS_FILE), messages)


def users_with_current_conversations():
    ''' Usernames that have messages waiting to be summarized. '''
    _ensure_ready()
    with _lock:
        usernames = [_decode_name(d) for d in _user_dirs()]
        return [username for username in usernames if load_jsonl(_user_path(username, CURRENT_CONVERSATIONS_FILE))]


def remove_first_current_conversations(username, count):
    ''' Remove the first `count` messages (the ones already summarized), keeping any message that arrived later. '''
    _ensure_ready()
    with _lock:
        path = _user_path(username, CURRENT_CONVERSATIONS_FILE)
        remaining = load_jsonl(path)[count:]
        if remaining:
            save_jsonl(path, remaining)
        elif os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------------------------------------
# Conversations without user -- ONLY FOR TESTING PURPOSES --
# ---------------------------------------------------------------------------------------------
def append_unknown_conversations(messages):
    _ensure_ready()
    with _lock:
        append_jsonl(UNKNOWN_CONVERSATIONS_FILE, messages)


# ---------------------------------------------------------------------------------------------
# User summary
# ---------------------------------------------------------------------------------------------
def load_summary(username, default=''):
    _ensure_ready()
    with _lock:
        summary = load_json(_user_path(username, SUMMARY_FILE), None)
    return summary if summary else default


def save_summary(username, summary):
    _ensure_ready()
    with _lock:
        _write(username, SUMMARY_FILE, summary)


# ---------------------------------------------------------------------------------------------
# Summary updater state
# ---------------------------------------------------------------------------------------------
def get_last_run():
    ''' Last summary update ("DD-MM-YYYY HH:MM") or None if it never ran. '''
    _ensure_ready()
    with _lock:
        state = load_json(STATE_FILE, {})
    return state.get('last_run') if isinstance(state, dict) else None


def set_last_run(value):
    _ensure_ready()
    with _lock:
        state = load_json(STATE_FILE, {})
        state = state if isinstance(state, dict) else {}
        state['last_run'] = value
        os.makedirs(MEMORY_DIR, exist_ok=True)
        save_json(STATE_FILE, state)
