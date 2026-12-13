# CheckMate (Python Port)

**Group:** 7  
**Team members:** Alby Garcia-Jimenez, Nicholas Tran, and Khush Patel

## Project

CheckMate is a two-player network chess game written in Python. One player hosts a game, the other joins by IP address, and they play on a Tkinter board. A TCP server acts as the single authority on the game: it validates every move with the chess engine, enforces turn order, detects checkmate and stalemate, and broadcasts each accepted move to both players.

The project is a Python port of an earlier Java version (`Square`, `Piece`, `ChessBoard`, `Move`, `GameStateManager`, `ConnectionUI`, `GUI`). Class and method names follow the original where it made sense.

## Features

* Online two-player chess over TCP (host on one machine, join from another on the same network).
* Full move rules: every piece, captures, castling, en passant, and pawn promotion.
* Check handling: you cannot move into check, leave your king in check, or move a pinned piece off its line.
* Game end detection: checkmate, stalemate, and a win when the opponent disconnects.
* Server-authoritative design: clients never change their own board directly, so both boards always match the server.
* Tkinter board with a connection screen, piece images (with text-glyph fallback), selection highlight, and a turn indicator in the window title.

## Module structure

| Original (Java) | Python file | Role |
| :--- | :--- | :--- |
| Square, Piece, Pawn, Rook, Knight, Bishop, Queen, King, ChessBoard, Move, GameStateManager | `engine.py` | Rules, board state, move validation, check/checkmate/stalemate |
| NetworkManager (plus the new game server) | `network.py` | Wire protocol, `ChessServer`, and the client-side `NetworkManager` |
| ConnectionUI, GUI | `ui.py` | Connection screen and game window |
| CheckMate (main) | `main.py` | Program entry point |

`ui.py` also has its own `__main__` block, so `python ui.py` launches the same connection screen.

## Architecture

```
  Player A (host machine)                              Player B
 ┌───────────────────────────┐                  ┌───────────────────┐
 │ ui.py  (Tkinter)          │                  │ ui.py  (Tkinter)  │
 │ network.NetworkManager    │                  │ NetworkManager    │
 └─────────────┬─────────────┘                  └─────────┬─────────┘
               │ TCP, newline-delimited JSON               │
               ▼                                           │
 ┌───────────────────────────┐ ◄─────────────────────────────┘
 │ network.ChessServer       │   separate process, started by the
 │ engine.py (the real board)│   "Host Game" button (or run alone)
 └───────────────────────────┘
```

Why the server is a separate process: the engine keeps its board and game flags in class-level state, so only one game can live in a process. If the host's UI and the server shared a process, they would be editing the same board. "Host Game" therefore launches `network.py` as a subprocess and connects to it like any other client. The subprocess is terminated when the host's client closes.

### Move flow

1. The player clicks a piece, then a destination square.
2. The UI runs a quick local `check_valid_move()` so obviously illegal clicks get instant feedback. If the move is a pawn reaching the back rank, a promotion dialog opens.
3. The UI sends the move to the server and waits (it does **not** touch its own board).
4. The server re-validates the move from scratch, applies it to its board, flips the turn, and sends a `move` message to **both** players.
5. Each client applies the broadcast move, redraws, and updates whose turn it is.
6. If the move ends the game, the server follows up with `game_over` and closes the connections.

## Network protocol

Every message is a single JSON object on one line, terminated by `\n`. TCP is a byte stream with no message boundaries, so `MessageReader` buffers incoming bytes and only returns complete lines. Lines over 64 KB are treated as garbage and the connection is dropped.

**Client → server**

| Message | Fields |
| :--- | :--- |
| `move` | `move`: `start_row`, `start_col`, `end_row`, `end_col`, `promotion_type` |

**Server → client**

| Message | Meaning |
| :--- | :--- |
| `welcome` (`color`) | Sent on connect; first player is White, second is Black |
| `waiting` | Connected, no opponent yet |
| `start` (`color`, `turn`) | Both players are in; the game begins |
| `move` (`move`, `turn`) | A validated move, sent to both players, plus whose turn is next |
| `error` (`message`) | Request rejected (illegal move, not your turn, malformed, server full); connection stays open |
| `game_over` (`result`, `winner`) | `result` is `checkmate`, `stalemate`, or `disconnect`; `winner` is `null` for stalemate |

**Server-side safeguards**

* The server builds its own `Move` from the four coordinates only. The player's colour comes from the connection, and the castling and en passant flags are decided by the engine, never trusted from the client.
* Coordinates must be real integers (booleans and other types are rejected).
* Moves are rejected if the game has not started or it is not that player's turn.
* A third connection is refused with `Server is full.`
* TCP keepalive is enabled so dead peers (closed laptop, pulled cable) are noticed.
* A single lock guards shared server state; each client has its own reader thread.

