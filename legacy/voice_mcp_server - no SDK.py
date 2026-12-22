import sys
import json
import sounddevice as sd
import numpy as np
import whisper

model = whisper.load_model("base")  # Load once globally

def record_and_transcribe():
    samplerate = 16000
    duration = 5
    print("Listening...", file=sys.stderr)
    audio = sd.rec(int(duration * samplerate), samplerate=samplerate, channels=1, dtype='float32')
    sd.wait()
    audio = np.squeeze(audio)
    result = model.transcribe(audio, fp16=False)
    return result["text"]

def handle_request(request):
    method = request.get("method")
    req_id = request.get("id")

    response = {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {}
    }

    if method == "initialize":
        response["result"]["initialize"] = {
            "protocolVersion": "2024-11-05", 
            "capabilities": {
                "supportsVoiceTranscription": True,
                "supportsTextInput": True
            },
            "serverInfo": {
                "name": "MCP Server",
                "version": "1.0.0"
            }
        }

    elif method == "tools/list":
        response["result"]["tools"] = [
            {
                "name": "voice_transcriber",
                "description": "Transcribe voice to text",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False
                },
                "categories": ["Voice"]
            }
        ]
        response["result"]["nextCursor"] = None

    elif method == "resources/list":
        response["result"]["resources"] = []

    elif method == "resources/templates/list":
        response["result"]["templates"] = []

    else:
        response["error"] = {
            "code": -32601,
            "message": f"Unknown method {method}"
        }

    return response

def main():
    all_responses = {"jsonrpc": "2.0", "id": None, "result": {}}
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        try:
            requests = json.loads(line)
            if isinstance(requests, list):
                # Store the combined results for all requests in one response
                all_responses["result"] = {}

                for request in requests:
                    response = handle_request(request)
                    # Add the result of each request into the final response
                    all_responses["result"][request["method"]] = response["result"]

                # Print the final combined response
                print(json.dumps(all_responses), flush=True)

            else:
                # Handle single request
                response = handle_request(requests)
                print("RESPONSE:", json.dumps(response), file=sys.stderr)
                print(json.dumps(response), flush=True)

        except Exception as e:
            print(json.dumps({
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32000,
                    "message": str(e)
                }
            }), flush=True)

if __name__ == "__main__":
    main()
