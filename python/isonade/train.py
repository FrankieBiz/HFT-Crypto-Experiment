"""Causal ML training and Rust JSON model export (multi-horizon Ridge/MLP/GBDT + bidirectional toxicity)."""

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
    "leader_ofi_10s",
    "target_ofi_10s",
    "leader_ret_10s_bps",
    "target_ret_5s_bps",
    "hawkes_imb_10s",
    "basis_vel_bps",
    "target_trade_flow_5s",
    "vol_burst_ratio",
]

TARGET_OFFSET = {
    "ret_250ms_bps": 0,
    "ret_1s_bps": 1,
    "ret_2s_bps": 2,
    "ret_5s_bps": 3,
    "ret_15s_bps": 4,
    "max_abs_move_1s_bps": 5,
    "min_down_2s_bps": 6,
    "max_up_2s_bps": 7,
}


def load_causal_binary(bin_path: Path, meta_path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    meta = json.loads(meta_path.read_text())
    rows = int(meta["rows"])
    cols = int(meta["cols"])
    num_feat = int(meta.get("num_features", len(FEATURE_NAMES)))
    arr = np.fromfile(bin_path, dtype="<f8").reshape((rows, cols))
    X = arr[:, :num_feat]
    y_targets = arr[:, num_feat : cols - 1]
    ts = arr[:, cols - 1]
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
    meso_val_ic: float = 0.0


def _fit_best_regressor(
    X_tr_s: np.ndarray,
    y_train_fit: np.ndarray,
    X_val_s: np.ndarray,
    y_val: np.ndarray,
    seed: int,
    include_gbdt: bool = True,
) -> tuple[str, dict, dict[str, float], dict[str, float]]:
    ridge = Ridge(alpha=500.0, random_state=seed)
    ridge.fit(X_tr_s, y_train_fit)

    mlp = MLPRegressor(
        hidden_layer_sizes=(48, 24),
        activation="tanh",
        alpha=2e-2,
        max_iter=120,
        n_iter_no_change=6,
        early_stopping=True,
        validation_fraction=0.1,
        random_state=seed,
    )
    mlp.fit(X_tr_s, y_train_fit)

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
    }

    if include_gbdt:
        gbr = GradientBoostingRegressor(
            n_estimators=45,
            max_depth=3,
            learning_rate=0.06,
            subsample=0.8,
            random_state=seed,
        )
        if len(X_tr_s) > 250_000:
            step = max(1, len(X_tr_s) // 250_000)
            gbr.fit(X_tr_s[::step], y_train_fit[::step])
        else:
            gbr.fit(X_tr_s, y_train_fit)
        candidates["gbdt"] = (gbr.predict(X_val_s), export_gbr_to_dict(gbr))

    val_ic: dict[str, float] = {}
    val_r2: dict[str, float] = {}
    y_var = float(np.var(y_val)) + 1e-12
    for name, (pred, _) in candidates.items():
        corr = float(np.corrcoef(pred, y_val)[0, 1]) if np.std(pred) > 1e-12 else 0.0
        r2 = 1.0 - float(np.mean((y_val - pred) ** 2)) / y_var
        val_ic[name] = corr
        val_r2[name] = r2

    best_kind = max(candidates.keys(), key=lambda k: (val_r2[k], val_ic[k]))
    return best_kind, candidates[best_kind][1], val_ic, val_r2


def _fit_toxic_classifier(
    X_tr_s: np.ndarray,
    y_tr_bin: np.ndarray,
    X_val_s: np.ndarray,
    y_val_bin: np.ndarray,
    seed: int,
) -> tuple[dict | None, float]:
    if len(np.unique(y_tr_bin)) < 2 or len(np.unique(y_val_bin)) < 2:
        return None, 0.5
    clf = LogisticRegression(C=0.2, max_iter=300, random_state=seed)
    clf.fit(X_tr_s, y_tr_bin)
    p_val = clf.predict_proba(X_val_s)[:, 1]
    pos_mean = float(np.mean(p_val[y_val_bin == 1]))
    neg_mean = float(np.mean(p_val[y_val_bin == 0]))
    auc_proxy = 0.5 + 0.5 * (pos_mean - neg_mean)
    spec = {
        "kind": "linear",
        "intercept": float(clf.intercept_[0]),
        "weights": clf.coef_[0].astype(float).tolist(),
    }
    return spec, auc_proxy


def train_and_select_model(
    symbol: str,
    train_datasets: list[tuple[Path, Path]],
    val_datasets: list[tuple[Path, Path]],
    out_model_path: Path,
    target_col: str = "ret_1s_bps",
    meso_col: str = "ret_5s_bps",
    horizon_ms: int = 1000,
    toxic_jump_bps: float = 1.5,
    seed: int = 20261129,
) -> TrainResult:
    X_tr_list, yt_tr_list = [], []
    for b_p, m_p in train_datasets:
        X, yt, _ = load_causal_binary(b_p, m_p)
        X_tr_list.append(X)
        yt_tr_list.append(yt)

    X_val_list, yt_val_list = [], []
    for b_p, m_p in val_datasets:
        X, yt, _ = load_causal_binary(b_p, m_p)
        X_val_list.append(X)
        yt_val_list.append(yt)

    X_train = np.vstack(X_tr_list)
    yt_train = np.vstack(yt_tr_list)
    X_val = np.vstack(X_val_list)
    yt_val = np.vstack(yt_val_list)

    t_idx = TARGET_OFFSET[target_col]
    m_idx = TARGET_OFFSET[meso_col]

    y_train_fit = np.clip(yt_train[:, t_idx], -15.0, 15.0)
    y_val = yt_val[:, t_idx]

    y_meso_fit = np.clip(yt_train[:, m_idx], -35.0, 35.0)
    y_meso_val = yt_val[:, m_idx]

    mean, std = standardize_fit(X_train)
    X_tr_s = standardize_apply(X_train, mean, std)
    X_val_s = standardize_apply(X_val, mean, std)

    best_kind, fair_dict, val_ic, val_r2 = _fit_best_regressor(
        X_tr_s, y_train_fit, X_val_s, y_val, seed=seed, include_gbdt=True
    )
    meso_kind, meso_dict, meso_ic, meso_r2 = _fit_best_regressor(
        X_tr_s, y_meso_fit, X_val_s, y_meso_val, seed=seed + 1, include_gbdt=False
    )

    # Bidirectional toxicity hazard heads + overall magnitude hazard
    tox_model_dict, tox_auc_proxy = _fit_toxic_classifier(
        X_tr_s,
        (yt_train[:, 5] >= toxic_jump_bps).astype(np.int32),
        X_val_s,
        (yt_val[:, 5] >= toxic_jump_bps).astype(np.int32),
        seed=seed,
    )
    tox_down_dict, tox_down_sep = _fit_toxic_classifier(
        X_tr_s,
        (yt_train[:, 6] <= -toxic_jump_bps).astype(np.int32),
        X_val_s,
        (yt_val[:, 6] <= -toxic_jump_bps).astype(np.int32),
        seed=seed + 2,
    )
    tox_up_dict, tox_up_sep = _fit_toxic_classifier(
        X_tr_s,
        (yt_train[:, 7] >= toxic_jump_bps).astype(np.int32),
        X_val_s,
        (yt_val[:, 7] >= toxic_jump_bps).astype(np.int32),
        seed=seed + 3,
    )

    bundle = {
        "version": "2.0",
        "symbol": symbol,
        "train_window": f"{len(train_datasets)}d_causal",
        "feature_names": FEATURE_NAMES,
        "scaler_mean": mean.astype(float).tolist(),
        "scaler_std": std.astype(float).tolist(),
        "fair_model": fair_dict,
        "toxic_model": tox_model_dict,
        "meso_model": meso_dict,
        "toxic_down_model": tox_down_dict,
        "toxic_up_model": tox_up_dict,
        "horizon_ms": int(horizon_ms),
        "validation_metrics": {
            "selected": best_kind,
            "val_ic": val_ic,
            "val_r2": val_r2,
            "meso_selected": meso_kind,
            "meso_val_ic": meso_ic[meso_kind],
            "meso_val_r2": meso_r2[meso_kind],
            "toxic_separation": tox_auc_proxy,
            "toxic_down_separation": tox_down_sep,
            "toxic_up_separation": tox_up_sep,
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
        meso_val_ic=meso_ic[meso_kind],
    )
