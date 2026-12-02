"""Exercise the server's tools directly (no MCP client needed).

Usage: python tests/test_server.py [offline]
Needs STOCKFISH_PATH (or stockfish on PATH). Without 'offline' it also calls the live Lichess API.
"""
import asyncio, json, sys, time, traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

OFFLINE = "offline" in sys.argv[1:]

SAMPLE_PGN = """[Event "Test"]
[White "A"]
[Black "B"]
[Result "1-0"]

1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5 Qg5 5. Nxf7 Qxg2 6. Rf1 Qxe4+ 7. Be2 Nf3# 0-1
"""
# (Blackburne Shilling trap: White blunders, Black mates.)
SAMPLE_PGN = SAMPLE_PGN.replace('[Result "1-0"]', '[Result "0-1"]')

results = []


async def check(name, coro, show=None):
    t = time.time()
    try:
        r = await coro
        dt = time.time() - t
        out = show(r) if show else r
        print(f"PASS {name} ({dt:.1f}s): {json.dumps(out, default=str)[:600]}")
        results.append((name, True))
        return r
    except Exception as e:
        print(f"FAIL {name}: {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)
        results.append((name, False))


async def main():
    print("stockfish:", server.STOCKFISH_PATH, "| mcp app:", type(server.mcp).__name__)
    await check("legal_moves", server.legal_moves(), lambda r: len(r["moves"]))
    await check("analyze_position", server.analyze_position(depth=16, multipv=2))
    await check("analyze mate-in-1", server.analyze_position(
        "r1bqkbnr/pppp1ppp/2n5/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4", depth=10, multipv=1))
    await check("analyze game-over", server.analyze_position(
        "r1bqkb1r/pppp1Qpp/2n2n2/4p3/2B1P3/8/PPPP1PPP/RNB1K1NR b KQkq - 0 4"))
    r = await check("review_pgn", server.review_pgn(SAMPLE_PGN, depth=12),
                    lambda r: {"white": r["white"], "black": r["black"],
                               "moments": [(m["move"], m["judgement"], m["best_move"]) for m in r["key_moments"]]})
    if r:
        print(r["annotated_pgn"])
    await check("bad fen rejected", _expect_error(server.analyze_position("not a fen")))
    # tools registered?
    try:
        tools = await server.mcp.list_tools()
        print("registered tools:", len(tools), sorted(t.name for t in tools))
    except Exception as e:
        print("list_tools failed:", e)

    if OFFLINE:
        return
    await check("lichess_user", server.lichess_user("DrNykterstein"), lambda r: {k: r[k] for k in ("username", "title")} | {"blitz": r["perfs"].get("blitz")})
    games = await check("lichess_recent_games", server.lichess_recent_games("DrNykterstein", 3), lambda r: r)
    if games:
        await check("review_lichess_game", server.review_lichess_game(games[0]["url"], depth=10, include_annotated_pgn=False),
                    lambda r: {"white": r["white"], "black": r["black"], "n_moments": len(r["key_moments"])})
    await check("cloud_eval", server.lichess_cloud_eval("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1", 2))
    await check("opening_explorer masters", server.opening_explorer(
        "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1", source="masters"),
        lambda r: {"opening": r["opening"], "moves": r["moves"][:3]})
    if server.LICHESS_TOKEN:
        await check("opening_explorer lichess", server.opening_explorer(), lambda r: r["moves"][:3])
    else:
        print("SKIP opening_explorer lichess: Lichess requires LICHESS_TOKEN for this endpoint")
        await check("opening_explorer lichess (no token -> clear error)",
                    _expect_error(server.opening_explorer(), server.LichessError))
    await check("tablebase KQvK", server.endgame_tablebase("8/8/8/8/8/2k5/8/KQ6 w - - 0 1"),
                lambda r: {k: r[k] for k in ("category", "dtz", "dtm")} | {"best": r["moves"][:2]})
    await check("puzzle daily", server.lichess_puzzle(), lambda r: {k: r[k] for k in ("id", "rating", "fen", "side_to_move", "solution_san")})
    await check("review_player_recent_games", server.review_player_recent_games("DrNykterstein", 2, depth=8),
                lambda r: {k: r[k] for k in ("games_reviewed", "average_accuracy", "totals", "openings")})


async def _expect_error(coro, exc_type=ValueError):
    try:
        await coro
    except exc_type as e:
        return f"raised: {e}"
    raise AssertionError(f"expected {exc_type.__name__}")


asyncio.run(main())
passed = sum(ok for _, ok in results)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
