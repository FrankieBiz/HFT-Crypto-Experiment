"""Concurrent Binance Vision & Bybit L2 archive downloader with SHA-256 verification and Rust .htick ingestion."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import requests

BINANCE_VISION_BASE = "https://data.binance.vision/data"
BYBIT_OB200_BASE = "https://quote-saver.bycsi.com/orderbook/linear"
BYBIT_TRADES_BASE = "https://public.bybit.com/trading"


@dataclass(frozen=True)
class PairSpec:
    name: str
    target_symbol: str
    leader_symbol: str
    spot_symbol: str
    tick_size: str
    lot_size: str
    order_notional_usd: float
    max_pos_notional_usd: float
    source: str = "binance_bookticker"
    default_maker_bps: float = 0.0
    default_taker_bps: float = 4.0


PAIR_SPECS: dict[str, PairSpec] = {
    "btcusdc": PairSpec(
        name="btcusdc",
        target_symbol="BTCUSDC",
        leader_symbol="BTCUSDT",
        spot_symbol="BTCUSDT",
        tick_size="0.1",
        lot_size="0.001",
        order_notional_usd=1500.0,
        max_pos_notional_usd=6000.0,
    ),
    "ethusdc": PairSpec(
        name="ethusdc",
        target_symbol="ETHUSDC",
        leader_symbol="ETHUSDT",
        spot_symbol="ETHUSDT",
        tick_size="0.01",
        lot_size="0.001",
        order_notional_usd=1500.0,
        max_pos_notional_usd=6000.0,
    ),
    "solusdc": PairSpec(
        name="solusdc",
        target_symbol="SOLUSDC",
        leader_symbol="SOLUSDT",
        spot_symbol="SOLUSDT",
        tick_size="0.001",
        lot_size="0.01",
        order_notional_usd=1000.0,
        max_pos_notional_usd=4000.0,
    ),
    "bybit_solusdt": PairSpec(
        name="bybit_solusdt",
        target_symbol="SOLUSDT",
        leader_symbol="SOLUSDT",
        spot_symbol="SOLUSDT",
        tick_size="0.01",
        lot_size="0.1",
        order_notional_usd=1000.0,
        max_pos_notional_usd=4000.0,
        source="bybit_ob200",
        default_maker_bps=0.0,
        default_taker_bps=5.5,
    ),
    "bybit_ethusdt": PairSpec(
        name="bybit_ethusdt",
        target_symbol="ETHUSDT",
        leader_symbol="ETHUSDT",
        spot_symbol="ETHUSDT",
        tick_size="0.01",
        lot_size="0.01",
        order_notional_usd=1500.0,
        max_pos_notional_usd=6000.0,
        source="bybit_ob200",
        default_maker_bps=0.0,
        default_taker_bps=5.5,
    ),
    "bybit_btcusdt": PairSpec(
        name="bybit_btcusdt",
        target_symbol="BTCUSDT",
        leader_symbol="BTCUSDT",
        spot_symbol="BTCUSDT",
        tick_size="0.1",
        lot_size="0.001",
        order_notional_usd=1500.0,
        max_pos_notional_usd=6000.0,
        source="bybit_ob200",
        default_maker_bps=0.0,
        default_taker_bps=5.5,
    ),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_checksum_file(zip_path: Path, checksum_path: Path) -> bool:
    if not zip_path.exists() or not checksum_path.exists():
        return False
    expected = checksum_path.read_text().strip().split()[0].lower()
    actual = sha256_file(zip_path).lower()
    return expected == actual


def download_file_verified(url: str, dest: Path, verify_checksum: bool = True, timeout: int = 180) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    chk_dest = Path(f"{dest}.CHECKSUM")

    if verify_checksum and dest.exists() and chk_dest.exists():
        if verify_checksum_file(dest, chk_dest):
            return dest

    if verify_checksum and not chk_dest.exists():
        r_chk = requests.get(f"{url}.CHECKSUM", timeout=30)
        if r_chk.status_code == 200:
            chk_dest.write_bytes(r_chk.content)

    if dest.exists() and (not verify_checksum or (chk_dest.exists() and verify_checksum_file(dest, chk_dest))):
        return dest

    tmp = Path(f"{dest}.part")
    with requests.get(url, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 18):
                if chunk:
                    f.write(chunk)
    tmp.replace(dest)

    if verify_checksum and chk_dest.exists():
        if not verify_checksum_file(dest, chk_dest):
            dest.unlink(missing_ok=True)
            raise ValueError(f"Checksum mismatch after downloading {url}")
    return dest


def binance_urls_for_day(spec: PairSpec, day: str, include_spot: bool = True) -> dict[str, tuple[str, str]]:
    urls = {
        "target_book": (
            f"{BINANCE_VISION_BASE}/futures/um/daily/bookTicker/{spec.target_symbol}/{spec.target_symbol}-bookTicker-{day}.zip",
            f"{spec.target_symbol}-bookTicker-{day}.zip",
        ),
        "target_trades": (
            f"{BINANCE_VISION_BASE}/futures/um/daily/aggTrades/{spec.target_symbol}/{spec.target_symbol}-aggTrades-{day}.zip",
            f"{spec.target_symbol}-aggTrades-{day}.zip",
        ),
        "leader_book": (
            f"{BINANCE_VISION_BASE}/futures/um/daily/bookTicker/{spec.leader_symbol}/{spec.leader_symbol}-bookTicker-{day}.zip",
            f"{spec.leader_symbol}-bookTicker-{day}.zip",
        ),
        "leader_trades": (
            f"{BINANCE_VISION_BASE}/futures/um/daily/aggTrades/{spec.leader_symbol}/{spec.leader_symbol}-aggTrades-{day}.zip",
            f"{spec.leader_symbol}-aggTrades-{day}.zip",
        ),
    }
    if include_spot:
        urls["spot_trades"] = (
            f"{BINANCE_VISION_BASE}/spot/daily/aggTrades/{spec.spot_symbol}/{spec.spot_symbol}-aggTrades-{day}.zip",
            f"SPOT-{spec.spot_symbol}-aggTrades-{day}.zip",
        )
    return urls


def bybit_urls_for_day(spec: PairSpec, day: str, include_spot: bool = True) -> dict[str, tuple[str, str, bool]]:
    urls: dict[str, tuple[str, str, bool]] = {
        "target_ob200": (
            f"{BYBIT_OB200_BASE}/{spec.target_symbol}/{day}_{spec.target_symbol}_ob200.data.zip",
            f"BYBIT-{spec.target_symbol}-ob200-{day}.zip",
            False,
        ),
        "target_trades": (
            f"{BYBIT_TRADES_BASE}/{spec.target_symbol}/{spec.target_symbol}{day}.csv.gz",
            f"BYBIT-{spec.target_symbol}-trades-{day}.csv.gz",
            False,
        ),
        "leader_trades": (
            f"{BINANCE_VISION_BASE}/futures/um/daily/aggTrades/{spec.leader_symbol}/{spec.leader_symbol}-aggTrades-{day}.zip",
            f"{spec.leader_symbol}-aggTrades-{day}.zip",
            True,
        ),
    }
    if include_spot:
        urls["spot_trades"] = (
            f"{BINANCE_VISION_BASE}/spot/daily/aggTrades/{spec.spot_symbol}/{spec.spot_symbol}-aggTrades-{day}.zip",
            f"SPOT-{spec.spot_symbol}-aggTrades-{day}.zip",
            True,
        )
    return urls


def fetch_and_ingest_days(
    pair_key: str,
    days: Iterable[str],
    raw_dir: Path,
    tape_dir: Path,
    hft_cli_bin: Path,
    include_spot: bool = True,
    max_workers: int = 6,
) -> dict[str, Path]:
    spec = PAIR_SPECS[pair_key]
    days_list = list(days)

    tasks: list[tuple[str, Path, bool]] = []
    for day in days_list:
        if spec.source == "bybit_ob200":
            for _kind, (url, fname, chk) in bybit_urls_for_day(spec, day, include_spot=include_spot).items():
                tasks.append((url, raw_dir / fname, chk))
        else:
            for _kind, (url, fname) in binance_urls_for_day(spec, day, include_spot=include_spot).items():
                tasks.append((url, raw_dir / fname, True))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(download_file_verified, url, dest, chk): dest for url, dest, chk in tasks}
        for fut in concurrent.futures.as_completed(futs):
            fut.result()

    tapes: dict[str, Path] = {}
    for day in days_list:
        tape_path = tape_dir / f"{spec.name}-{day}.htick"
        tapes[day] = tape_path
        if tape_path.exists():
            continue
        if spec.source == "bybit_ob200":
            day_files = bybit_urls_for_day(spec, day, include_spot=include_spot)
            cmd = [
                str(hft_cli_bin),
                "ingest-bybit",
                "--out",
                str(tape_path),
                "--tick-size",
                spec.tick_size,
                "--lot-size",
                spec.lot_size,
                "--target-ob200",
                str(raw_dir / day_files["target_ob200"][1]),
                "--target-trades",
                str(raw_dir / day_files["target_trades"][1]),
                "--leader-trades",
                str(raw_dir / day_files["leader_trades"][1]),
            ]
            if include_spot:
                cmd.extend(["--spot-trades", str(raw_dir / day_files["spot_trades"][1])])
        else:
            day_files_b = binance_urls_for_day(spec, day, include_spot=include_spot)
            cmd = [
                str(hft_cli_bin),
                "ingest",
                "--out",
                str(tape_path),
                "--tick-size",
                spec.tick_size,
                "--lot-size",
                spec.lot_size,
                "--target-book",
                str(raw_dir / day_files_b["target_book"][1]),
                "--target-trades",
                str(raw_dir / day_files_b["target_trades"][1]),
                "--leader-book",
                str(raw_dir / day_files_b["leader_book"][1]),
                "--leader-trades",
                str(raw_dir / day_files_b["leader_trades"][1]),
            ]
            if include_spot:
                cmd.extend(["--spot-trades", str(raw_dir / day_files_b["spot_trades"][1])])
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        meta_path = tape_dir / f"{spec.name}-{day}.ingest.json"
        meta_path.write_text(res.stdout)
    return tapes


def dump_causal_dataset(
    tape_path: Path,
    out_bin: Path,
    out_meta: Path,
    hft_cli_bin: Path,
    feed_latency_ms: int = 5,
    order_latency_ms: int = 5,
    sample_interval_ms: int = 500,
    primary_horizon_ms: int = 1000,
) -> dict:
    if out_bin.exists() and out_meta.exists():
        meta = json.loads(out_meta.read_text())
        if int(meta.get("num_features", 0)) == 28 and "ret_15s_bps" in meta.get("target_names", []):
            return meta
    cmd = [
        str(hft_cli_bin),
        "dump-dataset",
        "--tape",
        str(tape_path),
        "--out-bin",
        str(out_bin),
        "--out-meta",
        str(out_meta),
        "--feed-latency-ms",
        str(feed_latency_ms),
        "--order-latency-ms",
        str(order_latency_ms),
        "--sample-interval-ms",
        str(sample_interval_ms),
        "--primary-horizon-ms",
        str(primary_horizon_ms),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(res.stdout)
