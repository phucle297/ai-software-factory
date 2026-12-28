"""Copy bytes between standard streams and the harness socket. Started by a native CLI."""
import os
import socket
import sys
import threading


def receive(connection):
    try:
        while data := connection.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    except OSError:
        pass
    os._exit(0)  # The harness ended the session. A blocked read of standard input must not hold it open.


if __name__ == "__main__":
    server = socket.socket(socket.AF_UNIX)
    try:
        server.connect(sys.argv[1])
    except OSError as failure:
        sys.exit(f"checks are not available: {failure.strerror}")
    receiver = threading.Thread(target=receive, args=(server,))
    receiver.start()
    try:
        while block := os.read(0, 65536):
            server.sendall(block)
        server.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    receiver.join(2)  # Deliver finished replies. A running gate must not outlive the CLI that asked for it.
    os._exit(0)
