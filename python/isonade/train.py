"""Causal ML training and Rust JSON model export (Ridge, MLP, and Gradient Boosted Trees)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.neural_network import MLPRegressor

FEATURE_NAMES = [
    "basis_dislocation_bps",
    "leader_micro_skew_bps",
    "target_micro_skew_bps",
    "leader_qi",
    "target_qi",
    "leader_ofi_100ms",
    "leader_ofi_1s",
    "target_ofi_100ms",
    "target_ofi_1s",
    "leader_ret_100ms_bps",
    "leader_ret_500ms_bps",
    "leader_ret_2s_bps",
    "target_ret_100ms_bps",
    "target_ret_500ms_bps",
    "hawkes_imb_fast",
    "hawkes_imb_slow",
    "hawkes_log_intensity",
    "target_spread_bps",
    "spot_dislocation_bps",
    "ewma_vol_bps",
]

TARGET_INDEX = {
    "ret_250ms_bps": 20,
    "ret_1s_bps": 21,
    "ret_2s_bps": 22,
    "ret_5s_bps": 23,
    "max_abs_move_1s_bps": 24,
    "ts_ms": 25,
}


def load_causal_binary(bin_path: Path, meta_path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    meta = json.loads(meta_path.read_text())
    rows = int(meta["rows"])
    cols = int(meta["cols"])
    arr = np.fromfile(bin_path, dtype="<f8").reshape((rows, cols))
    X = arr[:, :20]
    y_targets = arr[:, 20:25]
    ts = arr[:, 25]
    return X, y_targets, ts


def export_mlp_to_dict(mlp: MLPRegressor) -> dict:
    layers = []
    n_layers = len(mlp.coefs_)
    for i, (w, b) in enumerate(zip(mlp.coefs_, mlp.intercepts_)):
        act = "linear" if i == n_layers - 1 else str(mlp.activation)
        # sklearn coefs_ is [in_dim, out_dim]; Rust expects row-major [out_dim, in_dim]
        layers.append(
            {
                "in_dim": int(w.shape[0]),
                "out_dim": int(w.shape[1]),
                "weights": w.T.astype(float).ravel().tolist(),
                "bias": b.astype(float).ravel().tolist(),
                "activation": act,
            }
        )
    return {"kind": "mlp", "layers": layers}


def export_gbr_to_dict(gbr: GradientBoostingRegressor) -> dict:
    base_score = float(gbr.init_.constant_[0][0]) if hasattr(gbr.init_, "constant_") else 0.0
    trees = []
    for est_arr in gbr.estimators_:
        tree = est_arr[0].tree_
        nodes = []
        for idx in range(tree.node_count):
            feat = int(tree.feature[idx])
            if feat < 0:
                nodes.append(
                    {
                        "feature": -1,
                        "threshold": 0.0,
                        "left": 0,
                        "right": 0,
                        "value": float(tree.value[idx][0][0]),
                    }
                )
            else:
                nodes.append(
                    {
                        "feature": feat,
                        "threshold": float(tree.threshold[idx]),
                        "left": int(tree.children_left[idx]),
                        "right": int(tree.children_right[idx]),
                        "value": 0.0,
                    }
                )
        trees.append({"nodes": nodes})
    return {
        "kind": "gbdt",
        "base_score": base_score,
        "learning_rate": float(gbr.learning_rate),
        "trees": trees,
    }


def standardize_fit(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean = np.mean(X, axis=0)
    std = np.std(X, axis=0)
    std = np.where(std > 1e-12, std, 1.0)
    return mean, std


def standardize_apply(X: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    return np.clip((X - mean) / std, -8.0, 8.0)


@dataclass
class TrainResult:
    selected_kind: str
    horizon_ms: int
    val_ic: dict[str, float]
    val_r2: dict[str, float]
    toxic_val_auc_proxy: float
    model_path: Path


def train_and_select_model(
    symbol: str,
    train_datasets: list[tuple[Path, Path]],
    val_datasets: list[tuple[Path, Path]],
    out_model_path: Path,
    target_col: str = "ret_1s_bps",
    horizon_ms: int = 1000,
    toxic_jump_bps: float = 1.5,
    seed: int = 20261129,
) -> TrainResult:
    X_tr_list, y_tr_list, tox_tr_list = [], [], []
    for b_p, m_p in train_datasets:
        X, yt, _ = load_causal_binary(b_p, m_p)
        X_tr_list.append(X)
        t_idx = TARGET_INDEX[target_col] - 20
        y_tr_list.append(yt[:, t_idx])
        tox_tr_list.append((yt[:, 4] >= toxic_jump_bps).astype(np.int32))

    X_val_list, y_val_list, tox_val_list = [], [], []
    for b_p, m_p in val_datasets:
        X, yt, _ = load_causal_binary(b_p, m_p)
        X_val_list.append(X)
        t_idx = TARGET_INDEX[target_col] - 20
        y_val_list.append(yt[:, t_idx])
        tox_val_list.append((yt[:, 4] >= toxic_jump_bps).astype(np.int32))

    X_train = np.vstack(X_tr_list)
    y_train = np.concatenate(y_tr_list)
    tox_train = np.concatenate(tox_tr_list)

    X_val = np.vstack(X_val_list)
    y_val = np.concatenate(y_val_list)
    tox_val = np.concatenate(tox_val_list)

    # Winsorize extreme target spikes at +-15 bps on TRAIN ONLY so outliers don't skew regression
    y_train_fit = np.clip(y_train, -15.0, 15.0)

    mean, std = standardize_fit(X_train)
    X_tr_s = standardize_apply(X_train, mean, std)
    X_val_s = standardize_apply(X_val, mean, std)

    # Candidate 1: Ridge
    ridge = Ridge(alpha=500.0, random_state=seed)
    ridge.fit(X_tr_s, y_train_fit)

    # Candidate 2: Compact 2-layer MLP (20 -> 32 -> 16 -> 1) -> <3µs in Rust
    mlp = MLPRegressor(
        hidden_layer_sizes=(32, 16),
        activation="tanh",
        alpha=1e-2,
        max_iter=120,
        n_iter_no_change=6,
        early_stopping=True,
        validation_fraction=0.1,
        random_state=seed,
    )
    mlp.fit(X_tr_s, y_train_fit)

    # Candidate 3: Shallow Gradient Boosted Trees (40 depth-3 trees -> ~4µs in Rust)
    gbr = GradientBoostingRegressor(
        n_estimators=40,
        max_depth=3,
        learning_rate=0.06,
        subsample=0.8,
        random_state=seed,
    )
    # Subsample deterministically if training set > 250k rows for crisp fitting speed
    if len(X_tr_s) > 250_000:
        step = max(1, len(X_tr_s) // 250_000)
        gbr.fit(X_tr_s[::step], y_train_fit[::step])
    else:
        gbr.fit(X_tr_s, y_train_fit)

    candidates = {
        "ridge": (
            ridge.predict(X_val_s),
            {
                "kind": "linear",
                "intercept": float(ridge.intercept_),
                "weights": ridge.coef_.astype(float).tolist(),
            },
        ),
        "mlp": (mlp.predict(X_val_s), export_mlp_to_dict(mlp)),
        "gbdt": (gbr.predict(X_val_s), export_gbr_to_dict(gbr)),
    }

    val_ic: dict[str, float] = {}
    val_r2: dict[str, float] = {}
    y_var = float(np.var(y_val)) + 1e-12
    for name, (pred, _) in candidates.items():
        corr = float(np.corrcoef(pred, y_val)[0, 1]) if np.std(pred) > 1e-12 else 0.0
        r2 = 1.0 - float(np.mean((y_val - pred) ** 2)) / y_var
        val_ic[name] = corr
        val_r2[name] = r2

    best_kind = max(candidates.keys(), key=lambda k: (val_r2[k], val_ic[k]))
    fair_dict = candidates[best_kind][1]

    # Toxicity hazard classifier: predicts P(large >=1.5bps adverse jump within 1s)
    tox_model_dict = None
    tox_auc_proxy = 0.5
    if len(np.unique(tox_train)) == 2 and len(np.unique(tox_val)) == 2:
        clf = LogisticRegression(C=0.2, max_iter=300, random_state=seed)
        clf.fit(X_tr_s, tox_train)
        p_val = clf.predict_proba(X_val_s)[:, 1]
        pos_mean = float(np.mean(p_val[tox_val == 1]))
        neg_mean = float(np.mean(p_val[tox_val == 0]))
        tox_auc_proxy = 0.5 + 0.5 * (pos_mean - neg_mean)
        tox_model_dict = {
            "kind": "linear",
            "intercept": float(clf.intercept_[0]),
            "weights": clf.coef_[0].astype(float).tolist(),
        }

    bundle = {
        "version": "1.0",
        "symbol": symbol,
        "train_window": f"{len(train_datasets)}d_causal",
        "feature_names": FEATURE_NAMES,
        "scaler_mean": mean.astype(float).tolist(),
        "scaler_std": std.astype(float).tolist(),
        "fair_model": fair_dict,
        "toxic_model": tox_model_dict,
        "horizon_ms": int(horizon_ms),
        "validation_metrics": {
            "selected": best_kind,
            "val_ic": val_ic,
            "val_r2": val_r2,
            "toxic_separation": tox_auc_proxy,
        },
    }
    out_model_path.parent.mkdir(parents=True, exist_ok=True)
    out_model_path.write_text(json.dumps(bundle, indent=2))
    return TrainResult(
        selected_kind=best_kind,
        horizon_ms=horizon_ms,
        val_ic=val_ic,
        val_r2=val_r2,
        toxic_val_auc_proxy=tox_auc_proxy,
        model_path=out_model_path,
    )
