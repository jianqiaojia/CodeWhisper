from mcp.server.fastmcp import FastMCP
import sounddevice as sd
import numpy as np
import whisper
import pyttsx3
import logging

model = None
mcp = FastMCP("voice-tools")

def initialize_log():
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)  # You can change this to DEBUG/INFO/WARNING/ERROR as needed

    # Remove ALL handlers (especially StreamHandler for console)
    logger.handlers.clear()

    # Add a FileHandler that writes to a log file
    fh = logging.FileHandler("mcp_server11.log", encoding="utf-8")
    fh.setLevel(logging.INFO)  # Match logger level or set independently

    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    fh.setFormatter(formatter)

    logger.addHandler(fh)

# Lazy load whisper
def initialize_model():
    global model
    if model is None:
        logging.info("Loading Whisper model...")
        model = whisper.load_model("base")
        logging.info("Whisper model loaded.")
        
# Lazy load TTS engine
engine = None
def initialize_tts():
    global engine
    if engine is None:
        engine = pyttsx3.init()

@mcp.tool()
def transcribe_voice() -> str:
    """Record audio and transcribe to text using Whisper."""
    initialize_model()
    initialize_tts()
    
    # Use TTS to notify user that recording is about to start
    engine.say("Start recording")
    engine.runAndWait()
    
    samplerate = 16000
    duration = 5
    logging.info("Listening...")
    audio = sd.rec(int(duration * samplerate), samplerate=samplerate, channels=1, dtype='float32')
    sd.wait()
    audio = np.squeeze(audio)
    result = model.transcribe(audio, fp16=False)
    
    engine.say("End recording")
    engine.runAndWait()
    
    return result["text"]
    
@mcp.tool()
def speak_text(text: str) -> str:
    """Speak the provided text out loud."""
    initialize_tts()
    engine.say(text)
    engine.runAndWait()
    return f"Spoken: {text}"

@mcp.resource("voice://greeting/{keyword}")
def voice_greeting(keyword: str) -> str:
    """Return a greeting message based on the provided keyword."""
    return f"👋 Hello from voice tools! You said: {keyword}"

if __name__ == "__main__":
    initialize_log()
    mcp.run()
