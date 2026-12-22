import subprocess
import sys
import threading
import datetime

LOG_FILE = "mcp_traffic.log"
VOICE_MCP_PATH = "D:\\0.dev\\CodeWhisper\\voice_mcp_server.py"
PYTHON_PATH = "D:\\0.dev\\CodeWhisper\\venv\\Scripts\\python.exe"

def log_message(prefix, message):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {prefix}: {message}\n")

def forward_stream(input_stream, output_stream, prefix):
    while True:
        line = input_stream.readline()
        if not line:
            break
        decoded = line.decode('utf-8', errors='replace').rstrip()
        log_message(prefix, decoded)
        output_stream.write(line)
        output_stream.flush()

def main():
    process = subprocess.Popen(
        [PYTHON_PATH, VOICE_MCP_PATH],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT
    )

    # 转发 stdout 到 MCP client，同时记录日志
    threading.Thread(target=forward_stream, args=(process.stdout, sys.stdout.buffer, "server"), daemon=True).start()

    # 读取来自 MCP client 的输入，转发给 server
    try:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            decoded = line.decode('utf-8', errors='replace').rstrip()
            log_message("client", decoded)
            process.stdin.write(line)
            process.stdin.flush()
    except KeyboardInterrupt:
        pass
    finally:
        process.terminate()

if __name__ == "__main__":
    main()
