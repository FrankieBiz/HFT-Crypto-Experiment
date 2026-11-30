use std::path::Path;

use serde::{Deserialize, Serialize};

use crate::features::{FEATURE_NAMES, NUM_FEATURES};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind")]
pub enum PredictorModel {
    #[serde(rename = "linear")]
    Linear {
        intercept: f64,
        weights: Vec<f64>,
    },
    #[serde(rename = "mlp")]
    Mlp {
        layers: Vec<DenseLayer>,
    },
    #[serde(rename = "gbdt")]
    Gbdt {
        base_score: f64,
        learning_rate: f64,
        trees: Vec<DecisionTree>,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DenseLayer {
    pub in_dim: usize,
    pub out_dim: usize,
    /// Row-major [out_dim * in_dim]
    pub weights: Vec<f64>,
    pub bias: Vec<f64>,
    pub activation: String, // "relu", "tanh", "linear"
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TreeNode {
    pub feature: isize, // -1 for leaf
    pub threshold: f64,
    pub left: usize,
    pub right: usize,
    pub value: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DecisionTree {
    pub nodes: Vec<TreeNode>,
}

impl PredictorModel {
    #[inline]
    pub fn predict(&self, x_scaled: &[f64; NUM_FEATURES]) -> f64 {
        match self {
            PredictorModel::Linear { intercept, weights } => {
                let mut acc = *intercept;
                for (w, x) in weights.iter().zip(x_scaled.iter()) {
                    acc += w * x;
                }
                acc
            }
            PredictorModel::Mlp { layers } => {
                // Zero-allocation fixed-size stack buffers (supports hidden width up to 128)
                let mut cur = [0.0_f64; 128];
                let mut next = [0.0_f64; 128];
                let mut cur_len = NUM_FEATURES;
                cur[..NUM_FEATURES].copy_from_slice(x_scaled);

                for layer in layers {
                    let out_dim = layer.out_dim.min(128);
                    let in_dim = layer.in_dim.min(cur_len);
                    for o in 0..out_dim {
                        let row = &layer.weights[o * layer.in_dim..o * layer.in_dim + in_dim];
                        let mut sum = layer.bias[o];
                        for i in 0..in_dim {
                            sum += row[i] * cur[i];
                        }
                        next[o] = match layer.activation.as_str() {
                            "relu" => sum.max(0.0),
                            "tanh" => sum.tanh(),
                            _ => sum,
                        };
                    }
                    cur[..out_dim].copy_from_slice(&next[..out_dim]);
                    cur_len = out_dim;
                }
                cur[0]
            }
            PredictorModel::Gbdt {
                base_score,
                learning_rate,
                trees,
            } => {
                let mut sum = *base_score;
                for tree in trees {
                    let mut idx = 0usize;
                    while idx < tree.nodes.len() {
                        let node = &tree.nodes[idx];
                        if node.feature < 0 {
                            sum += learning_rate * node.value;
                            break;
                        }
                        let f_idx = node.feature as usize;
                        idx = if x_scaled[f_idx] <= node.threshold {
                            node.left
                        } else {
                            node.right
                        };
                    }
                }
                sum
            }
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelBundle {
    pub version: String,
    pub symbol: String,
    pub train_window: String,
    pub feature_names: Vec<String>,
    pub scaler_mean: Vec<f64>,
    pub scaler_std: Vec<f64>,
    pub fair_model: PredictorModel,
    pub toxic_model: Option<PredictorModel>,
    #[serde(default)]
    pub meso_model: Option<PredictorModel>,
    #[serde(default)]
    pub toxic_down_model: Option<PredictorModel>,
    #[serde(default)]
    pub toxic_up_model: Option<PredictorModel>,
    pub horizon_ms: i64,
}

#[derive(Debug, Clone, Copy, Default)]
pub struct ModelPrediction {
    pub fair_1s_bps: f64,
    pub fair_meso_bps: f64,
    pub tox_prob: f64,
    pub tox_down_prob: f64,
    pub tox_up_prob: f64,
}

impl ModelBundle {
    pub fn load_json(path: &Path) -> Result<Self, String> {
        let text = std::fs::read_to_string(path)
            .map_err(|e| format!("failed reading model {}: {e}", path.display()))?;
        let bundle: Self = serde_json::from_str(&text)
            .map_err(|e| format!("invalid model JSON {}: {e}", path.display()))?;
        bundle.validate()?;
        Ok(bundle)
    }

    pub fn validate(&self) -> Result<(), String> {
        if self.feature_names.len() != NUM_FEATURES {
            return Err(format!(
                "feature count mismatch: expected {NUM_FEATURES}, got {}",
                self.feature_names.len()
            ));
        }
        for (i, (expected, actual)) in FEATURE_NAMES
            .iter()
            .zip(self.feature_names.iter())
            .enumerate()
        {
            if expected != actual {
                return Err(format!(
                    "feature mismatch at index {i}: expected {expected}, got {actual}"
                ));
            }
        }
        if self.scaler_mean.len() != NUM_FEATURES || self.scaler_std.len() != NUM_FEATURES {
            return Err("scaler dimension mismatch".into());
        }
        Self::validate_predictor(&self.fair_model)?;
        for extra in [&self.toxic_model, &self.meso_model, &self.toxic_down_model, &self.toxic_up_model] {
            if let Some(m) = extra {
                Self::validate_predictor(m)?;
            }
        }
        Ok(())
    }

    fn validate_predictor(model: &PredictorModel) -> Result<(), String> {
        match model {
            PredictorModel::Linear { weights, .. } => {
                if weights.len() != NUM_FEATURES {
                    return Err(format!(
                        "linear weights mismatch: expected {NUM_FEATURES}, got {}",
                        weights.len()
                    ));
                }
            }
            PredictorModel::Mlp { layers } => {
                if layers.is_empty() {
                    return Err("MLP must have at least one layer".into());
                }
                let mut expected_in = NUM_FEATURES;
                for (idx, layer) in layers.iter().enumerate() {
                    if layer.in_dim != expected_in {
                        return Err(format!(
                            "MLP layer {idx} in_dim mismatch: expected {expected_in}, got {}",
                            layer.in_dim
                        ));
                    }
                    if layer.out_dim == 0 || layer.out_dim > 128 {
                        return Err(format!(
                            "MLP layer {idx} out_dim {} out of bounds [1..=128]",
                            layer.out_dim
                        ));
                    }
                    if layer.weights.len() != layer.in_dim * layer.out_dim {
                        return Err(format!("MLP layer {idx} weights length mismatch"));
                    }
                    if layer.bias.len() != layer.out_dim {
                        return Err(format!("MLP layer {idx} bias length mismatch"));
                    }
                    expected_in = layer.out_dim;
                }
            }
            PredictorModel::Gbdt { trees, .. } => {
                for (t_idx, tree) in trees.iter().enumerate() {
                    if tree.nodes.is_empty() {
                        return Err(format!("GBDT tree {t_idx} is empty"));
                    }
                    for (n_idx, node) in tree.nodes.iter().enumerate() {
                        if node.feature >= 0 {
                            if (node.feature as usize) >= NUM_FEATURES {
                                return Err(format!("GBDT tree {t_idx} node {n_idx} invalid feature"));
                            }
                            if node.left >= tree.nodes.len()
                                || node.right >= tree.nodes.len()
                                || node.left <= n_idx
                                || node.right <= n_idx
                            {
                                return Err(format!(
                                    "GBDT tree {t_idx} node {n_idx} invalid or cyclic child index"
                                ));
                            }
                        }
                    }
                }
            }
        }
        Ok(())
    }

    #[inline]
    pub fn standardize(&self, raw: &[f64; NUM_FEATURES]) -> [f64; NUM_FEATURES] {
        let mut out = [0.0_f64; NUM_FEATURES];
        for i in 0..NUM_FEATURES {
            let std = self.scaler_std[i];
            let z = if std > 1e-12 {
                (raw[i] - self.scaler_mean[i]) / std
            } else {
                0.0
            };
            // Clamp extreme feature outliers at 8 sigma for inference stability
            out[i] = z.clamp(-8.0, 8.0);
        }
        out
    }

    #[inline]
    fn logistic_prob(model: &Option<PredictorModel>, x: &[f64; NUM_FEATURES]) -> f64 {
        match model {
            Some(m) => {
                let logit = m.predict(x).clamp(-20.0, 20.0);
                1.0 / (1.0 + (-logit).exp())
            }
            None => 0.0,
        }
    }

    #[inline]
    pub fn infer_all(&self, raw: &[f64; NUM_FEATURES]) -> ModelPrediction {
        let x = self.standardize(raw);
        let fair_1s_bps = self.fair_model.predict(&x);
        let fair_meso_bps = match &self.meso_model {
            Some(m) => m.predict(&x),
            None => fair_1s_bps,
        };
        let tox_prob = Self::logistic_prob(&self.toxic_model, &x);
        let tox_down_prob = match &self.toxic_down_model {
            Some(_) => Self::logistic_prob(&self.toxic_down_model, &x),
            None => tox_prob,
        };
        let tox_up_prob = match &self.toxic_up_model {
            Some(_) => Self::logistic_prob(&self.toxic_up_model, &x),
            None => tox_prob,
        };
        ModelPrediction {
            fair_1s_bps,
            fair_meso_bps,
            tox_prob,
            tox_down_prob,
            tox_up_prob,
        }
    }

    #[inline]
    pub fn infer(&self, raw: &[f64; NUM_FEATURES]) -> (f64, f64) {
        let p = self.infer_all(raw);
        (p.fair_1s_bps, p.tox_prob)
    }
}

/// Strictly causal online LMS/RLS bias adapter: updates only after horizon_ms has elapsed.
#[derive(Debug, Clone)]
pub struct OnlineAdaptiveBias {
    pub bias_bps: f64,
    pub learning_rate: f64,
    pending: std::collections::VecDeque<(i64, f64, f64)>, // (due_ts_ms, base_mid, pred_bps)
}

impl OnlineAdaptiveBias {
    pub fn new(learning_rate: f64) -> Self {
        Self {
            bias_bps: 0.0,
            learning_rate,
            pending: std::collections::VecDeque::with_capacity(256),
        }
    }

    #[inline]
    pub fn observe_and_record(&mut self, ts_ms: i64, current_mid: f64, pred_bps: f64, horizon_ms: i64) {
        while let Some(&(due_ts, entry_mid, entry_pred)) = self.pending.front() {
            if ts_ms < due_ts {
                break;
            }
            self.pending.pop_front();
            if entry_mid > 0.0 {
                let realized_bps = ((current_mid - entry_mid) / entry_mid) * 10_000.0;
                let err = (realized_bps - (entry_pred + self.bias_bps)).clamp(-10.0, 10.0);
                self.bias_bps = (self.bias_bps + self.learning_rate * err).clamp(-3.0, 3.0);
            }
        }
        if self.learning_rate > 0.0 && current_mid > 0.0 {
            if let Some(&(last_due, _, _)) = self.pending.back() {
                // Sample at most once every 250ms to prevent redundant queue bloat
                if ts_ms + horizon_ms - last_due < 250 {
                    return;
                }
            }
            self.pending.push_back((ts_ms + horizon_ms, current_mid, pred_bps));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mlp_and_gbdt_predict_deterministically() {
        let mlp = PredictorModel::Mlp {
            layers: vec![
                DenseLayer {
                    in_dim: NUM_FEATURES,
                    out_dim: 2,
                    weights: vec![0.5; NUM_FEATURES * 2],
                    bias: vec![0.1, -0.1],
                    activation: "relu".into(),
                },
                DenseLayer {
                    in_dim: 2,
                    out_dim: 1,
                    weights: vec![1.0, -0.5],
                    bias: vec![0.25],
                    activation: "linear".into(),
                },
            ],
        };
        let x = [0.1; NUM_FEATURES];
        let y = mlp.predict(&x);
        let z0 = (NUM_FEATURES as f64) * 0.5 * 0.1;
        let expected_y = (z0 + 0.1) * 1.0 - (z0 - 0.1) * 0.5 + 0.25;
        assert!((y - expected_y).abs() < 1e-12);

        let gbdt = PredictorModel::Gbdt {
            base_score: 0.5,
            learning_rate: 0.1,
            trees: vec![DecisionTree {
                nodes: vec![
                    TreeNode {
                        feature: 0,
                        threshold: 0.0,
                        left: 1,
                        right: 2,
                        value: 0.0,
                    },
                    TreeNode {
                        feature: -1,
                        threshold: 0.0,
                        left: 0,
                        right: 0,
                        value: -2.0,
                    },
                    TreeNode {
                        feature: -1,
                        threshold: 0.0,
                        left: 0,
                        right: 0,
                        value: 3.0,
                    },
                ],
            }],
        };
        assert!((gbdt.predict(&x) - 0.8).abs() < 1e-12);
    }
}
