"""Read a coin from a Chia full node through the `chia rpc` command.

A spent coin gives its revealed puzzle. An unspent one has shown only its
puzzle hash, so that is all there is to compare.
"""
from __future__ import annotations

import json
import subprocess

from clvm import SExp

from . import program


class FetchError(Exception):
    pass


def _rpc(chia: str, command: str, args: dict) -> dict:
    try:
        done = subprocess.run([chia, "rpc", "full_node", command, json.dumps(args)],
                              capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        raise FetchError(f"no `{chia}` command; install chia-blockchain or pass --chia") from None
    except subprocess.TimeoutExpired as e:
        raise FetchError(f"chia rpc {command} gave no reply in {e.timeout:g} seconds") from None
    if done.returncode != 0:
        raise FetchError(f"chia rpc {command} failed: {(done.stderr or done.stdout).strip()}")
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise FetchError(f"chia rpc {command}: the reply was not JSON: {done.stdout[:200]!r}") from None
    if not isinstance(reply, dict):
        raise FetchError(f"chia rpc {command}: the reply was not a JSON object")
    if not reply.get("success"):
        raise FetchError(f"chia rpc {command}: {reply.get('error', reply)}")
    return reply


def _object(command: str, parent: dict, field: str) -> dict:
    value = parent.get(field)
    if not isinstance(value, dict):
        raise FetchError(f"chia rpc {command}: the reply's `{field}` is missing or not an object")
    return value


def _blob(command: str, parent: dict, field: str) -> bytes:
    value = parent.get(field)
    if isinstance(value, str):
        try:
            return bytes.fromhex(value.strip().removeprefix("0x"))
        except ValueError:
            pass
    raise FetchError(f"chia rpc {command}: the reply's `{field}` is missing or not a hex string")


def coin(coin_id: str, chia: str = "chia", max_bytes: int = program.MAX_PUZZLE_BYTES) -> tuple[SExp | None, bytes]:
    """(the revealed puzzle, or None if the coin is unspent; its puzzle hash).

    The node is not trusted: a reveal that does not hash to the coin's puzzle
    hash is refused, and so is one longer than `max_bytes`.
    """
    if len(bytes.fromhex(coin_id.removeprefix("0x"))) != 32:
        raise FetchError("a coin id is 32 bytes (64 hex digits)")
    coin_id = "0x" + coin_id.removeprefix("0x")
    command = "get_coin_record_by_name"
    record = _object(command, _rpc(chia, command, {"name": coin_id}), "coin_record")
    puzzle_hash = _blob(command, _object(command, record, "coin"), "puzzle_hash")
    if len(puzzle_hash) != 32:
        raise FetchError(f"chia rpc {command}: the reply's `puzzle_hash` is {len(puzzle_hash)} bytes, not 32")
    if not record.get("spent_block_index"):
        return None, puzzle_hash
    command = "get_puzzle_and_solution"
    reply = _rpc(chia, command, {"coin_id": coin_id, "height": record["spent_block_index"]})
    spend = _object(command, reply, "coin_solution")
    puzzle = program.from_bytes(_blob(command, spend, "puzzle_reveal"), max_bytes)
    if program.tree_hash(puzzle) != puzzle_hash:
        raise FetchError("the node's puzzle reveal does not hash to the coin's puzzle hash")
    return puzzle, puzzle_hash