When a game ends or a player leaves, the server closes the connections, resets, and accepts new players.

## Engine details (`engine.py`)

* **Board:** 8×8 grid of `Square` objects. Rows run 0–7 from the top of the screen: Black starts on rows 0–1, White on rows 6–7.
* **Pieces:** an abstract `Piece` with `Pawn`, `Rook`, `Knight`, `Bishop`, `Queen`, and `King` subclasses. Each implements `check_legal_move()` (returns `True` or raises `IllegalMoveError`) and `get_valid_moves()`.
* **Move:** a dataclass holding coordinates, player colour, and flags for en passant, castling, and promotion type. It serialises with `to_dict()` / `from_dict()`. `check_valid_move()` validates and `execute_move()` applies.
* **Castling:** finds the rook on the side the king is moving toward, checks that neither piece has moved and that nothing is between them, and moves both pieces. The rook is resolved locally on each machine, so only the king's move crosses the network.
* **En passant:** a pawn that advances two squares becomes capturable for exactly one turn; the eligibility flag is cleared after every other move.
* **Promotion:** the pawn is replaced by a Queen, Rook, Bishop, or Knight (1–4). The server defaults to Queen if the client sends an invalid choice.
* **Check safety:** potential moves are tested by temporarily making the move and restoring the board afterward, so validation never leaves the board changed. This covers moving into check, ignoring a check, and moving a pinned piece. Captured pieces are excluded as attackers when testing a king move.
* **Checkmate:** the king is in check and cannot escape, the lone attacker cannot be captured, and a sliding attacker cannot be blocked (double check allows only king moves).
* **Stalemate:** the side to move is not in check and has no legal move.
* **State tracking:** `GameStateManager` holds the turn, en passant, and castling flags. `reset()` starts a fresh board for each game. Kings and rooks are marked as moved after castling.

## UI details (`ui.py`)

* **Connection screen:** enter the host's IP and press **Join Friend**, or press **Host Game** (the screen shows your LAN address to give to your friend). Connecting blocks, so it runs on a worker thread and reports back through a queue.
* **Game window:** an 8×8 canvas (75 px squares). You can only select your own pieces, and clicks are ignored when it is not your turn or while a move is awaiting the server.
* **Piece images:** loaded from an `images/` folder next to `ui.py` as `<color><Piece>.png` (for example `whiteKing.png`). File names are matched case-insensitively so the same assets work on Linux. If Pillow or an image is missing, the board falls back to Unicode chess glyphs.
* **Threading:** a listener thread reads from the socket and hands messages to the Tk main thread through a queue polled every 50 ms. Tk widgets are only touched from the main thread.
* **End of game:** a dialog reports checkmate (with the winner), stalemate, or an opponent disconnect, and the window then closes. Losing the connection mid-game shows an error dialog.

## Run

Requires Python 3.8+ with Tkinter (bundled on Windows and macOS; on Debian/Ubuntu: `sudo apt install python3-tk`). Pillow is optional and only used for piece images.

```bash
pip install -r requirements.txt     # Pillow, for piece images (optional)
python main.py
```

### Playing a game

1. **Player 1:** click **Host Game (Port 1234)**. Read the IP address shown in the status text and send it to your opponent.
2. **Player 2:** enter that IP in the box and click **Join Friend**.
3. When both players are connected the board opens. The first player to connect is White.

Both machines need to be able to reach each other on TCP port **1234** (same network, or a forwarded port). The host's firewall may need to allow incoming connections on that port.

### Running a standalone server

The server can also run on its own, with both players joining as guests:

```bash
python network.py                 # listens on 0.0.0.0:1234
python network.py --port 5000     # custom port
```

Note: the connection screen currently always uses port 1234, so a server on another port needs the port changed in `ui.py` as well.

## Known limitations

* **Castling** does not check whether the king is currently in check or passes through an attacked square (the landing square is checked).
* **Draws:** only stalemate is detected. There is no insufficient-material, threefold-repetition, or fifty-move rule, and no draw offers.
* **No resignation**, rematch, or reconnect: when a game ends or someone disconnects, the connections close and you start again from the connection screen.
* **One game per server process**, because the engine holds its state globally.
* **Board orientation:** Black sees the same board orientation as White (no flip).
* **No encryption or authentication:** intended for friendly play on a trusted network.
* **Disconnect handling** awards the win to the player who stayed; there is no timeout for a player who is connected but idle.