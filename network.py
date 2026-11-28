"""CheckMate networking layer: TCP server (the game authority) and client connection.

Run a dedicated server on any machine:

    python network.py                 # listens on 0.0.0.0:1234
    python network.py --port 5000

...or just press "Host Game" in the UI, which launches this same server as a background
process on the host's machine and connects to it like any other client.

Protocol
--------
Newline-delimited JSON: every message is one JSON object on a single line, terminated by
"\\n".  TCP is a byte stream with no message boundaries, so MessageReader buffers incoming
bytes and only hands out complete lines.

Client -> Server
    {"type": "move", "move": {start_row, start_col, end_row, end_col, promotion_type, ...}}

Server -> Client
    {"type": "welcome", "color": "White" | "Black"}      sent on connect (colour assignment)
    {"type": "waiting"}                                  you are connected, no opponent yet
    {"type": "start",   "color": ..., "turn": "White"}   both players are in, game begins
    {"type": "move",    "move": {...}, "turn": ...}      a VALIDATED move; sent to BOTH players
    {"type": "error",   "message": "..."}                request rejected (connection stays open)
    {"type": "game_over", "result": "checkmate" | "stalemate" | "disconnect",
                          "winner": "White" | "Black" | null}

The server owns the one true board.  Clients never apply their own move directly: they send
it, and every client (including the sender) applies the "move" message the server broadcasts.
"""
from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Dict, Optional

from engine import BLACK, WHITE, ChessBoard, GameStateManager, Move, Pawn

DEFAULT_PORT = 1234
MAX_LINE_BYTES = 64 * 1024      # a legitimate message is ~200 bytes; anything this big is garbage
CONNECT_TIMEOUT = 10.0          # seconds to wait when connecting to a server
READY_LINE = "READY"            # printed by a --announce-ready server once it is listening

log = logging.getLogger("checkmate.network")


class ConnectionClosed(Exception):
    """The peer closed the connection (or it broke)."""


class FrameTooLarge(Exception):
    """A single line grew past MAX_LINE_BYTES without a newline."""


class ProtocolError(Exception):
    """A complete line arrived but was not a valid message."""


# --------------------------------------------------------------------------
# Framing helpers (shared by server and client)
# --------------------------------------------------------------------------
def encode(message: dict) -> bytes:
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def decode(line: bytes) -> dict:
    try:
        message = json.loads(line.decode("utf-8"))
    except ValueError as exc:                    # covers UnicodeDecodeError and JSONDecodeError
        raise ProtocolError("Malformed message: not valid JSON.") from exc
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ProtocolError('Malformed message: expected a JSON object with a "type" field.')
    return message


class MessageReader:
    """Turns a TCP byte stream back into whole newline-terminated messages."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buffer = b""

    def read_line(self) -> bytes:
        while True:
            end = self._buffer.find(b"\n")
            if end != -1:
                line, self._buffer = self._buffer[:end], self._buffer[end + 1:]
                if line.strip():                 # ignore blank lines
                    return line
                continue
            if len(self._buffer) > MAX_LINE_BYTES:
                raise FrameTooLarge()
            try:
                chunk = self._sock.recv(4096)
            except OSError as exc:
                raise ConnectionClosed() from exc
            if not chunk:
                raise ConnectionClosed()
            self._buffer += chunk

    def read_message(self) -> dict:
        return decode(self.read_line())


def _enable_keepalive(sock: socket.socket) -> None:
    """Let the OS notice dead peers (cable pulled, laptop closed) instead of hanging forever."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if hasattr(socket, "TCP_KEEPIDLE"):      # Linux; other platforms use OS defaults
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


