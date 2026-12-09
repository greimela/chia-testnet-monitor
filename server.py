# /// script
# requires-python = ">=3.11,<3.15"
# dependencies = ["chia-blockchain==3.0.0b1"]
# ///
"""Live dashboard for a Chia PoS2 testnet farm.

With uv, which installs the Chia code it needs from PyPI on first run:
    uv run server.py --open
or with any Python environment that has chia-blockchain installed:
    python server.py --open
It reads ~/.chia/mainnet (where the Chia app keeps testnet11 too), or the folder in CHIA_ROOT or --root.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import re
import ssl
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import aiohttp
    import psutil
    import yaml
    from chia_rs import ConsensusConstants, PlotParam, ProofOfSpace
    from chia_rs.sized_bytes import bytes32
    from chia_rs.sized_ints import uint8, uint16

    from chia.consensus.constants import replace_str_to_bytes
    from chia.consensus.default_constants import DEFAULT_CONSTANTS, update_testnet_overrides
    from chia.consensus.pos_quality import _expected_plot_size
    from chia.types.blockchain_format.proof_of_space import (
        calculate_base_plot_filter_bits,
        calculate_plot_filter_bits,
        calculate_prefix_bits,
        max_plot_strength,
        passes_plot_filter,
        passes_plot_filter_v2,
        v1_cut_off_height,
    )
    from chia.util.bech32m import decode_puzzle_hash
except ImportError as e:
    raise SystemExit(
        f"Can't load Chia ({e}).\n"
        "Run it with uv, which installs what it needs:  uv run server.py\n"
        "or from a Python environment with chia-blockchain installed:  pip install chia-blockchain==3.0.0b1"
    ) from None

parser = argparse.ArgumentParser(description="Live dashboard for a Chia PoS2 testnet farm.")
parser.add_argument("--root", default=os.environ.get("CHIA_ROOT", "~/.chia/mainnet"), help="Chia root folder (default: $CHIA_ROOT)")
parser.add_argument("--port", type=int, default=int(os.environ.get("DASH_PORT", "8899")), help="port to serve on (default: 8899)")
parser.add_argument("--host", default=os.environ.get("DASH_HOST", "127.0.0.1"), help="address to listen on; 0.0.0.0 makes it reachable from your LAN (default: 127.0.0.1)")
parser.add_argument("--open", action="store_true", help="open the dashboard in your browser")
ARGS = parser.parse_args() if __name__ == "__main__" else parser.parse_args([])

ROOT = Path(ARGS.root).expanduser()
_config_path = ROOT / "config/config.yaml"
if not _config_path.exists():
    raise SystemExit(
        f"No Chia config at {_config_path}.\n"
        "Point CHIA_ROOT at your testnet folder, for example: export CHIA_ROOT=~/.chia/<network_name>"
    )
CONFIG = yaml.safe_load(_config_path.read_text())
HERE = Path(__file__).resolve().parent
PORT = ARGS.port
POLL_SECONDS = 2.0
HISTORY_EVERY = 10.0
TRAFFIC_EVERY = 30.0  # peer traffic is binned this often, for the last two hours
SECONDS_PER_BLOCK = 24 * 3600 / 4608  # same fallback as `chia farm summary`
ETA_WINDOW = 4608  # blocks the countdown averages over: a day at the target rate, so a few slow hours don't swing it
LOG_PATH = ROOT / "log/debug.log"
BACKFILL_SECONDS = 4 * 3600  # how much log history to read on start
BACKFILL_MAX_BYTES = 64_000_000  # at DEBUG, 4 hours can be a lot of log
LOG_LEVEL_EVERY = 30.0
SLOW_LOOKUP_SECONDS = 8  # the harvester warns above this (chia/harvester/harvester_api.py)

# Until the full node answers, the constants it would build from config.yaml and the testnet values built into
# this chia-blockchain version (see chia/full_node/start_full_node.py). use_node_constants() replaces them with
# the node's own, which also covers values built into the node's version but not this one.
_overrides = dict(CONFIG["full_node"]["network_overrides"]["constants"].get(CONFIG["selected_network"], {}))
update_testnet_overrides(CONFIG["selected_network"], _overrides)
CONSTANTS = replace_str_to_bytes(DEFAULT_CONSTANTS, **_overrides)
CONSTANTS_FROM_NODE = False
FORK_HEIGHT = int(CONSTANTS.HARD_FORK2_HEIGHT)
V1_CUTOFF = v1_cut_off_height(CONSTANTS)
CHAIN_LEAD_IN = 20_000  # blocks before the fork to show; longer chains (testnet11) aren't loaded from genesis

PEER_TYPES = {1: "full node", 2: "harvester", 3: "farmer", 4: "timelord", 5: "introducer", 6: "wallet", 7: "data layer"}


def _ssl_context(service: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(ROOT / "config/ssl/ca/private_ca.crt"))
    ctx.check_hostname = False
    # Python 3.13+ turns on strict X.509 checks, which Chia's certificates fail ("Missing Authority Key
    # Identifier"). Chia's own RPC client doesn't use them either; the chain is still verified against the CA.
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    ssl_dir = ROOT / "config/ssl" / service
    ctx.load_cert_chain(ssl_dir / f"private_{service}.crt", ssl_dir / f"private_{service}.key")
    return ctx


SERVICES = {name: (CONFIG[name]["rpc_port"], _ssl_context(name)) for name in ("full_node", "farmer", "harvester", "wallet")}


def rpc(service: str, endpoint: str, payload: dict | None = None) -> dict | None:
    port, ctx = SERVICES[service]
    req = urllib.request.Request(
        f"https://127.0.0.1:{port}/{endpoint}",
        data=json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
            body = json.load(resp)
    except (OSError, ValueError):
        return None
    return body if body.get("success") else None


def use_node_constants() -> bool:
    """Switch to the full node's consensus constants, if it's up and new enough to share them."""
    global CONSTANTS, CONSTANTS_FROM_NODE, FORK_HEIGHT, V1_CUTOFF, SPS_PER_DAY, GENESIS
    resp = rpc("full_node", "get_constants")
    if resp is None:
        return False
    CONSTANTS = ConsensusConstants.from_json_dict(resp["constants"])
    CONSTANTS_FROM_NODE = True
    FORK_HEIGHT = int(CONSTANTS.HARD_FORK2_HEIGHT)
    V1_CUTOFF = v1_cut_off_height(CONSTANTS)
    SPS_PER_DAY = int(CONSTANTS.NUM_SPS_SUB_SLOT) * 86400 / int(CONSTANTS.SUB_SLOT_TIME_TARGET)
    GENESIS = CONSTANTS.GENESIS_CHALLENGE.hex()
    return True


def chain_start(peak: int) -> int:
    """First block the dashboard loads: genesis, or CHAIN_LEAD_IN blocks before the fork (or before the peak, while
    the fork is further away than that) on a chain too long to load whole."""
    start = max(0, min(peak, FORK_HEIGHT) - CHAIN_LEAD_IN)
    return 0 if start < CHAIN_LEAD_IN else start


def _local_harvester_id() -> str | None:
    """Node id of the harvester on this machine, as the farmer knows it: the SHA-256 of its certificate."""
    try:
        pem = (ROOT / "config/ssl/harvester/private_harvester.crt").read_text()
    except OSError:
        return None
    return "0x" + hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


LOCAL_HARVESTER = _local_harvester_id()


class FarmingFeed:
    """Every harvester's result for each signage point (filter passes, proofs, lookup time), as the farmer relays
    it to the Chia daemon for monitoring tools. Unlike the harvester's log, this covers remote harvesters too.

    It subscribes as "metrics", like other monitoring tools, so the GUI and any other subscriber still get every
    event. It only registers and then reads: the daemon writes to its subscribers one after another, so a reader
    that stalled could hold up the others. Messages are parsed and queued on this thread and nothing else, and any
    error closes the connection.
    """

    RETRY_SECONDS = (5, 10, 30, 60)

    def __init__(self) -> None:
        self.reports: deque = deque(maxlen=20_000)  # taken by the collector each tick
        self.connected = False

    def start(self) -> None:
        threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True, name="farming-feed").start()

    async def _run(self) -> None:
        failures = 0
        while True:
            try:
                await self._listen()
            except Exception:  # daemon down or restarting; try again below
                pass
            failures = 0 if self.connected else failures + 1
            self.connected = False
            await asyncio.sleep(self.RETRY_SECONDS[min(failures, len(self.RETRY_SECONDS) - 1)])

    async def _listen(self) -> None:
        url = f"wss://{CONFIG.get('self_hostname', 'localhost')}:{CONFIG.get('daemon_port', 55400)}"
        async with aiohttp.ClientSession() as session, session.ws_connect(
            url, ssl=_ssl_context("daemon"), heartbeat=30, max_msg_size=CONFIG.get("daemon_max_message_size", 50_000_000)
        ) as ws:
            await ws.send_json({
                "command": "register_service", "data": {"service": "metrics"}, "ack": False,
                "request_id": os.urandom(16).hex(), "destination": "daemon", "origin": "metrics",
            })
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    return
                message = json.loads(msg.data)
                if message.get("command") == "register_service":
                    self.connected = bool(message.get("data", {}).get("success"))
                elif message.get("command") == "new_farming_info":
                    self.reports.append(message["data"]["farming_info"])


feed = FarmingFeed()


def log_level(service: str) -> str:
    """The level the service logs at right now. From the config if the service is down or predates the RPC."""
    if resp := rpc(service, "get_log_level"):
        return resp["level"]
    logging_config = CONFIG.get(service, {}).get("logging") or CONFIG.get("logging") or {}
    return str(logging_config.get("log_level", "WARNING")).upper()


def plot_class(param: PlotParam) -> str:
    """"v1", or "s<strength>" for v2 plots."""
    return "v1" if param.size_v1 is not None else f"s{param.strength_v2}"


SP_RE = re.compile(
    r"^(\S+) \S+ harvester \S+\s*: INFO\s+(?:challenge_hash: (\S+) \.\.\.)?(\d+) plots were eligible"
    r"(?: for farming challenge_hash: (\S+?)\.\.\.)?.*?"  # 3.0.0b1 moved the challenge after the count
    r"Found (\d+) V1 proofs and (\d+) V2 qualities\. Time: ([\d.]+) s\. Total (?:(\d+) plots|(\d+) V1 and (\d+) V2 plots)"
)
FARMED_RE = re.compile(r"^(\S+) .*Farmed unfinished_block (\w+), SP: (\d+)")
LEVEL_RE = re.compile(r"^(\S+) \S+ (\S+) (\S+)\s*: (WARNING|ERROR|CRITICAL)\s+(.*)")
STAMP_RE = re.compile(rb"^(\d{4}-\d\d-\d\dT[\d:.]+) ")
NOISE_RE = re.compile(r"upnp|portmapping|mempool using the slow-path", re.I)


PLOT_SUFFIXES = (".plot", ".gplot")
PHASE_RE = re.compile(r"\.p(\d)\.")


def _flag(args: list[str], short: str, long: str, default: str | None = None) -> str | None:
    for i, a in enumerate(args[:-1]):
        if a in (short, long):
            return args[i + 1]
    return default


def _mtime(f: Path) -> float | None:
    try:
        return f.stat().st_mtime
    except OSError:
        return None


def plotting_status(loaded: set[str] | None) -> dict:
    """Running `chia plots create`/`create2` jobs, and plots on disk versus plots the harvester has loaded.

    Plot directories are re-read from config each time, so ones added with `chia plots add` show up.
    """
    jobs: dict[tuple, dict] = {}
    for p in psutil.process_iter(["name", "cmdline", "cwd", "create_time"]):
        cmd = p.info["cmdline"] or []
        if "python" not in (p.info["name"] or "").lower() or "plots" not in cmd:
            continue
        args = cmd[cmd.index("plots") + 1 :]
        if not args or args[0] not in ("create", "create2"):
            continue
        key = tuple(args)
        if key in jobs and jobs[key]["started"] <= p.info["create_time"]:
            continue  # the venv launcher and its child share a command line; keep the older one
        cwd = Path(p.info["cwd"] or ".")
        jobs[key] = {
            "kind": "v2" if args[0] == "create2" else "v1",
            "k": _flag(args, "-k", "--size"),
            "total": int(_flag(args, "-n", "--num", "1")),
            "started": p.info["create_time"],
            "final": cwd / _flag(args, "-d", "--final_dir", "."),
            "tmp": cwd / _flag(args, "-t", "--tmp_dir", "."),
        }
    out = []
    for j in jobs.values():
        # The plotter creates and deletes temp files constantly, so any file can vanish between glob and stat.
        times = {f: t for f in {*j["final"].glob("*"), *j["tmp"].glob("*.tmp")} if (t := _mtime(f)) is not None}
        done = [f for f, t in times.items() if f.suffix in PLOT_SUFFIXES and t >= j["started"]]
        tmps = sorted((f for f in times if f.suffix == ".tmp"), key=times.get)
        phased = [m for f in tmps if (m := PHASE_RE.search(f.name))]
        phase = int(phased[-1][1]) if phased else None
        last = max((times[f] for f in tmps + done), default=None)
        out.append({
            "kind": j["kind"], "k": j["k"], "total": j["total"], "done": len(done), "started": j["started"],
            "phase": phase, "last_write": last, "dir": str(j["final"]),
        })

    try:
        dirs = yaml.safe_load(_config_path.read_text())["harvester"].get("plot_directories") or []
    except (OSError, KeyError, yaml.YAMLError):
        dirs = []
    on_disk = {"v1": 0, "v2": 0}
    names = set()
    for d in dirs:
        for f in Path(d).glob("*"):
            if f.suffix in PLOT_SUFFIXES:
                on_disk["v2" if f.suffix == ".gplot" else "v1"] += 1
                names.add(f.name)
    return {
        "jobs": sorted(out, key=lambda j: j["started"]),
        "on_disk": on_disk,
        "not_loaded": len(names - loaded) if loaded is not None else None,
    }


def log_time(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return time.time()


STATS_PATH = HERE / f"strength-stats-{CONFIG['selected_network']}.json"
STATS_VERSION = 2
SPS_PER_DAY = int(CONSTANTS.NUM_SPS_SUB_SLOT) * 86400 / int(CONSTANTS.SUB_SLOT_TIME_TARGET)
GENESIS = CONSTANTS.GENESIS_CHALLENGE.hex()


def _hex(s: str) -> str:
    return s.removeprefix("0x").lower()


def unlock_height(strength: int) -> int:
    """First transaction height at which a v2 plot of this strength is farmed (the fork, or later for high strengths)."""
    candidates = sorted({FORK_HEIGHT} | {FORK_HEIGHT + int(o) for o in CONSTANTS.PLOT_FILTER_V2_RELATIVE_HEIGHT})
    return next((h for h in candidates if max_plot_strength(h, CONSTANTS) >= strength), -1)


class StrengthStats:
    """Filter passes, proofs and wins per plot strength, to check that strength behaves as designed.

    The harvester only logs totals per signage point, so every plot's filter result is recomputed here with the
    same functions and gating the harvester uses (chia/harvester/harvester_api.py). As a check, our totals per
    harvester are compared with what each harvester reported for every finished sub-slot: from the farming feed,
    or from this machine's harvester log when the feed isn't available. Counts are saved to STATS_PATH across
    restarts.
    """

    def __init__(self) -> None:
        self.counts: dict[str, dict] = {}
        self.seen_sps: dict[str, None] = {}
        self.seen_proofs: dict[str, None] = {}
        self.since = time.time()
        self.prev_challenge: dict[str, str] = {}
        self.ours: dict[str, list] = {}  # challenge prefix -> [signage points, {harvester: passes}, complete]
        self.theirs: dict[str, list] = {}  # challenge prefix -> [signage points, eligible plots], from the log
        self.reported: dict[str, dict[str, list]] = {}  # challenge prefix -> {harvester: [signage points, passes]}
        self.current_prefix: str | None = None
        self.since_height: int | None = None  # wins count from the block after this
        self.last_save = 0.0
        try:
            saved = json.loads(STATS_PATH.read_text())
            if saved.get("version") != STATS_VERSION:
                # Counts from before expected proofs were tracked can't be compared with them; keep them aside.
                STATS_PATH.replace(STATS_PATH.with_name(f"{STATS_PATH.stem}-before-v{STATS_VERSION}.json"))
                raise KeyError("version")
            self.counts, self.since, self.since_height = saved["counts"], saved["since"], saved["since_height"]
            self.seen_sps = dict.fromkeys(saved["seen_sps"])
            self.seen_proofs = dict.fromkeys(saved["seen_proofs"])
        except (OSError, ValueError, KeyError):
            pass

    def _c(self, cls: str) -> dict:
        return self.counts.setdefault(
            cls, {"checks": 0, "locked": 0, "passes": 0, "expected": 0.0, "proofs": 0, "expected_proofs": 0.0, "gb_sps": 0.0}
        )

    def _prev(self, challenge: str) -> str | None:
        """Challenge of the sub-slot before the one with this challenge."""
        if challenge == GENESIS:
            return None
        if challenge not in self.prev_challenge:
            r = rpc("full_node", "get_recent_signage_point_or_eos", {"challenge_hash": challenge})
            if r is None:
                return None
            self.prev_challenge[challenge] = _hex(r["eos"]["challenge_chain"]["challenge_chain_end_of_slot_vdf"]["challenge"])
        return self.prev_challenge[challenge]

    def _filter_challenge(self, challenge: str, index: int) -> str | None:
        """As FullNodeStore.get_filter_challenge: SPs in the first window use SS(n-2), later ones SS(n-1)."""
        prev = self._prev(challenge)
        if index >= int(CONSTANTS.FILTER_WINDOW_SIZE) or prev is None:
            return prev
        return self._prev(prev)

    def harvester_sp(self, challenge_prefix: str, eligible: int) -> None:
        t = self.theirs.setdefault(challenge_prefix.lower(), [0, 0])
        t[0] += 1
        t[1] += eligible

    def harvester_report(self, challenge_prefix: str, harvester: str, passed: int) -> None:
        r = self.reported.setdefault(challenge_prefix, {}).setdefault(harvester, [0, 0])
        r[0] += 1
        r[1] += passed
        for prefix in list(self.reported)[: max(0, len(self.reported) - 500)]:
            del self.reported[prefix]

    def update(self, sps: list[dict], plots: list[dict], peak: int, last_tx: int) -> None:
        if self.since_height is None:
            # Skip the farmer's backlog from before counting began, so proofs and wins cover the same blocks.
            self.since_height = peak
            for entry in sps:
                key = _hex(entry["signage_point"]["challenge_chain_sp"])
                self.seen_sps[key] = None
                self.seen_proofs.update(dict.fromkeys(f"{key}:{ident}" for ident, _ in entry.get("proofs", [])))
            return
        for entry in sps:
            sp = entry["signage_point"]
            key = _hex(sp["challenge_chain_sp"])
            for ident, proof in entry.get("proofs", []):
                pkey = f"{key}:{ident}"
                if pkey not in self.seen_proofs:
                    self.seen_proofs[pkey] = None
                    self._c(plot_class(ProofOfSpace.from_json_dict(proof).param()))["proofs"] += 1
            if key in self.seen_sps:
                continue
            self.seen_sps[key] = None
            self._check_sp(sp, key, plots, peak, last_tx)
        for d in (self.seen_sps, self.seen_proofs):
            for k in list(d)[: max(0, len(d) - 3000)]:
                del d[k]
        if time.time() - self.last_save > 30:
            self.last_save = time.time()
            STATS_PATH.write_text(json.dumps({
                "version": STATS_VERSION, "counts": self.counts, "since": self.since, "since_height": self.since_height,
                "seen_sps": list(self.seen_sps), "seen_proofs": list(self.seen_proofs),
            }))

    @staticmethod
    def _eligible_chance(p: dict, last_tx: int, difficulty: int, sp_interval_iters: int) -> float:
        """Chance that a plot's proof, once it passes the filter, is good enough for a block.

        As calculate_iterations_quality (chia/consensus/pot_iterations.py): required iters are difficulty times
        DIFFICULTY_CONSTANT_FACTOR times a uniform random number, over the expected plot size, and the proof
        counts when they fall below the signage point interval. v2 sizes include its strength compensation.
        """
        size = int(_expected_plot_size(p["param"], CONSTANTS))
        if p["cls"] != "v1":
            size <<= calculate_plot_filter_bits(last_tx, CONSTANTS, p["strength"]) - calculate_base_plot_filter_bits(last_tx, CONSTANTS)
        return min(1.0, sp_interval_iters * size / (difficulty * int(CONSTANTS.DIFFICULTY_CONSTANT_FACTOR)))

    def _check_sp(self, sp: dict, sp_hash: str, plots: list[dict], peak: int, last_tx: int) -> None:
        challenge, index = _hex(sp["challenge_hash"]), int(sp["signage_point_index"])
        difficulty = int(sp["difficulty"])
        sp_interval_iters = int(sp["sub_slot_iters"]) // int(CONSTANTS.NUM_SPS_SUB_SLOT)
        passes: dict[str, int] = {}
        complete, fc = True, None
        for p in plots:
            c = self._c(p["cls"])
            if p["cls"] == "v1":
                if last_tx >= V1_CUTOFF:
                    continue
                bits = calculate_prefix_bits(CONSTANTS, peak, p["param"])
                passed = passes_plot_filter(bits, p["id"], bytes32.fromhex(challenge), bytes32.fromhex(sp_hash))
            else:
                if last_tx < FORK_HEIGHT:
                    continue
                if p["strength"] > max_plot_strength(last_tx, CONSTANTS):
                    c["locked"] += 1
                    continue
                fc = fc or self._filter_challenge(challenge, index)
                if fc is None:  # can't reproduce this one; leave it out rather than guess
                    complete = False
                    continue
                bits = calculate_plot_filter_bits(last_tx, CONSTANTS, p["strength"])
                passed = passes_plot_filter_v2(
                    p["id"], p["meta_group"], bits, bytes32.fromhex(fc), index, int(CONSTANTS.FILTER_WINDOW_SIZE)
                )
            c["checks"] += 1
            c["gb_sps"] += p["gb"]
            c["expected"] += 2.0 ** -bits
            # Chia's own plot check expects one proof per filter pass (chia/plotting/check_plots.py), and a v2 group
            # passes or fails as one, with one proof per plot in it.
            c["expected_proofs"] += 2.0 ** -bits * p["count"] * self._eligible_chance(p, last_tx, difficulty, sp_interval_iters)
            c["passes"] += passed
            passes[p["harvester"]] = passes.get(p["harvester"], 0) + passed
        prefix = challenge[:10]
        self.current_prefix = prefix
        o = self.ours.setdefault(prefix, [0, {}, True])
        o[0] += 1
        for harvester, n in passes.items():
            o[1][harvester] = o[1].get(harvester, 0) + n
        o[2] = o[2] and complete

    def check(self) -> dict:
        """Compare with each harvester per finished sub-slot where both saw the same signage points."""
        compared, mismatches = 0, []
        for prefix, (n, passes, complete) in self.ours.items():
            if prefix == self.current_prefix or not complete:
                continue
            theirs = dict(self.reported.get(prefix, {}))
            if LOCAL_HARVESTER not in theirs and prefix in self.theirs:
                theirs[LOCAL_HARVESTER] = self.theirs[prefix]
            checked = False
            for harvester, (their_n, their_passes) in theirs.items():
                if their_n != n:
                    continue
                checked = True
                if their_passes != passes.get(harvester, 0):
                    mismatches.append({
                        "challenge": prefix, "ours": passes.get(harvester, 0), "harvester": their_passes, "sps": n,
                        "local": harvester == LOCAL_HARVESTER,
                    })
            compared += checked
        return {"compared": compared, "mismatches": mismatches[-5:], "mismatch_count": len(mismatches)}

    def snapshot(self, plots: list[dict], chain: list[dict], last_tx: int | None) -> dict:
        present = {p["cls"] for p in plots}
        classes = sorted(present | set(self.counts), key=lambda c: (c != "v1", int(c[1:]) if c != "v1" else 0))
        rows = []
        for cls in classes:
            c = self._c(cls)
            row = {
                **c, "cls": cls, "plots": sum(p["count"] for p in plots if p["cls"] == cls),
                "gb": sum(p["gb"] for p in plots if p["cls"] == cls),
                "wins": sum(b["ours"] and b.get("cls") == cls for b in chain),
                "wins_since": sum(
                    b["ours"] and b.get("cls") == cls and self.since_height is not None and b["h"] > self.since_height for b in chain
                ),
            }
            if cls == "v1":
                row["state"] = "retired" if last_tx is not None and last_tx >= V1_CUTOFF else "farming"
                row["until"] = V1_CUTOFF
                v1 = next((p for p in plots if p["cls"] == "v1"), None)
                row["bits"] = calculate_prefix_bits(CONSTANTS, last_tx or 0, v1["param"]) if v1 else None
            else:
                plot_strength = int(cls[1:])
                row["unlock"] = unlock_height(plot_strength)
                row["bits"] = calculate_plot_filter_bits(last_tx or 0, CONSTANTS, plot_strength)
                if last_tx is None or last_tx < FORK_HEIGHT:
                    row["state"] = "before fork"
                elif plot_strength > max_plot_strength(last_tx, CONSTANTS):
                    row["state"] = "locked"
                else:
                    row["state"] = "farming"
            rows.append(row)
        return {
            "rows": rows, "since": self.since, "since_height": self.since_height, "sps_per_day": SPS_PER_DAY, "last_tx": last_tx, "fork": FORK_HEIGHT,
            "max_strength": max_plot_strength(last_tx or 0, CONSTANTS), "check": self.check(),
        }


strength = StrengthStats()


def plot_strength(plot: dict) -> int | None:
    """Strength of a v2 plot group, or None for a v1 plot. Harvesters report it as its own field; older
    builds reported v2 plots with a size of 0x80 | strength instead."""
    if "strength" in plot:
        return plot["strength"]
    return plot["size"] & 0x7F if plot["size"] & 0x80 else None


def plot_count(plot: dict) -> int:
    """Plots in a harvester entry: a v2 group file holds group_size of them."""
    return int(plot.get("group_size") or 1)


def plots_for_stats(plot_list: dict | None) -> list[dict]:
    out = []
    for p in (plot_list or {}).get("plots", []):
        s = plot_strength(p)
        out.append({
            "cls": f"s{s}" if s is not None else "v1",
            "strength": s,
            # A v2 group passes the filter as one, by its group plot id.
            "id": bytes32.fromhex(_hex(p.get("group_plot_id") or p["plot_id"])),
            "meta_group": int(p.get("meta_group") or 0),
            "param": PlotParam.make_v1(p["size"]) if s is None else PlotParam.make_v2(uint16(0), uint8(int(p.get("meta_group") or 0)), uint8(s)),
            "count": plot_count(p),
            "gb": p["file_size"] / 1e9,
            "harvester": p["harvester"],
        })
    return out


def expected_pass(plots: list[dict], height: int) -> float:
    """Chance that at least one plot passes the filter at a signage point, at this height."""
    miss = 1.0
    for plot in plots:
        s = plot_strength(plot)
        if s is not None:  # v2 is only eligible from the fork
            if height < FORK_HEIGHT:
                continue
            bits = calculate_plot_filter_bits(height, CONSTANTS, s)
        else:
            if height >= V1_CUTOFF:
                continue
            bits = calculate_prefix_bits(CONSTANTS, height, PlotParam.make_v1(plot["size"]))
        miss *= 1 - 2.0**-bits
    return 1 - miss


class Collector:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snapshot: dict = {"ready": False}
        self.blocks: dict[int, dict] = {}
        self.kind_order: list[str] = ["v1", "v2"]
        self.history: deque = deque(maxlen=720)
        self.traffic: deque = deque(maxlen=240)
        self.traffic_bin: dict | None = None
        self.peer_bytes: dict[tuple, tuple[int, int]] = {}
        self.last_history = 0.0
        self.sps: deque = deque(maxlen=300)
        self.events: deque = deque(maxlen=60)
        self.pending_proofs: list[dict] = []  # held back until we know whether they became a block
        self.farmed_times: list[float] = []
        self.sp_totals = {"count": 0, "eligible": 0, "passed": 0, "proofs": 0, "v1": 0, "v2": 0, "max_s": 0.0, "sum_s": 0.0}
        self.log_offset: int | None = None
        self.log_inode: int | None = None
        self.log_levels: dict[str, str] = {}
        self.last_level_check = 0.0
        self.our_ph: str | None = None
        self.harvester_plots: dict[str, tuple[float, list[dict]]] = {}  # node id -> (last sync time, plots)
        self.harvester_reports: dict[str, dict] = {}  # node id -> totals and recent lookups, from the farming feed
        self.started = time.time()
        self.last_constants_try = 0.0

    # ---- blocks -------------------------------------------------------
    def _ingest_blocks(self, start: int, end: int) -> None:
        resp = rpc("full_node", "get_blocks", {"start": start, "end": end, "exclude_header_hash": True})
        if resp is None:
            return
        for b in resp["blocks"]:
            h = b["reward_chain_block"]["height"]
            cls = plot_class(ProofOfSpace.from_json_dict(b["reward_chain_block"]["proof_of_space"]).param())
            kind = "v1" if cls == "v1" else "v2"
            ftb = b.get("foliage_transaction_block")
            farmer_ph = b["foliage"]["foliage_block_data"]["farmer_reward_puzzle_hash"]
            self.blocks[h] = {
                "h": h,
                "kind": kind,
                "cls": cls,
                "ours": self.our_ph is not None and farmer_ph == self.our_ph,
                "ts": ftb["timestamp"] if ftb else None,
            }
        for h in sorted(self.blocks):
            if self.blocks[h]["kind"] not in self.kind_order:
                self.kind_order.append(self.blocks[h]["kind"])

    def _sync_blocks(self, peak: int) -> None:
        start = chain_start(peak)
        for h in [h for h in self.blocks if h > peak or h < start]:
            del self.blocks[h]
        # Re-read the tip so short reorgs are picked up, then backfill older blocks a chunk at a time.
        self._ingest_blocks(max(start, peak - 8), peak + 1)
        top = next((h for h in range(peak, start - 1, -1) if h not in self.blocks), None)
        if top is not None:
            self._ingest_blocks(max(start, top - 199), top + 1)

    def _avg_block_time(self, peak: int) -> float:
        if peak < 600:
            return SECONDS_PER_BLOCK
        tx = [b for b in (self.blocks.get(h) for h in range(peak, peak - 600, -1)) if b and b["ts"]]
        if len(tx) < 2 or tx[0]["h"] == tx[-1]["h"]:
            return SECONDS_PER_BLOCK
        return (tx[0]["ts"] - tx[-1]["ts"]) / (tx[0]["h"] - tx[-1]["h"])

    def _measured_block_time(self, peak: int) -> float:
        """Observed seconds per block over up to the last ETA_WINDOW blocks; better than the flat default for a countdown."""
        tx = [b for b in (self.blocks.get(h) for h in range(peak, max(-1, peak - ETA_WINDOW), -1)) if b and b["ts"]]
        if len(tx) < 10 or tx[0]["h"] - tx[-1]["h"] < 30:
            return SECONDS_PER_BLOCK
        return (tx[0]["ts"] - tx[-1]["ts"]) / (tx[0]["h"] - tx[-1]["h"])

    # ---- log ----------------------------------------------------------
    def _read_log(self) -> None:
        try:
            st = LOG_PATH.stat()
        except OSError:
            return
        if self.log_inode != st.st_ino or (self.log_offset or 0) > st.st_size:
            self.log_offset = self._backfill_offset(st.st_size) if self.log_inode is None else 0
            self.log_inode = st.st_ino
        with LOG_PATH.open("rb") as f:
            f.seek(self.log_offset or 0)
            chunk = f.read()
        cut = chunk.rfind(b"\n") + 1
        self.log_offset = (self.log_offset or 0) + cut
        for raw in chunk[:cut].decode("utf-8", "replace").splitlines():
            self._parse_line(raw)

    @staticmethod
    def _backfill_offset(size: int) -> int:
        """Start of the first line within BACKFILL_SECONDS of now, stepping back a megabyte at a time."""
        cutoff = time.time() - BACKFILL_SECONDS
        offset = size
        with LOG_PATH.open("rb") as f:
            while offset > 0 and size - offset < BACKFILL_MAX_BYTES:
                offset = max(0, offset - 1_000_000)
                f.seek(offset)
                if offset:
                    f.readline()  # skip the partial line we landed in
                stamp = next((m[1] for line in itertools.islice(f, 50) if (m := STAMP_RE.match(line))), None)
                if stamp is not None and log_time(stamp.decode()) < cutoff:
                    break
            if offset:
                f.seek(offset)
                f.readline()
                offset = f.tell()
        return offset

    def _parse_line(self, line: str) -> None:
        if m := SP_RE.match(line):
            t, challenge, eligible, challenge_after, v1, v2, secs, plots, v1_plots, v2_plots = m.groups()
            challenge = challenge or challenge_after
            plots = plots or int(v1_plots) + int(v2_plots)
            if challenge:
                strength.harvester_sp(challenge, int(eligible))
            sp = {"t": log_time(t), "eligible": int(eligible), "v1": int(v1), "v2": int(v2), "proofs": int(v1) + int(v2), "s": float(secs), "plots": int(plots)}
            self.sps.append(sp)
            tot = self.sp_totals
            tot["count"] += 1
            tot["eligible"] += sp["eligible"]
            tot["passed"] += sp["eligible"] > 0
            tot["proofs"] += sp["proofs"]
            tot["v1"] += sp["v1"]
            tot["v2"] += sp["v2"]
            tot["max_s"] = max(tot["max_s"], sp["s"])
            tot["sum_s"] += sp["s"]
            if sp["proofs"]:
                found = [f"{sp['v1']} v1 proof" if sp["v1"] else "", f"{sp['v2']} v2 quality" if sp["v2"] else ""]
                self.pending_proofs.append({"t": sp["t"], "kind": "proof", "text": " and ".join(x for x in found if x)})
            return
        if m := FARMED_RE.match(line):
            t = log_time(m[1])
            self.farmed_times.append(t)
            # The proof behind a submitted block is shown as part of the win, not as its own event.
            self.pending_proofs = [p for p in self.pending_proofs if not (t - 5 <= p["t"] <= t)]
            return
        if (m := LEVEL_RE.match(line)) and not NOISE_RE.search(line):
            self.events.append({"t": log_time(m[1]), "kind": m[4].lower(), "text": f"{m[2]}: {m[5][:220]}"})

    def _flush_proofs(self, now: float) -> None:
        """Proofs that didn't lead to a submitted block within a few seconds get their own event."""
        keep = []
        for p in self.pending_proofs:
            (self.events.append(p) if now - p["t"] > 10 else keep.append(p))
        self.pending_proofs = keep

    def _block_time(self, h: int) -> float | None:
        """Only transaction blocks carry a timestamp; date any block by the first one at or after it."""
        return next((self.blocks[k]["ts"] for k in range(h, h + 20) if k in self.blocks and self.blocks[k]["ts"]), None)

    def _win_events(self, chain: list[dict]) -> list[dict]:
        """One event per block of ours in the chain. Timed by the node's submission when the log has one in the
        two minutes before the block's timestamp (each submission used once, oldest first, so back-to-back
        wins get their own), otherwise by the timestamp itself."""
        farmed = sorted(self.farmed_times)
        events = []
        for b in chain:
            if not b["ours"]:
                continue
            ts = self._block_time(b["h"])
            near = [t for t in farmed if ts is not None and ts - 120 <= t <= ts + 5]
            t = near[0] if near else ts
            if near:
                farmed.remove(t)
            cls = b.get("cls") or ""
            strength_note = f", strength {cls[1:]}" if cls.startswith("s") else ""
            events.append({"t": t, "kind": "win", "text": f"Won block {b['h']:,} with a {b['kind']} plot{strength_note}"})
        return events

    # ---- plots --------------------------------------------------------
    def _plot_list(self, harvesters: dict | None) -> dict | None:
        """Plots of every harvester connected to the farmer, each marked local or not. The farmer has them from
        plot sync, and they only change when a sync finishes, so each harvester's list is fetched again only then.
        Without the farmer, the harvester on this machine is asked directly."""
        if harvesters is None:
            local = rpc("harvester", "get_plots")
            return {"plots": [{**p, "local": True, "harvester": LOCAL_HARVESTER} for p in local["plots"]]} if local else None
        plots: list[dict] = []
        cache = {}
        for h in harvesters["harvesters"]:
            node_id, synced = h["connection"]["node_id"], h["last_sync_time"]
            cached = self.harvester_plots.get(node_id)
            if cached is None or cached[0] != synced:
                fetched: list[dict] = []
                page, page_count = 0, 1
                while page < page_count:
                    r = rpc("farmer", "get_harvester_plots_valid", {"node_id": node_id, "page": page, "page_size": 1000})
                    if r is None:  # disconnected meanwhile
                        break
                    fetched += r["plots"]
                    page, page_count = page + 1, r["page_count"]
                else:
                    local = node_id == LOCAL_HARVESTER
                    cached = (synced, [{**p, "local": local, "harvester": node_id} for p in fetched])
            if cached is not None:
                cache[node_id] = cached
                plots += cached[1]
        self.harvester_plots = cache
        return {"plots": plots}

    def _take_reports(self) -> None:
        """Each harvester's results per signage point, from the farming feed."""
        while feed.reports:
            r = feed.reports.popleft()
            secs = r["lookup_time"] / 1e6
            h = self.harvester_reports.setdefault(r["node_id"], {
                "sps": 0, "passed": 0, "proofs": 0, "sum_s": 0.0, "max_s": 0.0, "slow": 0, "last_t": 0, "recent": deque(maxlen=240),
            })
            h["sps"] += 1
            h["passed"] += r["passed_filter"]
            h["proofs"] += r["proofs"]
            h["sum_s"] += secs
            h["max_s"] = max(h["max_s"], secs)
            h["slow"] += secs > SLOW_LOOKUP_SECONDS
            h["last_t"] = r["timestamp"]
            h["recent"].append(secs)
            strength.harvester_report(_hex(r["challenge_hash"])[:10], r["node_id"], r["passed_filter"])

    def _harvesters(self, harvesters: dict | None) -> list[dict]:
        """Every harvester connected to the farmer, with how its lookups have gone since the dashboard started."""
        out = []
        for h in (harvesters or {}).get("harvesters", []):
            node_id = h["connection"]["node_id"]
            r = self.harvester_reports.get(node_id)
            out.append({
                "host": h["connection"]["host"],
                "local": node_id == LOCAL_HARVESTER,
                "plots": h.get("plot_count", h["plots"]),
                "files": h["plots"],
                "syncing": h.get("syncing") is not None,
                "sps": r["sps"] if r else 0,
                "passed": r["passed"] if r else 0,
                "proofs": r["proofs"] if r else 0,
                "avg_s": r["sum_s"] / r["sps"] if r else None,
                "max_s": r["max_s"] if r else None,
                "slow": r["slow"] if r else 0,
                "last_t": r["last_t"] if r else None,
                "recent": list(r["recent"]) if r else [],
            })
        return sorted(out, key=lambda h: (not h["local"], h["host"]))

    # ---- main loop ----------------------------------------------------
    def _add_traffic(self, now: float, peers: list[dict]) -> None:
        """Bytes to and from full node peers per bin. Counters are per connection, so only the growth of
        connections seen last tick counts; a new connection's history before that isn't ours to see."""
        nodes = [p for p in peers if p["type"] == "full node"]
        seen = {(p["host"], p["port"], p["since"]): (p["read"], p["written"]) for p in nodes}
        down = up = 0
        for key, (read, written) in seen.items():
            if key in self.peer_bytes:
                down += max(0, read - self.peer_bytes[key][0])
                up += max(0, written - self.peer_bytes[key][1])
        self.peer_bytes = seen
        b = self.traffic_bin
        if b is None or now - b["t"] >= TRAFFIC_EVERY:
            if b is not None:
                self.traffic.append({"t": b["t"], "s": now - b["t"], "down": b["down"], "up": b["up"], "peers": round(b["peers"] / b["n"], 1)})
            b = self.traffic_bin = {"t": now, "down": 0, "up": 0, "peers": 0, "n": 0}
        b["down"] += down
        b["up"] += up
        b["peers"] += len(nodes)
        b["n"] += 1

    def tick(self) -> None:
        if not CONSTANTS_FROM_NODE and time.time() - self.last_constants_try >= 60:
            self.last_constants_try = time.time()
            if use_node_constants():
                print(f"Using the full node's constants: fork at {FORK_HEIGHT:,}, v1 cut-off at {V1_CUTOFF:,}", flush=True)
        if self.our_ph is None:
            targets = rpc("farmer", "get_reward_targets", {"search_for_private_key": False})
            if targets:
                self.our_ph = "0x" + decode_puzzle_hash(targets["farmer_target"]).hex()
                self.blocks.clear()  # re-ingest with ownership known

        now = time.time()
        state = rpc("full_node", "get_blockchain_state")
        conns = rpc("full_node", "get_connections")
        harvesters = rpc("farmer", "get_harvesters_summary")
        farmer_conns = rpc("farmer", "get_connections")
        plot_list = self._plot_list(harvesters)
        balance = rpc("wallet", "get_wallet_balance", {"wallet_id": 1})
        wsync = rpc("wallet", "get_sync_status")
        wheight = rpc("wallet", "get_height_info")
        self._read_log()
        self._take_reports()
        self._flush_proofs(now)
        if now - self.last_level_check >= LOG_LEVEL_EVERY:
            self.last_level_check = now
            # Signage points come from the harvester's INFO lines, submitted blocks from the full node's.
            self.log_levels = {s: log_level(s) for s in ("harvester", "full_node")}
        farmer_sps = rpc("farmer", "get_signage_points")

        node = None
        if state:
            bs = state["blockchain_state"]
            peak = bs["peak"]["height"] if bs["peak"] else 0
            self._sync_blocks(peak)
            node = {
                "height": peak,
                "synced": bs["sync"]["synced"],
                "sync_mode": bs["sync"]["sync_mode"],
                "sync_tip": bs["sync"]["sync_tip_height"],
                "space": bs["space"],
                "difficulty": bs["difficulty"],
                "ssi": bs["sub_slot_iters"],
                "mempool": bs["mempool_size"],
                "sp_index": bs["peak"]["signage_point_index"] if bs["peak"] else None,
                "avg_block_time": self._avg_block_time(peak),
            }

        farm = None
        if harvesters:
            hs = harvesters["harvesters"]
            farm = {
                "harvesters": len(hs),
                "plots": sum(h.get("plot_count", h["plots"]) for h in hs),  # plot_count counts the plots in groups
                "size": sum(h["total_plot_size"] for h in hs),
                "effective": sum(h["total_effective_plot_size"] for h in hs),
                "failed": sum(h["failed_to_open_filenames"] for h in hs),
                "no_key": sum(h["no_key_filenames"] for h in hs),
                "duplicates": sum(h["duplicates"] for h in hs),
            }
            by_version = {"v1": {"plots": 0, "size": 0}, "v2": {"plots": 0, "size": 0}}
            for plot in (plot_list or {}).get("plots", []):
                v = "v1" if plot_strength(plot) is None else "v2"
                by_version[v]["plots"] += plot_count(plot)
                by_version[v]["size"] += plot["file_size"]
            farm["by_version"] = by_version if plot_list else None
            if plot_list and node:
                farm["expected_pass"] = expected_pass(plot_list.get("plots", []), node["height"])
            if node and node["space"]:
                share = farm["effective"] / node["space"]
                farm["share"] = share
                farm["etw"] = node["avg_block_time"] / share if share else None

        if node and now - self.last_history >= HISTORY_EVERY:
            self.last_history = now
            self.history.append({"t": now, "space": node["space"], "height": node["height"], "share": farm.get("share") if farm else None})

        peers = []
        for c in (conns or {}).get("connections", []):
            peers.append({
                "host": c["peer_host"],
                "port": c["peer_server_port"],
                "type": PEER_TYPES.get(c["type"], str(c["type"])),
                "height": c.get("peak_height"),
                "read": c["bytes_read"],
                "written": c["bytes_written"],
                "since": c["creation_time"],
            })

        self._add_traffic(now, peers)

        chain = [self.blocks[h] for h in sorted(self.blocks)]
        peak_h = node["height"] if node else (chain[-1]["h"] if chain else -1)
        start = chain_start(peak_h) if peak_h >= 0 else 0
        seq = "".join(self.blocks[h]["kind"][1] if h in self.blocks else "0" for h in range(start, peak_h + 1))
        ours_kind = {"v1": 0, "v2": 0}
        for b in chain:
            if b["ours"]:
                ours_kind[b["kind"]] += 1
        mix: dict[str, int] = {}
        for b in chain:
            mix[b["kind"]] = mix.get(b["kind"], 0) + 1
        ours = [b["h"] for b in chain if b["ours"]]
        last_win_t = self._block_time(ours[-1]) if ours else None

        wallet = None
        if balance:
            wb = balance["wallet_balance"]
            wallet = {
                "fingerprint": wb.get("fingerprint"),
                "confirmed": wb["confirmed_wallet_balance"],
                "unconfirmed": wb["unconfirmed_wallet_balance"],
                "spendable": wb["spendable_balance"],
                "coins": wb["unspent_coin_count"],
                "synced": bool(wsync and wsync["synced"]),
                "syncing": bool(wsync and wsync["syncing"]),
                "height": wheight["height"] if wheight else None,
            }

        fork = None
        if node:
            bt = self._measured_block_time(node["height"])
            # Anchor on the newest transaction block's timestamp, not on "now": a now-based ETA slides
            # forward on every poll between blocks, so a client countdown never actually counts down.
            anchor_h, anchor_t = node["height"], now
            for h in range(node["height"], max(-1, node["height"] - 50), -1):
                b = self.blocks.get(h)
                if b and b["ts"]:
                    anchor_h, anchor_t = h, b["ts"]
                    break
            fork = {
                "height": FORK_HEIGHT,
                "v1_cutoff": V1_CUTOFF,
                "from_node": CONSTANTS_FROM_NODE,
                "phase_out_epochs": (V1_CUTOFF - FORK_HEIGHT) // int(CONSTANTS.EPOCH_BLOCKS),
                "block_time": bt,
                "eta": anchor_t + (FORK_HEIGHT - anchor_h) * bt,
                "cutoff_eta": anchor_t + (V1_CUTOFF - anchor_h) * bt,
            }

        # Filter results per strength for any new signage points, against the newest transaction block.
        stat_plots = plots_for_stats(plot_list)
        last_tx = next((h for h in range(node["height"], max(-1, node["height"] - 50), -1) if self.blocks.get(h, {}).get("ts")), None) if node else None
        if node and node["synced"] and farmer_sps and plot_list and last_tx is not None:  # count from where the farm can win
            strength.update(farmer_sps["signage_points"], stat_plots, node["height"], last_tx)
        strength_snapshot = strength.snapshot(stat_plots, chain, last_tx)

        tot = self.sp_totals
        snapshot = {
            "fork": fork,
            "ready": True,
            "now": now,
            "network": CONFIG["selected_network"],
            "services": {
                "node": state is not None,
                "farmer": harvesters is not None,
                "solver": farmer_conns is not None and any(c["type"] == 8 for c in farmer_conns["connections"]),
                "wallet": balance is not None,
            },
            "node": node,
            "farm": farm,
            "wallet": wallet,
            "peers": peers,
            "kinds": self.kind_order,
            "chain": {"start": start, "count": len(chain), "mix": mix, "ours": ours, "ours_by_kind": ours_kind, "seq": seq, "last_win_t": last_win_t},
            "history": list(self.history),
            "traffic": list(self.traffic),
            "sps": list(self.sps)[-240:],
            "sp_totals": {**tot, "avg_s": tot["sum_s"] / tot["count"] if tot["count"] else 0.0},
            "events": sorted(list(self.events) + self._win_events(chain), key=lambda e: e["t"] or 0, reverse=True)[:40],
            "started": self.started,
            "log_levels": self.log_levels,
            "strength": strength_snapshot,
            "harvesters": self._harvesters(harvesters),
            "feed": feed.connected,
            "plotting": plotting_status({Path(p["filename"]).name for p in plot_list["plots"] if p["local"]} if plot_list else None),
        }
        with self.lock:
            self.snapshot = snapshot

    def run(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as e:  # keep the dashboard alive; surface the failure in the feed
                self.events.append({"t": time.time(), "kind": "error", "text": f"dashboard collector: {e!r}"})
            time.sleep(POLL_SECONDS)


collector = Collector()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/api/state":
            with collector.lock:
                body = json.dumps(collector.snapshot).encode()
            ctype = "application/json"
        elif self.path in ("/", "/index.html"):
            body = (HERE / "index.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    try:
        httpd = ThreadingHTTPServer((ARGS.host, PORT), Handler)
    except OSError as e:
        raise SystemExit(f"Can't listen on port {PORT} ({e.strerror}). Pick another one with --port.") from None
    feed.start()
    threading.Thread(target=collector.run, daemon=True).start()
    url = f"http://127.0.0.1:{PORT}"
    where = url if ARGS.host == "127.0.0.1" else f"{url} and http://<this machine's IP>:{PORT}"
    print(f"Dashboard for {CONFIG['selected_network']} running at {where}  (Ctrl-C to stop)", flush=True)
    if ARGS.open:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
