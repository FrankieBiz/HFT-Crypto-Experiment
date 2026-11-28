"""Pure-stdlib deterministic Ridge Regression (unpenalized intercept) for order flow."""

from dataclasses import dataclass

from quant_core.serde import InputError


@dataclass(frozen=True)
class RidgeModel:
    feature_keys: tuple[str, ...]
    l2_penalty: float
    intercept: float
    coefficients: tuple[float, ...]
    train_count: int


def _solve_linear(matrix, rhs):
    """Gaussian elimination with scaled partial pivoting (pure Python stdlib)."""
    n = len(rhs)
    aug = [list(row) + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) <= 1e-14:
            raise InputError('singular Ridge normal matrix')
        aug[col], aug[pivot] = aug[pivot], aug[col]
        diag = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= diag
        for r in range(n):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def fit_ridge(feature_matrix, targets, *, feature_keys, l2_penalty=1.0):
    if len(feature_matrix) != len(targets) or not feature_matrix:
        raise InputError('nonempty aligned X and y required for Ridge fit')
    if l2_penalty < 0:
        raise InputError('l2_penalty must be nonnegative')
    d = len(feature_matrix[0])
    if d != len(feature_keys) or any(len(row) != d for row in feature_matrix):
        raise InputError('feature matrix width must match feature_keys')

    dim = d + 1  # index 0 is unpenalized intercept
    xtx = [[0.0] * dim for _ in range(dim)]
    xty = [0.0] * dim
    for row, y in zip(feature_matrix, targets):
        x = [1.0, *row]
        for i in range(dim):
            xi = x[i]
            xty[i] += xi * y
            for j in range(i, dim):
                xtx[i][j] += xi * x[j]
    for i in range(dim):
        for j in range(i):
            xtx[i][j] = xtx[j][i]
    for i in range(1, dim):
        xtx[i][i] += l2_penalty

    beta = _solve_linear(xtx, xty)
    return RidgeModel(
        feature_keys=tuple(feature_keys),
        l2_penalty=float(l2_penalty),
        intercept=beta[0],
        coefficients=tuple(beta[1:]),
        train_count=len(targets),
    )


def predict_ridge(model, feature_vector):
    if len(feature_vector) != len(model.coefficients):
        raise InputError('feature vector dimension mismatch')
    return model.intercept + sum(w * x for w, x in zip(model.coefficients, feature_vector))