def _strict_int(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected an integer")
    return value


def other_color(color: str) -> str:
    return BLACK if color == WHITE else WHITE


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------
class _Player:
    def __init__(self, sock: socket.socket, addr, color: str):
        self.sock = sock
        self.addr = addr
        self.color = color
        self.reader = MessageReader(sock)
        self._send_lock = threading.Lock()

    @property
    def name(self) -> str:
        return f"{self.color}@{self.addr[0]}:{self.addr[1]}"

    def send(self, message: dict) -> bool:
        try:
            with self._send_lock:
                self.sock.sendall(encode(message))
            return True
        except OSError:
            return False

    def close(self) -> None:
        for action in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                action()
            except OSError:
                pass


class ChessServer:
    """Pairs two clients into one game and validates every move with the engine.

    The engine keeps its state in class-level globals, so one server process runs one game
    at a time.  When a game ends (or a player leaves) the server resets and takes new players.
    One lock guards all shared state; each client has its own reader thread.
    """

    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT):
        self.host = host
        self.port = port
        self._lock = threading.RLock()
        self._players: Dict[str, _Player] = {}
        self._playing = False
        self._checkmate_winner: Optional[str] = None
        self._listener: Optional[socket.socket] = None

    # The engine reports checkmate by calling GameStateManager.active_gui.checkmate_popup(),
    # so the server registers itself there and just records who won.
    def checkmate_popup(self, winner_color: str) -> None:
        self._checkmate_winner = winner_color

    def serve_forever(self, on_ready=None) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":      # on Windows SO_REUSEADDR would let two servers share a port
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((self.host, self.port))
        listener.listen(5)
        self._listener = listener
        log.info("Server listening on %s:%d", self.host, self.port)
        if on_ready:
            on_ready()
        try:
            while True:
                conn, addr = listener.accept()
                self._on_connect(conn, addr)
        finally:
            listener.close()

    # --- connections --------------------------------------------------------
    def _on_connect(self, conn: socket.socket, addr) -> None:
        _enable_keepalive(conn)
        with self._lock:
            if len(self._players) >= 2:
                log.info("Rejected %s: server is full", addr)
                try:
                    conn.sendall(encode({"type": "error", "message": "Server is full."}))
                except OSError:
                    pass
                conn.close()
                return

            color = WHITE if WHITE not in self._players else BLACK
            player = _Player(conn, addr, color)
            self._players[color] = player
            log.info("%s connected", player.name)
            player.send({"type": "welcome", "color": color})
            if len(self._players) == 2:
                self._start_game()
            else:
                player.send({"type": "waiting"})

        threading.Thread(target=self._client_loop, args=(player,), daemon=True).start()

    def _client_loop(self, player: _Player) -> None:
        try:
            while True:
                try:
                    line = player.reader.read_line()
                except FrameTooLarge:
                    log.warning("%s sent an oversized message; disconnecting", player.name)
                    break
                except ConnectionClosed:
                    break
                try:
                    message = decode(line)
                except ProtocolError as exc:
                    log.warning("%s: %s", player.name, exc)
                    player.send({"type": "error", "message": str(exc)})
                    continue
                self._handle_message(player, message)
        finally:
            self._on_disconnect(player)

    def _on_disconnect(self, player: _Player) -> None:
        with self._lock:
            if self._players.get(player.color) is not player:
                player.close()          # game already ended and this player was cleared out
                return
            log.info("%s disconnected", player.name)
            del self._players[player.color]
            player.close()
            if self._playing:
                winner = other_color(player.color)
                self._end_game({"type": "game_over", "result": "disconnect", "winner": winner})

    # --- game flow ----------------------------------------------------------
    def _start_game(self) -> None:
        GameStateManager.reset()
        GameStateManager.active_gui = self
        self._playing = True
        self._checkmate_winner = None
        log.info("Game started")
        for p in self._players.values():
            p.send({"type": "start", "color": p.color, "turn": GameStateManager.turn})

    def _end_game(self, final_message: Optional[dict]) -> None:
        """Tell whoever is left, close everything and return to the 'waiting for players' state."""
        with self._lock:
            for p in list(self._players.values()):
                if final_message:
                    p.send(final_message)
                p.close()
            self._players.clear()
            self._playing = False
            GameStateManager.active_gui = None
            log.info("Game ended: %s", final_message)

    def _error(self, player: _Player, text: str) -> None:
        log.info("%s: rejected (%s)", player.name, text)
        player.send({"type": "error", "message": text})

    def _handle_message(self, player: _Player, message: dict) -> None:
        with self._lock:
            if self._players.get(player.color) is not player:
                return                  # stale message from a finished game
            if message["type"] == "move":
                self._handle_move(player, message)
            else:
                self._error(player, f'Unknown message type "{message["type"]}".')

    def _handle_move(self, player: _Player, message: dict) -> None:
        if not self._playing:
            return self._error(player, "The game has not started yet - waiting for an opponent.")
        if GameStateManager.turn != player.color:
            return self._error(player, "It is not your turn.")

        try:
            raw = message["move"]
            sr, sc, er, ec = (_strict_int(raw[k]) for k in
                              ("start_row", "start_col", "end_row", "end_col"))
            promotion = _strict_int(raw.get("promotion_type", 0))
        except (KeyError, TypeError, ValueError, AttributeError):
            return self._error(player, "Malformed move.")

        # Build a fresh Move from the coordinates only: the colour comes from the connection
        # and the special-move flags are decided by the engine, never trusted from the client.
        move = Move(sr, sc, er, ec, player.color)
        if not move.check_valid_move():
            return self._error(player, "Illegal move.")

        piece = ChessBoard.get_square(sr, sc).piece
        if isinstance(piece, Pawn) and er in (0, 7):
            move.promotion_type = promotion if promotion in (1, 2, 3, 4) else 1   # default Queen

        self._checkmate_winner = None
        move.execute_move()
        GameStateManager.switch_turn()
        log.info("%s moved (%d,%d)->(%d,%d)", player.name, sr, sc, er, ec)

        update = {"type": "move", "move": move.to_dict(), "turn": GameStateManager.turn}
        for p in list(self._players.values()):
            p.send(update)

        if self._checkmate_winner:
            self._end_game({"type": "game_over", "result": "checkmate",
                            "winner": self._checkmate_winner})
        elif GameStateManager.is_stalemate(GameStateManager.turn):
            self._end_game({"type": "game_over", "result": "stalemate", "winner": None})


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------
class NetworkManager:
    """Client side connection used by the UI.

    start_as_host / start_as_guest block until the game starts and return True if this
    player is White.  Call them from a worker thread, not the Tk thread.
    """

    def __init__(self):
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[MessageReader] = None
        self._send_lock = threading.Lock()
        self._server_proc: Optional[subprocess.Popen] = None
        self.color: Optional[str] = None
        atexit.register(self.close)

    # --- connecting ---------------------------------------------------------
    def start_as_host(self, port: int = DEFAULT_PORT) -> bool:
        """Launch a server on this machine, then join it like any other client."""
        self._launch_server(port)
        return self._connect("127.0.0.1", port)

    def start_as_guest(self, host: str, port: int = DEFAULT_PORT) -> bool:
        return self._connect(host, port)

    def _launch_server(self, port: int) -> None:
        # A separate process, because the engine's board is global state: a server sharing a
        # process with this client would be playing on the same board as the UI.
        script = Path(__file__).resolve()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script), "--port", str(port), "--announce-ready"],
            stdout=subprocess.PIPE, text=True, cwd=str(script.parent))
        first_line = proc.stdout.readline().strip()
        if first_line != READY_LINE:
            proc.kill()
            raise OSError(f"The server could not start on port {port} (already in use?).")
        self._server_proc = proc

        def drain():                     # keep the pipe empty so the server never blocks on print()
            for line in proc.stdout:
                print("[server]", line.rstrip())
        threading.Thread(target=drain, daemon=True).start()

    def _connect(self, host: str, port: int) -> bool:
        try:
            sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
            sock.settimeout(None)
            _enable_keepalive(sock)
            self._sock = sock
            self._reader = MessageReader(sock)
            while True:                  # wait for the server to say the game has begun
                message = self._reader.read_message()
                kind = message["type"]
                if kind == "welcome":
                    self.color = message.get("color")
                elif kind == "start":
                    self.color = message.get("color", self.color)
                    return self.color == WHITE
                elif kind == "error":
                    raise ConnectionError(message.get("message", "The server refused the connection."))
                # "waiting": keep waiting for an opponent
        except BaseException:
            self.close()
            raise

    # --- playing ------------------------------------------------------------
    def send_move(self, move: Move) -> None:
        self._send({"type": "move", "move": move.to_dict()})

    def _send(self, message: dict) -> None:
        if self._sock is None:
            raise ConnectionClosed()
        with self._send_lock:
            self._sock.sendall(encode(message))

    def receive(self) -> dict:
        """Block until the next server message arrives (raises ConnectionClosed if it drops)."""
        if self._reader is None:
            raise ConnectionClosed()
        return self._reader.read_message()

    def close(self) -> None:
        sock, self._sock, self._reader = self._sock, None, None
        if sock is not None:
            for action in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                try:
                    action()
                except OSError:
                    pass
        proc, self._server_proc = self._server_proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


def get_local_ip() -> str:
    """Best-guess LAN address to tell a friend (no packets are actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# --------------------------------------------------------------------------
# Entry point: python network.py  -> run a standalone server
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="CheckMate chess server")
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on (default: all)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--announce-ready", action="store_true",
                        help="print READY on stdout once listening (used by the UI's Host button)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    server = ChessServer(args.host, args.port)
    announce = (lambda: print(READY_LINE, flush=True)) if args.announce_ready else None
    try:
        server.serve_forever(on_ready=announce)
    except OSError as exc:
        log.error("Could not listen on %s:%d - %s", args.host, args.port, exc)
        return 1
    except KeyboardInterrupt:
        log.info("Server stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
