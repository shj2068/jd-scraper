"""代理模型（调参侧）：物理先验均值 + 高斯过程拟合残差，带预测方差。

合并评审版 5.2：
- 均值函数取物理先验 J=P/(v·δ)、E=P/v，GP 拟合残差；
- 主目标熔深落目标带且方差最小，次目标最小化变更幅度；
- 探索配额 ≤15%，样本覆盖凸包外由 G1 直接拒绝。
"""
from __future__ import annotations

import numpy as np

from .physics import line_energy_j_per_mm, normalized_heat_input


class GaussianProcessSurrogate:
    def __init__(self, length_scale: float = 1.0, signal_var: float = 1.0, noise_var: float = 0.02):
        self.length_scale = float(length_scale)
        self.signal_var = float(signal_var)
        self.noise_var = float(noise_var)
        self._mean = None
        self._std = None
        self._coef = None
        self._intercept = 0.0
        self._Xs = None
        self._alpha = None
        self._K_inv = None
        self.n = 0

    def _standardize(self, X: np.ndarray) -> np.ndarray:
        return (X - self._mean) / self._std

    def _kernel(self, A: np.ndarray, B: np.ndarray) -> np.ndarray:
        diff = A[:, None, :] - B[None, :, :]
        sq = np.sum(diff * diff, axis=-1)
        return self.signal_var * np.exp(-sq / (2.0 * self.length_scale ** 2))

    def fit(self, X, y) -> "GaussianProcessSurrogate":
        X = np.atleast_2d(np.asarray(X, dtype=float))
        y = np.asarray(y, dtype=float).reshape(-1)
        if X.shape[0] != y.shape[0]:
            raise ValueError("X 与 y 样本数不一致")
        n = X.shape[0]
        self._mean = X.mean(axis=0)
        std = X.std(axis=0)
        self._std = np.where(std > 1e-9, std, 1.0)
        Xs = self._standardize(X)
        # 物理先验的线性部分（最小二乘）
        design = np.hstack([Xs, np.ones((n, 1))])
        coef, *_ = np.linalg.lstsq(design, y, rcond=None)
        self._coef = coef[:-1]
        self._intercept = float(coef[-1])
        residual = y - (Xs @ self._coef + self._intercept)
        K = self._kernel(Xs, Xs) + (self.noise_var + 1e-8) * np.eye(n)
        try:
            K_inv = np.linalg.inv(K)
        except np.linalg.LinAlgError:
            K_inv = np.linalg.pinv(K)
        self._Xs = Xs
        self._K_inv = K_inv
        self._alpha = K_inv @ residual
        self.n = n
        return self

    def predict(self, x) -> tuple[float, float]:
        x = np.asarray(x, dtype=float).reshape(1, -1)
        xs = (x - self._mean) / self._std
        prior = float((xs @ self._coef + self._intercept)[0])
        k = self._kernel(xs, self._Xs)[0]
        mu = prior + float(k @ self._alpha)
        var = self.signal_var - float(k @ self._K_inv @ k)
        return mu, float(np.sqrt(max(var, 0.0)))


class ResponseSurface:
    """从一个四元标签的试验样本集拟合响应面；样本不足或失效时不可用。"""

    def __init__(self, context: dict, samples: list[dict], *, min_samples: int = 3, length_scale: float = 1.2):
        self.context = dict(context)
        self.samples = samples
        self.min_samples = min_samples
        self.length_scale = length_scale
        self._gp: GaussianProcessSurrogate | None = None
        self._thickness = float(context.get("thickness_mm", 0.0) or 0.0)

    def _features(self, params: dict) -> list[float]:
        p = float(params["power_kw"])
        v = float(params["speed_m_per_min"])
        e = line_energy_j_per_mm(p, v)
        j = normalized_heat_input(p, v, self._thickness) if self._thickness > 0 else e
        return [j, e]

    def fit(self) -> "ResponseSurface":
        rows = []
        for s in self.samples:
            pen = s.get("result", {}).get("penetration_mm")
            if pen is None:
                continue
            rows.append((self._features(s["params"]), float(pen)))
        if len(rows) < self.min_samples:
            self._gp = None
            return self
        X = np.asarray([r[0] for r in rows], dtype=float)
        y = np.asarray([r[1] for r in rows], dtype=float)
        self._gp = GaussianProcessSurrogate(length_scale=self.length_scale).fit(X, y)
        return self

    @property
    def available(self) -> bool:
        return self._gp is not None

    @property
    def sample_count(self) -> int:
        if self._gp is None:
            return 0
        return self._gp.n

    def predict(self, params: dict) -> tuple[float, float]:
        if self._gp is None:
            raise RuntimeError("响应面不可用（样本不足）")
        return self._gp.predict(self._features(params))
