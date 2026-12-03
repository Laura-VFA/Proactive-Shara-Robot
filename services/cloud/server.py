import logging
import time
from dataclasses import dataclass

from .google_api import speech_to_text, text_to_speech, compose_streaming_fallback_speech_to_text
from .conversation_manager_openai_api import generate_response, load_conversation_history, save_conversation_history, clear_conversation_history

logger = logging.getLogger('Server')
logger.setLevel(logging.DEBUG)


@dataclass
class Request:
    audio: str = b''
    text: str = None
    username: str = None
    proactive_question: str = ''

@dataclass
class Response:
    request: Request
    audio: str
    action: str
    username: str
    continue_conversation: bool
    robot_mood: str = 'neutral'
    text: str = None


def _build_context_variables(request: Request):
    ''' Build context variables from the request object. This function extracts relevant information from the request and returns a dictionary of context variables that can be used for generating responses.'''
    return {
        'username': request.username,
        'proactive_question': request.proactive_question,
    }


def _generate_llm_response(input_text: str, context_variables: dict):
    ''' Generate LLM response using the input text and context variables. This function calls the generate_response function to obtain the text response and robot context, and logs the time taken for the response generation.'''
    start_time = time.time()
    text_response, robot_context = generate_response(input_text, context_variables)
    logger.info(f'LLM response generated in {time.time() - start_time:.2f} seconds')
    logger.info(f'Response text :: {text_response}')
    logger.info(f'Response context :: {robot_context}')

    return text_response, robot_context


def _build_tts_response(request: Request, text_response: str, robot_context: dict):
    ''' Build the TTS response object. This function takes the request dataclass, the generated text response, and the robot context, and returns a Response object containing the audio response and relevant context information.'''
    start_time = time.time()
    audio_response = text_to_speech(text_response)
    logger.info(f"TTS result obtained (response generated in {time.time() - start_time:.2f} seconds)")

    return Response(
        request,
        audio_response,
        robot_context.get('action', None),
        robot_context.get('username', None),
        bool(robot_context.get('continue', '')),
        robot_context['robot_mood'] if 'robot_mood' in robot_context and robot_context['robot_mood'] else 'neutral',
        text_response
    )


def query(request: Request):
    """
    Perform query STT + LLM + TTS
    
    Args:
        request (Request): The user request containing audio and context information.

    Returns:
        Response: The response object containing audio and context information.
    """
    # STT
    start_time = time.time()
    request.text = speech_to_text(request.audio)
    logger.info(f"STT result ({time.time() - start_time:.2f} seconds) :: '{request.text}'")
    
    if not request.text:
        logger.warning('STT returned an empty transcript, query discarded')
        return None

    # Set context variables
    context_variables = _build_context_variables(request)
    logger.info(f'Query context :: {context_variables}')

    # Generate the response
    text_response, robot_context = _generate_llm_response(request.text, context_variables)

    # Check if LLM response text robot is empty
    if not text_response:
        logger.warning('LLM returned an empty text response, nothing to say')
        return None

    # TTS + response object
    return _build_tts_response(request, text_response, robot_context)

def query_with_text(request: Request):
    """Process query with text already transcribed LLM + TTS"""
    if not request.text:
        logger.warning('Empty text in query_with_text, query discarded')
        return None

    logger.info(f"Processing query with streaming STT text: '{request.text}'")

    # Set context variables
    context_variables = _build_context_variables(request)
    logger.info(f'Query context :: {context_variables}')

    # Generate the response
    text_response, robot_context = _generate_llm_response(request.text, context_variables)

    # Check if LLM response text robot is empty
    if not text_response:
        logger.warning('LLM returned an empty text response, nothing to say')
        return None

    # TTS + response object
    return _build_tts_response(request, text_response, robot_context)


def streaming_stt(audio_generator):
    """
    Perform only streaming STT
    This is used to get the transcript quickly while maintaining proper state synchronization
    
    Args:
        audio_generator: Generator that yields audio chunks from the microphone
        
    Returns:
        str: Transcript from streaming STT, or empty string if no speech detected
    """
    transcript, silence_detection_time = compose_streaming_fallback_speech_to_text(audio_generator)
    
    if silence_detection_time is not None:
        logger.info(f"Streaming STT result (silence detection: {silence_detection_time:.3f} seconds) :: '{transcript}'")
    else:
        logger.info(f"Streaming STT result (no final result) :: '{transcript}'")
    
    return transcript


def proactive_query(request: Request):
    # Same as query but with empty input_text and without STT
    # Set context variables
    context_variables = _build_context_variables(request)
    logger.info(f'Query context :: {context_variables}')

    # Generate the response
    text_response, robot_context = _generate_llm_response('', context_variables) # Empty input_text since it's a proactive question

    if not text_response:
        logger.warning('LLM returned an empty text response for a proactive question')

    # TTS + response object
    return _build_tts_response(request, text_response, robot_context)

def load_conversation_db(username):
    # Load conversation history for the user
    load_conversation_history(username)

    logger.info(f'Conversation history of {username} loaded')

def dump_conversation_db(username):
    # Dump conversation history for the user, update database
    save_conversation_history(username)
    clear_conversation_history() # Clear conversation history in-RAM

    logger.info(f'Conversation history of {username} updated to file database')
