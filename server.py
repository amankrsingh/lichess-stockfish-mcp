"""Lichess + Stockfish MCP server.

Gives Claude tools to analyse positions with a local Stockfish, review games
(Lichess-style accuracy, inaccuracies/mistakes/blunders, annotated PGN), read
Lichess data (games, cloud eval, opening explorer, tablebase, puzzles) and
contribute back (import OTB games, publish annotated reviews to a Study).

Environment:
  STOCKFISH_PATH   path to the Stockfish binary (default: ./bin/stockfish*.exe, then "stockfish")
  LICHESS_TOKEN    optional personal token; only needed for study:write and higher rate limits
  ENGINE_THREADS   default: half the logical CPUs
  ENGINE_HASH_MB   default: 256
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import ssl
from pathlib import Path
from typing import Any

import chess
import chess.engine
import chess.pgn
import httpx
try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError


class BadInput(ToolError, ValueError):
    """Invalid arguments; the message is shown to the model (plain exceptions are masked in mcp 2)."""

HERE = Path(__file__).resolve().parent


def _default_stockfish() -> str:
    env = os.environ.get("STOCKFISH_PATH")
    if env:
        return env
    for candidate in sorted((HERE / "bin").glob("**/stockfish*.exe")):
        return str(candidate)
    return "stockfish"


STOCKFISH_PATH = _default_stockfish()
LICHESS_TOKEN = os.environ.get("LICHESS_TOKEN", "").strip()
ENGINE_THREADS = int(os.environ.get("ENGINE_THREADS", max(1, (os.cpu_count() or 2) // 2)))
ENGINE_HASH_MB = int(os.environ.get("ENGINE_HASH_MB", 256))

LICHESS = "https://lichess.org"
EXPLORER = "https://explorer.lichess.ovh"
TABLEBASE = "https://tablebase.lichess.ovh"
TOKEN_URL = "https://lichess.org/account/oauth/token/create?description=lichess-mcp"

mcp = FastMCP("lichess")


# --------------------------------------------------------------------------- engine

_engine: chess.engine.UciProtocol | None = None
_engine_lock = asyncio.Lock()


async def _get_engine() -> chess.engine.UciProtocol:
    global _engine
    if _engine is None:
        _, _engine = await chess.engine.popen_uci(STOCKFISH_PATH)
        await _engine.configure({"Threads": ENGINE_THREADS, "Hash": ENGINE_HASH_MB})
    return _engine


async def _analyse(board: chess.Board, limit: chess.engine.Limit, multipv: int | None = None):
    """Run one analysis, restarting the engine once if it died."""
    global _engine
    for attempt in range(2):
        try:
            eng = await _get_engine()
            return await eng.analyse(board, limit, multipv=multipv)
        except (chess.engine.EngineTerminatedError, BrokenPipeError):
            _engine = None
            if attempt:
                raise


def _board(fen: str) -> chess.Board:
    try:
        board = chess.Board(fen)
    except ValueError as e:
        raise BadInput(f"Invalid FEN: {e}") from None
    if not board.is_valid():
        raise BadInput(f"Illegal position: {board.status()!r}")
    return board


def _fmt_score(pov: chess.engine.PovScore) -> str:
    s = pov.white()
    if s.is_mate():
        m = s.mate()
        return f"#{m}" if m > 0 else f"#-{abs(m)}"
    return f"{s.score() / 100:+.2f}"


def _pgn_eval(pov: chess.engine.PovScore) -> str:
    """Eval in the [%eval ...] format Lichess understands."""
    s = pov.white()
    if s.is_mate():
        return f"#{s.mate()}"
    return f"{s.score() / 100:.2f}"


def _white_cp(info: dict | None, board: chess.Board) -> int:
    """White-POV centipawns, mates mapped to +-10000, terminal positions handled."""
    if info is None or "score" not in info:
        if board.is_checkmate():
            return -10000 if board.turn == chess.WHITE else 10000
        return 0
    return max(-10000, min(10000, info["score"].white().score(mate_score=10000)))


def _win_pct(cp: int) -> float:
    """Lichess winning-chances curve, 0..100."""
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def _move_accuracy(win_loss: float) -> float:
    """Lichess per-move accuracy from win% lost."""
    return max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * win_loss) - 3.1669))


# Lichess thresholds: 0.1/0.2/0.3 winning-chance drop on a [-1,1] scale == 5/10/15 win%.
_JUDGEMENTS = [(15, "blunder", chess.pgn.NAG_BLUNDER), (10, "mistake", chess.pgn.NAG_MISTAKE),
               (5, "inaccuracy", chess.pgn.NAG_DUBIOUS_MOVE)]


_SEVERITY = {"inaccuracy": 1, "mistake": 2, "blunder": 3}


def _mate_judgement(before: chess.engine.Score, after: chess.engine.Score | None) -> str | None:
    """Lichess MateAdvice: allowing a forced mate, or letting a forced mate slip (mover's POV)."""
    if after is None:
        return None
    if not before.is_mate() and after.is_mate() and after.mate() < 0:  # mate created against mover
        cp = before.score()
        return "inaccuracy" if cp < -999 else "mistake" if cp < -700 else "blunder"
    if before.is_mate() and before.mate() > 0 and not after.is_mate():  # mate lost
        cp = after.score()
        return "inaccuracy" if cp > 999 else "mistake" if cp > 700 else "blunder"
    return None


def _phase(board: chess.Board, ply: int) -> str:
    if ply < 24:
        return "opening"
    values = {chess.QUEEN: 9, chess.ROOK: 5, chess.BISHOP: 3, chess.KNIGHT: 3}
    material = sum(len(board.pieces(p, c)) * v for p, v in values.items() for c in chess.COLORS)
    return "endgame" if material <= 26 else "middlegame"


def _parse_pgn(pgn: str) -> chess.pgn.Game:
    game = chess.pgn.read_game(io.StringIO(pgn))
    if game is None or (not list(game.mainline_moves()) and not game.errors and "FEN" not in game.headers):
        raise BadInput("Could not parse a game from the PGN.")
    if game.errors:
        raise BadInput(f"PGN has errors: {game.errors[0]}")
    variant = game.headers.get("Variant", "Standard").lower()
    if variant not in ("standard", "from position", "chess960"):
        raise BadInput(f"Variant {variant!r} is not supported by Stockfish analysis here.")
    return game


async def _review(game: chess.pgn.Game, depth: int, include_pgn: bool) -> dict[str, Any]:
    start = game.board()
    moves = list(game.mainline_moves())
    limit = chess.engine.Limit(depth=depth, time=5)

    boards = [start.copy()]
    for mv in moves:
        b = boards[-1].copy(stack=False)
        b.push(mv)
        boards.append(b)

    infos: list[dict | None] = []
    async with _engine_lock:
        for b in boards:
            infos.append(None if b.is_game_over() else await _analyse(b, limit))

    cps = [_white_cp(info, b) for info, b in zip(infos, boards)]

    out = chess.pgn.Game()
    for k, v in game.headers.items():
        out.headers[k] = v
    out.headers["Annotator"] = f"Stockfish (depth {depth}) via lichess-mcp"
    node: chess.pgn.GameNode = out

    stats = {c: {"acc": [], "cpl": [], "inaccuracy": 0, "mistake": 0, "blunder": 0,
                 "by_phase": {"opening": 0, "middlegame": 0, "endgame": 0}} for c in chess.COLORS}
    moments = []

    for i, mv in enumerate(moves):
        b = boards[i]
        mover = b.turn
        sign = 1 if mover == chess.WHITE else -1
        before, after = sign * cps[i], sign * cps[i + 1]
        loss = max(0.0, _win_pct(before) - _win_pct(after))
        st = stats[mover]
        st["acc"].append(_move_accuracy(loss))
        st["cpl"].append(max(0, max(-1000, min(1000, before)) - max(-1000, min(1000, after))))

        info = infos[i] or {}
        pv = info.get("pv") or []
        best = pv[0] if pv else None
        san = b.san(mv)

        label = nag = None
        if best is not None and best != mv:
            for threshold, name, n in _JUDGEMENTS:
                if loss >= threshold:
                    label, nag = name, n
                    break
            mate_label = _mate_judgement(info["score"].pov(mover),
                                         infos[i + 1]["score"].pov(mover) if infos[i + 1] else None)
            if mate_label and (label is None or _SEVERITY[mate_label] > _SEVERITY[label]):
                label = mate_label
                nag = next(n for _, name, n in _JUDGEMENTS if name == label)

        child = node.add_main_variation(mv)
        if infos[i + 1] is not None:
            child.comment = f"[%eval {_pgn_eval(infos[i + 1]['score'])}]"
        if label:
            st[label] += 1
            phase = _phase(b, i)
            st["by_phase"][phase] += 1
            child.nags.add(nag)
            best_san = b.san(best)
            child.comment = (child.comment + " " if child.comment else "") + \
                f"{label.capitalize()}. {best_san} was best."
            node.add_line(pv[:6])
            moments.append({
                "move": f"{b.fullmove_number}{'.' if mover == chess.WHITE else '...'} {san}",
                "player": "white" if mover == chess.WHITE else "black",
                "judgement": label,
                "phase": phase,
                "eval_before": _fmt_score(info["score"]),
                "eval_after": _fmt_score(infos[i + 1]["score"]) if infos[i + 1] else
                              ("mate" if boards[i + 1].is_checkmate() else "draw"),
                "win_pct_lost": round(loss, 1),
                "best_move": best_san,
                "best_line": b.variation_san(pv[:6]),
                "fen_before": b.fen(),
            })
        node = child

    h = game.headers

    def summary(color: chess.Color) -> dict:
        st = stats[color]
        name = "White" if color == chess.WHITE else "Black"
        return {
            "name": h.get(name, "?"),
            "rating": h.get(f"{name}Elo", "?"),
            "accuracy": round(sum(st["acc"]) / len(st["acc"]), 1) if st["acc"] else None,
            "acpl": round(sum(st["cpl"]) / len(st["cpl"])) if st["cpl"] else None,
            "inaccuracies": st["inaccuracy"],
            "mistakes": st["mistake"],
            "blunders": st["blunder"],
            "errors_by_phase": st["by_phase"],
        }

    result: dict[str, Any] = {
        "event": h.get("Event"),
        "site": h.get("Site"),
        "result": h.get("Result"),
        "opening": h.get("Opening") or h.get("ECO"),
        "plies": len(moves),
        "depth": depth,
        "white": summary(chess.WHITE),
        "black": summary(chess.BLACK),
        "key_moments": moments,
        "note": "Accuracy uses the Lichess per-move formula averaged arithmetically; "
                "it will be close to, not identical with, Lichess's own number.",
    }
    if include_pgn:
        result["annotated_pgn"] = str(out)
    return result


# --------------------------------------------------------------------------- lichess http

_http: httpx.AsyncClient | None = None
_http_lock = asyncio.Lock()  # Lichess asks API clients to make one request at a time.


class LichessError(ToolError, RuntimeError):
    pass


def _ssl_context() -> ssl.SSLContext:
    """Trust the OS certificate store (not only certifi), so corporate TLS-inspection CAs that IT
    installed on the machine are honoured. SSL_CERT_FILE still overrides via OpenSSL defaults."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        headers = {"User-Agent": "lichess-mcp/0.1"}
        if LICHESS_TOKEN:
            headers["Authorization"] = f"Bearer {LICHESS_TOKEN}"
        _http = httpx.AsyncClient(headers=headers, follow_redirects=True, verify=_ssl_context(),
                                  timeout=httpx.Timeout(30, read=120))
    return _http


def _check(r: httpx.Response) -> None:
    ctype = r.headers.get("content-type", "")
    if "text/html" in ctype and ("block" in r.text[:2000].lower() or r.status_code == 403):
        if "lichess" not in r.text[:2000].lower() or "block.sse" in r.text[:2000]:
            raise LichessError(
                f"The request to {r.request.url.host} was blocked by a network filter/proxy on this "
                f"network (HTTP {r.status_code}), not by Lichess. Use a network where Lichess is allowed, "
                "or ask IT to allow it.")
    if r.status_code < 400:
        return
    if r.status_code == 401:
        msg = ("Lichess rejected the token (401). Check LICHESS_TOKEN is valid and not revoked."
               if LICHESS_TOKEN else
               f"This Lichess endpoint requires a token (401). Create one (no scopes needed) at "
               f"{TOKEN_URL} and set LICHESS_TOKEN.")
    else:
        msg = {
            403: "Lichess refused (403): the token is missing the required scope.",
            404: "Not found on Lichess (404).",
            429: "Lichess rate limit (429). Wait a full minute before making another request.",
        }.get(r.status_code, f"Lichess HTTP {r.status_code}")
    detail = "" if "text/html" in ctype else r.text[:300].strip()
    raise LichessError(f"{msg} {detail}" if detail and r.status_code != 404 else msg)


async def _request(method: str, url: str, *, accept: str = "application/json", **kw) -> httpx.Response:
    async with _http_lock:
        r = await _client().request(method, url, headers={"Accept": accept}, **kw)
    _check(r)
    return r


def _ndjson(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _game_id(game: str) -> str:
    """Accept a game id or any lichess.org game URL."""
    g = game.strip().rstrip("/")
    if "/" in g:
        g = g.split("lichess.org/")[-1].split("/")[0]
    g = g.split("#")[0].split("?")[0]
    return g[:8]


def _require_token(scope: str) -> None:
    if not LICHESS_TOKEN:
        raise LichessError(
            f"This needs LICHESS_TOKEN with scope '{scope}'. Create one at "
            f"https://lichess.org/account/oauth/token/create?scopes[]={scope}&description=lichess-mcp")


# --------------------------------------------------------------------------- tools: engine

@mcp.tool()
async def analyze_position(fen: str = chess.STARTING_FEN, depth: int = 22, multipv: int = 3) -> dict:
    """Analyse a position with local Stockfish. Returns the top `multipv` lines with evals
    (White's point of view, in pawns; '#3' = mate in 3). depth 1-40, multipv 1-5."""
    board = _board(fen)
    if board.is_game_over():
        return {"fen": board.fen(), "game_over": board.result(claim_draw=True),
                "reason": board.outcome(claim_draw=True).termination.name}
    limit = chess.engine.Limit(depth=max(1, min(depth, 40)), time=60)
    async with _engine_lock:
        infos = await _analyse(board, limit, multipv=max(1, min(multipv, 5)))
    lines = []
    for info in infos:
        pv = info.get("pv") or []
        lines.append({"eval": _fmt_score(info["score"]),
                      "move": board.san(pv[0]) if pv else None,
                      "line": board.variation_san(pv[:12]) if pv else ""})
    return {"fen": board.fen(),
            "side_to_move": "white" if board.turn else "black",
            "depth": infos[0].get("depth"),
            "lines": lines}


@mcp.tool()
async def legal_moves(fen: str = chess.STARTING_FEN) -> dict:
    """List legal moves (SAN) for a position, plus check/game-over status. Use it to check a move before suggesting it."""
    board = _board(fen)
    return {"fen": board.fen(),
            "side_to_move": "white" if board.turn else "black",
            "in_check": board.is_check(),
            "game_over": board.is_game_over(claim_draw=True),
            "moves": [board.san(m) for m in board.legal_moves]}


@mcp.tool()
async def review_pgn(pgn: str, depth: int = 14, include_annotated_pgn: bool = True) -> dict:
    """Engine review of a game given as PGN: Lichess-style accuracy and ACPL per player,
    inaccuracies/mistakes/blunders with the best move, and an annotated PGN
    (NAGs, [%eval] comments, best-line variations). depth 8-24; ~depth 14 takes a few seconds per 10 moves."""
    return await _review(_parse_pgn(pgn), max(8, min(depth, 24)), include_annotated_pgn)


# --------------------------------------------------------------------------- tools: lichess read

@mcp.tool()
async def lichess_user(username: str) -> dict:
    """Public Lichess profile: ratings per time control, game counts, account age, title."""
    u = (await _request("GET", f"{LICHESS}/api/user/{username}")).json()
    perfs = {k: {"rating": v.get("rating"), "games": v.get("games"), "provisional": v.get("prov", False)}
             for k, v in (u.get("perfs") or {}).items() if isinstance(v, dict) and "rating" in v}
    return {"username": u.get("username"), "title": u.get("title"), "url": u.get("url"),
            "created_at_ms": u.get("createdAt"), "seen_at_ms": u.get("seenAt"),
            "count": u.get("count"), "perfs": perfs, "tos_violation": u.get("tosViolation", False)}


@mcp.tool()
async def lichess_recent_games(username: str, max_games: int = 10, perf_type: str | None = None,
                               rated: bool | None = None) -> list[dict]:
    """List a player's most recent Lichess games (newest first).
    perf_type: ultraBullet, bullet, blitz, rapid, classical, correspondence, chess960 ..."""
    params: dict[str, Any] = {"max": max(1, min(max_games, 50)), "opening": "true", "moves": "false"}
    if perf_type:
        params["perfType"] = perf_type
    if rated is not None:
        params["rated"] = str(rated).lower()
    r = await _request("GET", f"{LICHESS}/api/games/user/{username}", params=params,
                       accept="application/x-ndjson")
    games = []
    for g in _ndjson(r.text):
        p = g.get("players", {})
        def side(c):
            s = p.get(c, {})
            return {"name": (s.get("user") or {}).get("name") or ("AI lvl " + str(s.get("aiLevel")) if s.get("aiLevel") else "anon"),
                    "rating": s.get("rating")}
        games.append({"id": g["id"], "url": f"{LICHESS}/{g['id']}", "speed": g.get("speed"),
                      "rated": g.get("rated"), "white": side("white"), "black": side("black"),
                      "winner": g.get("winner", "draw" if g.get("status") in ("draw", "stalemate") else None),
                      "status": g.get("status"), "opening": (g.get("opening") or {}).get("name"),
                      "created_at_ms": g.get("createdAt")})
    return games


@mcp.tool()
async def lichess_game_pgn(game: str) -> str:
    """Fetch the PGN of a Lichess game (id or URL), with clocks, opening and any server evals."""
    r = await _request("GET", f"{LICHESS}/game/export/{_game_id(game)}",
                       params={"clocks": "true", "evals": "true", "opening": "true"},
                       accept="application/x-chess-pgn")
    return r.text


@mcp.tool()
async def review_lichess_game(game: str, depth: int = 14, include_annotated_pgn: bool = True) -> dict:
    """Fetch a Lichess game (id or URL) and run a full Stockfish review on it (see review_pgn)."""
    pgn = await lichess_game_pgn(game)
    result = await _review(_parse_pgn(pgn), max(8, min(depth, 24)), include_annotated_pgn)
    result["url"] = f"{LICHESS}/{_game_id(game)}"
    return result


@mcp.tool()
async def review_player_recent_games(username: str, count: int = 5, perf_type: str | None = None,
                                     depth: int = 12) -> dict:
    """Coach-style review of a player's last `count` games (max 20): accuracy trend, where errors
    happen (opening/middlegame/endgame), results per opening, and each game's worst moment.
    Slow: roughly 10-30 s per game at depth 12."""
    count = max(1, min(count, 20))
    params: dict[str, Any] = {"max": count, "opening": "true", "clocks": "false", "evals": "false"}
    if perf_type:
        params["perfType"] = perf_type
    r = await _request("GET", f"{LICHESS}/api/games/user/{username}", params=params,
                       accept="application/x-chess-pgn")
    raw = r.text.strip()
    stream = io.StringIO(raw)
    me = username.lower()
    per_game, openings = [], {}
    totals = {"inaccuracies": 0, "mistakes": 0, "blunders": 0,
              "errors_by_phase": {"opening": 0, "middlegame": 0, "endgame": 0}}
    while (game := chess.pgn.read_game(stream)) is not None:
        h = game.headers
        if h.get("Variant", "Standard").lower() not in ("standard", "from position", "chess960"):
            continue
        color = "white" if h.get("White", "").lower() == me else "black"
        rev = await _review(game, max(8, min(depth, 20)), include_pgn=False)
        mine = rev[color]
        for k in ("inaccuracies", "mistakes", "blunders"):
            totals[k] += mine[k]
        for ph, n in mine["errors_by_phase"].items():
            totals["errors_by_phase"][ph] += n
        res = h.get("Result")
        outcome = "draw" if res == "1/2-1/2" else ("win" if (res == "1-0") == (color == "white") else "loss")
        if res == "*":
            outcome = "unfinished"
        op = h.get("Opening", "?").split(":")[0]
        openings.setdefault(op, {"win": 0, "draw": 0, "loss": 0, "unfinished": 0})[outcome] += 1
        my_moments = [m for m in rev["key_moments"] if m["player"] == color]
        worst = max(my_moments, key=lambda m: m["win_pct_lost"], default=None)
        per_game.append({"url": h.get("Site"), "color": color, "result": outcome,
                         "opponent": h.get("Black" if color == "white" else "White"),
                         "opening": h.get("Opening"), "accuracy": mine["accuracy"], "acpl": mine["acpl"],
                         "blunders": mine["blunders"], "mistakes": mine["mistakes"], "worst_moment": worst})
    accs = [g["accuracy"] for g in per_game if g["accuracy"] is not None]
    return {"username": username, "games_reviewed": len(per_game),
            "average_accuracy": round(sum(accs) / len(accs), 1) if accs else None,
            "totals": totals, "openings": openings, "games": per_game}


@mcp.tool()
async def lichess_cloud_eval(fen: str, multipv: int = 1) -> dict:
    """Look up Lichess's cached cloud evaluation (often very deep). Errors with 404 when the position
    isn't cached; then use analyze_position instead."""
    board = _board(fen)
    d = (await _request("GET", f"{LICHESS}/api/cloud-eval",
                        params={"fen": board.fen(), "multiPv": max(1, min(multipv, 5))})).json()
    lines = []
    for pv in d.get("pvs", []):
        uci = pv.get("moves", "").split()
        moves = [chess.Move.from_uci(m) for m in uci]
        ev = f"#{pv['mate']}" if "mate" in pv else f"{pv.get('cp', 0) / 100:+.2f}"
        lines.append({"eval": ev, "line": board.variation_san(moves[:12]) if moves else ""})
    return {"fen": board.fen(), "depth": d.get("depth"), "knodes": d.get("knodes"), "lines": lines}


@mcp.tool()
async def opening_explorer(fen: str = chess.STARTING_FEN, source: str = "lichess",
                           speeds: str = "blitz,rapid,classical", ratings: str = "1600,1800,2000,2200") -> dict:
    """What humans play from a position. source='lichess' (Lichess players, filtered by speeds and
    rating buckets; Lichess requires LICHESS_TOKEN for this) or 'masters' (OTB master games, no token
    needed). Returns the opening name, top moves with W/D/L %, and top games."""
    board = _board(fen)
    if source not in ("lichess", "masters"):
        raise BadInput("source must be 'lichess' or 'masters'")
    if source == "lichess" and not LICHESS_TOKEN:
        raise LichessError(
            "The Lichess-players explorer requires a Lichess token (no scopes needed): create one at "
            f"{TOKEN_URL} and set LICHESS_TOKEN. source='masters' works without a token.")
    params: dict[str, Any] = {"fen": board.fen(), "moves": 12, "topGames": 4}
    if source == "lichess":
        params.update(speeds=speeds, ratings=ratings, recentGames=0)
    d = (await _request("GET", f"{EXPLORER}/{source}", params=params)).json()

    def pct(w, dr, b):
        n = w + dr + b
        return {"games": n, "white%": round(100 * w / n, 1) if n else 0,
                "draw%": round(100 * dr / n, 1) if n else 0, "black%": round(100 * b / n, 1) if n else 0}

    return {"opening": d.get("opening"),
            "total": pct(d.get("white", 0), d.get("draws", 0), d.get("black", 0)),
            "moves": [{"move": m["san"], "avg_rating": m.get("averageRating"),
                       **pct(m.get("white", 0), m.get("draws", 0), m.get("black", 0))}
                      for m in d.get("moves", [])],
            "top_games": [{"id": g.get("id"), "white": (g.get("white") or {}).get("name"),
                           "black": (g.get("black") or {}).get("name"), "year": g.get("year"),
                           "winner": g.get("winner")} for g in d.get("topGames", [])]}


@mcp.tool()
async def endgame_tablebase(fen: str) -> dict:
    """Perfect-play result for positions with 7 or fewer pieces (Syzygy tablebase via Lichess):
    win/draw/loss, distance to zeroing (DTZ) / mate (DTM), and each move's outcome."""
    board = _board(fen)
    if len(board.piece_map()) > 7:
        raise BadInput("Tablebases only cover positions with 7 or fewer pieces.")
    d = (await _request("GET", f"{TABLEBASE}/standard", params={"fen": board.fen()})).json()
    return {"fen": board.fen(), "category": d.get("category"), "dtz": d.get("dtz"), "dtm": d.get("dtm"),
            "moves": [{"move": m.get("san"), "category_after": m.get("category"),
                       "dtz": m.get("dtz"), "dtm": m.get("dtm")} for m in d.get("moves", [])[:10]]}


@mcp.tool()
async def lichess_puzzle(puzzle_id: str | None = None) -> dict:
    """Get the Lichess daily puzzle (or a puzzle by id). Returns the start FEN, side to move, rating,
    themes and the solution. Don't reveal the solution unless the user asks for it."""
    url = f"{LICHESS}/api/puzzle/{puzzle_id}" if puzzle_id else f"{LICHESS}/api/puzzle/daily"
    d = (await _request("GET", url)).json()
    pz, gm = d["puzzle"], d["game"]
    board = chess.Board()
    for san in gm.get("pgn", "").split():
        board.push_san(san)
    sol_uci = pz.get("solution", [])
    sol_san, b = [], board.copy()
    try:
        for u in sol_uci:
            mv = chess.Move.from_uci(u)
            sol_san.append(b.san(mv))
            b.push(mv)
    except (ValueError, AssertionError):
        sol_san = []
    return {"id": pz["id"], "url": f"{LICHESS}/training/{pz['id']}", "rating": pz.get("rating"),
            "plays": pz.get("plays"), "themes": pz.get("themes"),
            "fen": board.fen(), "side_to_move": "white" if board.turn else "black",
            "solution_san": sol_san, "solution_uci": sol_uci, "source_game": f"{LICHESS}/{gm.get('id')}"}


@mcp.tool()
async def lichess_account() -> dict:
    """Check which Lichess account LICHESS_TOKEN belongs to (and that it works)."""
    _require_token("(any)")
    a = (await _request("GET", f"{LICHESS}/api/account")).json()
    return {"username": a.get("username"), "url": a.get("url"), "title": a.get("title")}


# --------------------------------------------------------------------------- tools: contribute

@mcp.tool()
async def import_game_to_lichess(pgn: str) -> dict:
    """PUBLISHES a PGN to Lichess as a public imported game (for example an over-the-board club or
    tournament game) so anyone can view it, request computer analysis and share it.
    Outward-facing: confirm with the user before calling."""
    game = _parse_pgn(pgn)
    r = await _request("POST", f"{LICHESS}/api/import", data={"pgn": str(game)})
    d = r.json()
    return {"id": d.get("id"), "url": d.get("url")}


@mcp.tool()
async def publish_review_to_study(study_id: str, game: str | None = None, pgn: str | None = None,
                                  chapter_name: str | None = None, depth: int = 16,
                                  orientation: str = "white") -> dict:
    """Run a Stockfish review (of a Lichess game id/URL or a PGN) and add it as an annotated chapter
    to one of the user's Lichess Studies: NAGs, [%eval] comments and best-line variations.
    Good for club/student material. Needs LICHESS_TOKEN with study:write. The study must already
    exist (create it on lichess.org/study). Writes to the user's account: confirm first."""
    _require_token("study:write")
    if not (game or pgn):
        raise BadInput("Give either `game` (Lichess id/URL) or `pgn`.")
    source_pgn = await lichess_game_pgn(game) if game else pgn
    parsed = _parse_pgn(source_pgn)
    rev = await _review(parsed, max(8, min(depth, 24)), include_pgn=True)
    h = parsed.headers
    name = chapter_name or f"{h.get('White', '?')} - {h.get('Black', '?')} ({h.get('Result', '*')})"
    sid = study_id.strip().rstrip("/").split("/study/")[-1].split("/")[0]
    r = await _request("POST", f"{LICHESS}/api/study/{sid}/import-pgn",
                       data={"pgn": rev["annotated_pgn"], "name": name[:100], "orientation": orientation})
    chapters = r.json().get("chapters", [])
    return {"study_url": f"{LICHESS}/study/{sid}",
            "chapters_added": [{"id": c.get("id"), "name": c.get("name"),
                                "url": f"{LICHESS}/study/{sid}/{c.get('id')}"} for c in chapters],
            "white": rev["white"], "black": rev["black"]}


if __name__ == "__main__":
    mcp.run()
